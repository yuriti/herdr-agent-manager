"""Desired (registry + scopes) vs applied (native configs) vs runtime.

plan()     computes, per component x agent x native target, what would change,
           with redacted before/after, issues and conflicts. Nothing is written.
apply()    executes a plan under a lock, with a backup of every change, and
           records what Agent Manager owns (state/applied.json).
rollback() undoes one apply, change by change, refusing to overwrite files
           that moved on since (unless forced).

Ownership is what keeps user settings safe: we only edit or remove native
entries we wrote or explicitly adopted. A native entry that changed since we
last wrote it is an external change and shows as Conflict.
"""

from __future__ import annotations

import datetime
import json
import os
import time
import uuid
from pathlib import Path

from . import COMPONENT_KINDS
from .fsutil import Conflict, Refused, atomic_write, git_tracked, locked, read_text, sha, stable_hash
from .providers import MCP_MODELED, all_providers
from .providers.base import Backup, NativeEntry, Target, materialize_skill, redact_entry
from .registry import Registry, now
from .scopes import component_for, resolve, state_for

TOGGLE_AT = {  # (provider, kind) -> native scopes with an on/off switch
    ("codex", "mcp"): {"user", "project"},
    ("claude", "mcp"): {"local", "project"},
    ("codex", "plugins"): {"user", "project"},
    ("claude", "plugins"): {"user", "local", "project"},
    ("codex", "skills"): {"user"},
}


class Engine:
    def __init__(self, registry: Registry | None = None, providers=None):
        self.registry = (registry or Registry()).ensure()
        self.providers = {p.id: p for p in (providers or all_providers())}
        self.state_path = self.registry.home / "state" / "applied.json"
        self.backups = self.registry.home / "backups"
        self.lock = self.registry.home / "state" / "apply.lock"
        self._cache = {}

    # ---- ownership ---------------------------------------------------------
    def owned_all(self) -> dict:
        raw = read_text(self.state_path)
        return json.loads(raw) if raw else {"targets": {}}

    def _save_owned(self, data):
        atomic_write(self.state_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n", mode=0o600)

    def owned(self, target: Target, kind, ref):
        return self.owned_all().get("targets", {}).get(target.key, {}).get(kind, {}).get(ref)

    def set_owned(self, target, kind, ref, record):
        data = self.owned_all()
        node = data.setdefault("targets", {}).setdefault(target.key, {}).setdefault(kind, {})
        if record is None:
            node.pop(ref, None)
        else:
            node[ref] = {**record, "at": now()}
        self._save_owned(data)

    # ---- helpers -------------------------------------------------------------
    def entries(self, provider, kind, target):
        key = (provider.id, kind, target.key)
        if key not in self._cache:
            try:
                self._cache[key] = provider.entries(kind, target)
            except (Refused, OSError, ValueError) as error:
                self._cache[key] = error
        return self._cache[key]

    def native_name(self, component):
        spec = component.get("spec") or {}
        if component["kind"] == "plugins":
            return spec.get("plugin") or component["id"]
        return spec.get("name") or component["id"]

    def view_for(self, component, provider, overrides):
        view = component_for(component, provider.id, overrides)
        if component["kind"] == "skills":
            view["_files"] = materialize_skill(view, self.registry.component_dir("skills", component["id"]), provider.id)
        return view

    def same(self, provider, kind, current: NativeEntry, rendered) -> bool:
        if current is None or rendered is None:
            return False
        have = current.entry
        if kind == "mcp":
            modeled = MCP_MODELED[provider.id]
            have = {k: v for k, v in have.items() if k in modeled and v not in (None, [], {})}
            want = {k: v for k, v in rendered.items() if k in modeled and v not in (None, [], {})}
            if provider.id == "claude":
                have.setdefault("type", "stdio")
            return have == want
        if kind == "skills":
            return have.get("files") == {rel: sha(data)[:16] for rel, data in rendered["files"].items()}
        if kind == "agents" and provider.id == "claude":
            meta = {k: (", ".join(v) if isinstance(v, list) else str(v)) for k, v in rendered["meta"].items() if v}
            return have.get("meta") == meta and (have.get("body") or "").strip() == (rendered.get("body") or "").strip()
        if kind == "rules":
            return (have.get("body") or "").rstrip() == (rendered.get("body") or "").rstrip()
        if kind in ("hooks", "permissions", "plugins"):
            return True  # match() already compared content
        return stable_hash(have) == stable_hash(rendered)

    def targets(self, scope, path=None):
        if scope == "global":
            return [(p, p.scope_for("global", None)) for p in self.providers.values()]
        project = self.registry.project_for(path) if scope == "project" else None
        if scope == "worktree":
            from .scopes import locate
            project = self.registry.project_for(locate(path)["project"] or path)
        targets = (project or {}).get("targets") or {}
        return [(p, p.scope_for("project", os.path.realpath(path), targets)) for p in self.providers.values()]

    def tracked_files(self, provider, kind, target, name):
        """Files a write would touch, for the git-consent rule (project targets only)."""
        if target.scope == "user":
            return []
        root = Path(target.path)
        table = {
            ("claude", "mcp"): [root / ".mcp.json"] if target.scope == "project" else [],
            ("claude", "rules"): [root / "CLAUDE.md"],
            ("claude", "hooks"): [provider.settings_file(target)] if provider.id == "claude" else [],
            ("claude", "permissions"): [provider.settings_file(target)] if provider.id == "claude" else [],
            ("claude", "skills"): [root / ".claude" / "skills" / name],
            ("claude", "agents"): [root / ".claude" / "agents" / f"{name}.md"],
            ("codex", "mcp"): [root / ".codex" / "config.toml"],
            ("codex", "permissions"): [root / ".codex" / "config.toml"],
            ("codex", "plugins"): [root / ".codex" / "config.toml"],
            ("codex", "rules"): [root / "AGENTS.md"],
            ("codex", "hooks"): [root / ".codex" / "hooks.json"],
            ("codex", "skills"): [root / ".agents" / "skills" / name],
            ("codex", "agents"): [root / ".codex" / "agents" / f"{name}.toml"],
        }
        return [str(f) for f in table.get((provider.id, kind), []) if git_tracked(f)]

    # ---- plan ----------------------------------------------------------------
    def plan(self, scope="global", path=None, kinds=None, providers=None, refs=None):
        self._cache = {}
        kinds = kinds or COMPONENT_KINDS
        upto = {"global": "global", "project": "project", "worktree": "worktree"}[scope]
        if scope != "global" and not path:
            raise Refused("project and worktree plans need a folder")
        resolution = resolve(self.registry, path, upto=upto)["components"]
        base = resolve(self.registry, None, upto="global")["components"] if scope != "global" else None
        items = []
        components = [c for c in self.registry.list() if c.get("kind") in kinds and "invalid" not in c]
        for component in components:
            ref = f"{component['kind']}/{component['id']}"
            if refs and ref not in refs:
                continue
            for provider, target in self.targets(scope, path):
                if providers and provider.id not in providers:
                    continue
                items.append(self.plan_item(component, provider, target, resolution.get(ref),
                                            base.get(ref) if base else None))
        return {"scope": scope, "path": path, "items": items,
                "summary": summarize(items), "planned_at": now(), "revision": self.registry.revision()}

    def plan_item(self, component, provider, target, effective, base_effective):
        kind, ref = component["kind"], f"{component['kind']}/{component['id']}"
        name = self.native_name(component)
        state, origin = state_for(effective, provider.id)
        item = {"ref": ref, "kind": kind, "id": component["id"], "name": name, "provider": provider.id,
                "target": target.to_json(), "target_key": target.key, "desired": state, "origin": origin,
                "ops": [], "issues": [], "conflict": None, "before": None, "after": None, "tracked": []}
        compatible = not component.get("providers") or provider.id in component["providers"]
        cap = provider.capabilities().get(kind, {})
        if not compatible or cap.get("support") == "no":
            item["status"] = "unsupported"
            item["issues"].append({"level": "info", "message": cap.get("note") or f"not marked compatible with {provider.name}"})
            return item
        current_all = self.entries(provider, kind, target)
        if isinstance(current_all, Exception):
            item["status"] = "error"
            item["issues"].append({"level": "error", "message": str(current_all)})
            return item
        overrides = (effective or {}).get("overrides")
        view = self.view_for(component, provider, overrides)
        user_target = provider.scope_for("global", None)
        user_entries = self.entries(provider, kind, user_target) if target.scope != "user" else current_all
        user_entries = {} if isinstance(user_entries, Exception) else user_entries
        # values kept only natively (secrets) may come from this agent's own user-level entry
        native_source = current_all.get(name) if current_all.get(name) and current_all[name].entry else user_entries.get(name)
        rendered, render_issues = provider.render(kind, view, target, native_source)
        current = provider.match(kind, target, name, rendered, current_all) if rendered else current_all.get(name)
        owned = self.owned(target, kind, ref)
        if owned and owned.get("name") and owned["name"] != name and kind not in ("hooks", "permissions"):
            current = current or current_all.get(owned["name"])
        owned_current = current_all.get(owned["name"]) if owned and owned.get("name") in current_all else None
        if kind in ("hooks", "permissions") and owned and not current:
            owned_current = current_all.get(owned.get("name")) or (current_all.get("*") if kind == "permissions" else None)
        item["before"] = (current or owned_current).to_json() if (current or owned_current) else None
        if rendered is not None:
            item["after"] = {"entry": redact_entry({k: v for k, v in rendered.items() if k != "files"}) if isinstance(rendered, dict) else rendered,
                             "files": sorted((rendered or {}).get("files", {}).keys()) or None}
        toggles = target.scope in TOGGLE_AT.get((provider.id, kind), set())

        # What should be there natively?
        if target.scope == "user" or base_effective is None:
            if state == "enabled":
                want = "present"
            else:
                want = "off" if toggles and current is not None else "absent"
        else:
            base_state, _ = state_for(base_effective, provider.id)
            if state == "enabled":
                base_view = self.view_for(component, provider, (base_effective or {}).get("overrides"))
                base_rendered, _ = provider.render(kind, base_view, user_target, user_entries.get(name)) \
                    if base_state == "enabled" else (None, [])
                inherit = base_state == "enabled" and base_rendered is not None and \
                    stable_hash(strip_files(base_rendered)) == stable_hash(strip_files(rendered))
                want = "inherit" if inherit else "present"
            else:
                want = "off-here" if base_state == "enabled" else "absent"
        item["want"] = want
        # Rendering problems matter only when we'd write the rendered entry.
        if want == "present":
            item["issues"].extend(render_issues)
        else:
            item["issues"].extend({**i, "level": "info"} for i in render_issues if i["level"] != "info")

        if kind == "plugins":
            if current is None and want == "inherit":
                item["status"] = "applied"
                return item
            if current is None and want in ("absent", "off-here") and name in user_entries:
                current = None  # falls through to the off-here switch below
            elif current is None:
                installed = name in user_entries
                if state == "enabled" and not installed:
                    item["issues"].append({"level": "error", "message": "not installed; install it from the agent first"})
                item["status"] = "error" if state == "enabled" and not installed else ("applied" if state == "enabled" else "disabled")
                return item
            want = {"present": "present", "inherit": "present", "absent": "off", "off-here": "off"}[want] if toggles else want
        blocking = any(i["level"] == "error" for i in item["issues"])
        if want == "present" and rendered is None:
            item["status"] = "error"
            return item

        # Ownership / external change checks.
        if current is not None and owned and owned.get("hash") not in (None, current.hash) \
                and not (want == "present" and self.same(provider, kind, current, rendered)):
            item["conflict"] = "changed outside Agent Manager since the last apply"
        if want == "present" and current is not None and not owned and not self.same(provider, kind, current, rendered) \
                and kind not in ("plugins",):
            item["conflict"] = "a native entry with this name exists and isn't managed; import it or rename"

        ops = []
        if want == "present":
            if kind == "plugins":
                if current is not None and not current.enabled:
                    ops.append({"op": "enable"})
            else:
                if current is None or not self.same(provider, kind, current, rendered):
                    ops.append({"op": "write"})
                if current is not None and not current.enabled and toggles:
                    ops.append({"op": "enable"})
                if not owned and current is not None and self.same(provider, kind, current, rendered) and not ops:
                    ops.append({"op": "adopt"})
            if target.scope != "user" and kind == "mcp" and current is not None and not current.enabled and not toggles:
                ops.append({"op": "enable"})
        elif want == "off":
            if current is not None and current.enabled:
                ops.append({"op": "disable"})
        elif want == "absent":
            if owned and (current is not None or owned_current is not None):
                ops.append({"op": "remove"})
        elif want == "inherit":
            if owned and owned.get("written") and (current is not None or owned_current is not None):
                ops.append({"op": "remove"})
            if (current_all.get(name) is not None and not current_all[name].enabled and toggles):
                ops.append({"op": "enable"})
        elif want == "off-here":
            if (provider.id, kind) in (("claude", "mcp"), ("codex", "mcp"), ("claude", "plugins"), ("codex", "plugins")):
                here = current_all.get(name)
                if here is None or here.enabled:
                    ops.append({"op": "disable"})
            else:
                item["issues"].append({"level": "error", "message":
                                       f"{provider.name} can't turn off a user-level {kind[:-1]} for one project"})
        if provider.id == "claude" and kind == "mcp" and target.scope == "user" and want == "absent" and ops \
                and current is not None and current.secrets:
            item["issues"].append({"level": "error", "message":
                                   "removing this server from Claude's user config would lose values only stored there "
                                   "(" + ", ".join(current.secrets) + "); disable it per project instead"})
        item["ops"] = ops
        item["tracked"] = self.tracked_files(provider, kind, target, name) if ops else []
        if kind == "mcp" and ops and provider.id == "codex" and target.scope == "project" and not provider.trusted(target.path):
            item["issues"].append({"level": "warning", "message": "Codex loads .codex/config.toml only for trusted projects"})
        blocking = any(i["level"] == "error" for i in item["issues"])
        if item["conflict"]:
            item["status"] = "conflict"
        elif blocking:
            item["status"] = "error"
        elif ops and any(o["op"] != "adopt" for o in ops):
            item["status"] = "pending"
        elif state == "enabled":
            item["status"] = "applied"
        else:
            item["status"] = "disabled"
        item["_rendered"] = rendered
        return item

    # ---- apply ---------------------------------------------------------------------
    def apply(self, scope="global", path=None, kinds=None, refs=None, providers=None,
              allow_tracked=False, force=False, expect_revision=None):
        with locked(self.lock):
            plan = self.plan(scope, path, kinds, providers, refs)
            if expect_revision is not None and plan["revision"] != expect_revision:
                raise Conflict("the registry changed since the preview; review the new plan")
            op_id = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
            backup = Backup(self.backups, op_id, f"apply {scope} {path or ''}".strip())
            results = []
            for item in plan["items"]:
                if not item["ops"]:
                    continue
                result = {k: item[k] for k in ("ref", "provider", "target_key", "ops")}
                if item["conflict"] and not force:
                    result.update(status="skipped", reason=item["conflict"])
                elif any(i["level"] == "error" for i in item["issues"]):
                    result.update(status="skipped", reason="; ".join(i["message"] for i in item["issues"] if i["level"] == "error"))
                elif item["tracked"] and not allow_tracked:
                    result.update(status="skipped", reason="git-tracked: " + ", ".join(item["tracked"]) + " (needs consent)")
                else:
                    try:
                        self.execute(item, backup)
                        result["status"] = "applied"
                    except (Refused, Conflict, OSError, ValueError) as error:
                        result.update(status="failed", reason=str(error))
                results.append(result)
            manifest = backup.save({"scope": scope, "path": path, "results": results, "created": now(),
                                    "registry_revision": plan["revision"]}) if backup.changes else None
            return {"op": op_id if manifest else None, "results": results,
                    "applied": sum(r["status"] == "applied" for r in results),
                    "skipped": sum(r["status"] == "skipped" for r in results),
                    "failed": sum(r["status"] == "failed" for r in results)}

    def execute(self, item, backup):
        provider = self.providers[item["provider"]]
        target = Target(**item["target"])
        kind, ref, name = item["kind"], item["ref"], item["name"]
        rendered = item.get("_rendered")
        owned = self.owned(target, kind, ref) or {}
        start = len(backup.changes)
        extra = None
        for op in item["ops"]:
            if op["op"] == "write":
                if owned.get("name") and owned["name"] != name and kind not in ("hooks", "permissions"):
                    provider.write(kind, target, owned["name"], None, backup, prior=owned)
                extra = provider.write(kind, target, name, rendered, backup, prior=owned)
            elif op["op"] == "remove":
                provider.write(kind, target, owned.get("name", name), None, backup, prior=owned)
            elif op["op"] in ("enable", "disable"):
                provider.set_enabled(kind, target, name, op["op"] == "enable", backup)
        for change in backup.changes[start:]:
            change.setdefault("provider", provider.id)
        self._cache.pop((provider.id, kind, target.key), None)
        fresh = provider.entries(kind, target)
        native = provider.match(kind, target, name, rendered, fresh) if rendered else fresh.get(name)
        if any(o["op"] == "remove" for o in item["ops"]) and not any(o["op"] == "write" for o in item["ops"]):
            self.set_owned(target, kind, ref, None if item.get("want") != "off-here" else {"name": name, "written": False})
        else:
            written = any(o["op"] == "write" for o in item["ops"]) or owned.get("written", False) or item.get("want") == "present"
            self.set_owned(target, kind, ref, {"name": native.name if native else name,
                                                "hash": native.hash if native else None,
                                                "written": written and item.get("want") != "off-here",
                                                "adopted": all(o["op"] == "adopt" for o in item["ops"]),
                                                **(extra or {})})

    # ---- rollback ------------------------------------------------------------------
    def backups_list(self, limit=30):
        items = []
        for manifest in sorted(self.backups.glob("*/manifest.json"), reverse=True)[:limit]:
            data = json.loads(manifest.read_text())
            items.append({"op": data["op"], "description": data["description"], "created": data.get("created"),
                          "changes": len(data["changes"]), "rolled_back": data.get("rolled_back"),
                          "results": data.get("results", [])})
        return items

    def rollback(self, op_id, force=False):
        directory = self.backups / op_id
        manifest = json.loads(read_text(directory / "manifest.json") or "null") or {}
        if not manifest:
            raise Refused(f"no backup {op_id}")
        backup = Backup(self.backups, op_id, manifest["description"])
        undone, failed = [], []
        with locked(self.lock):
            for change in reversed(manifest["changes"]):
                provider = self.providers.get(change.get("provider", "claude"))
                try:
                    provider.undo(change, backup, force=force)
                    undone.append(change.get("path") or change.get("name"))
                except (Refused, Conflict, OSError) as error:
                    failed.append({"change": change.get("path") or change.get("name"), "reason": str(error)})
            if not failed:
                manifest["rolled_back"] = now()
                atomic_write(directory / "manifest.json", json.dumps(manifest, indent=2) + "\n", mode=0o600)
                # ownership as it was before: forget what that apply wrote
                data = self.owned_all()
                for result in manifest.get("results", []):
                    if result.get("status") == "applied":
                        node = data.get("targets", {}).get(result["target_key"], {})
                        node.get(result["ref"].split("/")[0], {}).pop(result["ref"], None)
                self._save_owned(data)
        return {"op": op_id, "undone": undone, "failed": failed}


def strip_files(rendered):
    if isinstance(rendered, dict) and "files" in rendered:
        return {**rendered, "files": {k: sha(v)[:16] for k, v in rendered["files"].items()}}
    return rendered


def summarize(items):
    counts = {}
    for item in items:
        counts[item.get("status", "unknown")] = counts.get(item.get("status", "unknown"), 0) + 1
    return counts


def public(plan):
    """Plan without rendered native values (those can carry secrets)."""
    return {**plan, "items": [{k: v for k, v in i.items() if not k.startswith("_")} for i in plan["items"]]}
