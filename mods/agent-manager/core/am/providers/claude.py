"""Claude Code adapter.

Native layout (Claude Code 2.1.x):
  ~/.claude.json            mcpServers (user scope), projects[<path>].mcpServers (local scope),
                            projects[<path>].disabledMcpServers (per-project off switch)
  <project>/.mcp.json       project scope (usually git-tracked)
  ~/.claude/settings.json   hooks, permissions, enabledPlugins, voice  (user)
  <project>/.claude/settings.local.json  same keys, per project, not shared
  ~/.claude/skills/<name>/SKILL.md, <project>/.claude/skills/<name>/
  ~/.claude/agents/<name>.md, <project>/.claude/agents/<name>.md
  ~/.claude/CLAUDE.md, <project>/CLAUDE.md
  ~/.claude/sessions/<pid>.json -> sessionId; ~/.claude/projects/<cwd>/<id>.jsonl

MCP servers are written with the official `claude mcp add-json/remove`
commands (JSON on stdin, so values never show in `ps`). OAuth is done with
`claude mcp login/logout` in a visible terminal; tokens stay in Claude's store.
"""

from __future__ import annotations

import copy
import json
import os
import re
from pathlib import Path

from ..fsutil import Refused, json_update, read_text
from .base import (NO, PARTIAL, YES, AgentProvider, Backup, NativeEntry, Target, frontmatter, issue,
                   managed_blocks, materialize_skill, parse_frontmatter, remove_file_tracked, remove_skill_dir,
                   run_cli, set_managed_block, skill_entries, write_file_tracked, write_skill_dir)

ENV_REF = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-[^}]*)?\}$")


class ClaudeCodeProvider(AgentProvider):
    id = "claude"
    name = "Claude Code"
    binary = "claude"

    # -- paths ---------------------------------------------------------------
    @property
    def config_dir(self) -> Path:
        return Path(self.env.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")

    @property
    def state_file(self) -> Path:
        if self.env.get("CLAUDE_CONFIG_DIR"):
            return Path(self.env["CLAUDE_CONFIG_DIR"]) / ".claude.json"
        return Path.home() / ".claude.json"

    def settings_file(self, target: Target) -> Path:
        if target.scope == "user":
            return self.config_dir / "settings.json"
        if target.scope == "project":
            return Path(target.path) / ".claude" / "settings.json"
        return Path(target.path) / ".claude" / "settings.local.json"

    def capabilities(self):
        return {
            "mcp": {"support": YES},
            "mcp.stdio": {"support": YES},
            "mcp.http": {"support": YES},
            "mcp.sse": {"support": YES},
            "mcp.ws": {"support": PARTIAL, "note": "add-json accepts ws; health check only"},
            "mcp.toggle": {"support": PARTIAL, "note": "per-project disable (disabledMcpServers); user scope has no switch, the entry is removed"},
            "mcp.oauth": {"support": YES, "note": "claude mcp login/logout"},
            "mcp.health": {"support": YES, "note": "claude mcp list/get health check"},
            "mcp.tools": {"support": NO, "note": "the CLI does not list tools; Agent Manager probes the server itself"},
            "mcp.env_refs": {"support": YES, "note": "${VAR} expansion"},
            "skills": {"support": YES},
            "skills.toggle": {"support": NO, "note": "no native switch; disabling removes the managed folder"},
            "agents": {"support": YES},
            "hooks": {"support": YES},
            "hooks.toggle": {"support": NO, "note": "disabling removes the managed hook entry"},
            "rules": {"support": YES, "note": "managed block in CLAUDE.md"},
            "plugins": {"support": PARTIAL, "note": "enable/disable installed plugins (enabledPlugins); install with /plugin"},
            "plugins.toggle": {"support": YES},
            "permissions": {"support": YES, "note": "permissions.allow/ask/deny rules"},
            "profiles.native": {"support": NO, "note": "Claude Code has no config profiles; Agent Manager profiles apply as scopes"},
            "session.launch": {"support": PARTIAL, "note": "--mcp-config adds servers; a session can't turn a configured server off"},
            "usage": {"support": YES, "note": "~/.claude/sessions/<pid>.json + transcript JSONL"},
            "voice": {"support": YES, "note": "voice:pushToTalk (hold or tap mode)"},
        }

    def scope_for(self, registry_scope, path, project_targets=None):
        if registry_scope == "global":
            return Target("claude", "user")
        choice = (project_targets or {}).get("claude", "local")
        return Target("claude", "project" if choice == "project" else "local", path)

    # -- MCP -------------------------------------------------------------------
    def _state(self):
        raw = read_text(self.state_file)
        try:
            return json.loads(raw) if raw else {}
        except ValueError:
            raise Refused(f"{self.state_file} is not valid JSON")

    def _project_state(self, path):
        projects = self._state().get("projects", {})
        return projects.get(os.path.realpath(path)) or projects.get(path) or {}

    def mcp_servers(self, target: Target) -> dict:
        if target.scope == "user":
            return self._state().get("mcpServers", {}) or {}
        if target.scope == "local":
            return self._project_state(target.path).get("mcpServers", {}) or {}
        raw = read_text(Path(target.path) / ".mcp.json")
        return (json.loads(raw).get("mcpServers", {}) if raw else {}) or {}

    def disabled_mcp(self, path) -> list:
        return list(self._project_state(path).get("disabledMcpServers", []) or [])

    def entries(self, kind, target):
        if kind == "mcp":
            disabled = set(self.disabled_mcp(target.path)) if target.path else set()
            location = str(self.state_file) if target.scope != "project" else str(Path(target.path) / ".mcp.json")
            found = {name: NativeEntry(name, entry, enabled=name not in disabled, location=location,
                                       secrets=secret_keys(entry))
                     for name, entry in self.mcp_servers(target).items()}
            for name in disabled - set(found):  # a user-level server switched off for this folder
                found[name] = NativeEntry(name, {}, enabled=False, location=str(self.state_file), external=True,
                                          note="user-level server disabled for this project")
            return found
        if kind == "skills":
            base = self.config_dir / "skills" if target.scope == "user" else Path(target.path) / ".claude" / "skills"
            return skill_entries(base, target.scope)
        if kind == "agents":
            base = self.config_dir / "agents" if target.scope == "user" else Path(target.path) / ".claude" / "agents"
            found = {}
            if base.is_dir():
                for file in sorted(base.glob("*.md")):
                    meta, body = parse_frontmatter(read_text(file) or "")
                    found[file.stem] = NativeEntry(file.stem, {"meta": meta, "body": body}, location=str(file))
            return found
        if kind == "rules":
            file = self.rules_file(target)
            blocks = managed_blocks(read_text(file) or "")
            return {bid: NativeEntry(bid, {"body": body}, location=str(file)) for bid, body in blocks.items()}
        if kind == "hooks":
            settings = self._settings(target)
            found = {}
            for event, groups in (settings.get("hooks") or {}).items():
                for gi, group in enumerate(groups or []):
                    for hook in group.get("hooks") or []:
                        entry = {"event": event, "matcher": group.get("matcher"), "handler": hook}
                        name = hook_name(entry)
                        found[name] = NativeEntry(name, entry, location=str(self.settings_file(target)))
            return found
        if kind == "plugins":
            settings = self._settings(target)
            return {name: NativeEntry(name, {"plugin": name}, enabled=bool(on), location=str(self.settings_file(target)))
                    for name, on in (settings.get("enabledPlugins") or {}).items()}
        if kind == "permissions":
            perms = self._settings(target).get("permissions") or {}
            rules = {b: list(perms.get(b) or []) for b in ("allow", "ask", "deny") if perms.get(b)}
            return {"*": NativeEntry("*", {"rules": rules}, location=str(self.settings_file(target)))} if rules else {}
        return {}

    def render(self, kind, view, target, current):
        spec = view.get("spec") or {}
        if kind == "mcp":
            return render_mcp(spec, current)
        if kind == "skills":
            return {"files": view.get("_files") or {}}, []
        if kind == "agents":
            meta = {"name": view["id"], "description": spec.get("description") or view.get("description") or ""}
            for key in ("tools", "model", "color", "permissionMode"):
                if spec.get(key):
                    meta[key] = spec[key]
            if not meta["description"]:
                return None, [issue("error", "Claude agents need a description")]
            return {"meta": meta, "body": view.get("body") or ""}, []
        if kind == "rules":
            return {"body": view.get("body") or ""}, []
        if kind == "hooks":
            if spec.get("provider") not in (None, "claude"):
                return None, [issue("error", "hook semantics differ between agents; this hook is for " + spec["provider"])]
            handler = spec.get("handler") or {}
            if not spec.get("event") or not handler.get("command") and handler.get("type", "command") == "command":
                return None, [issue("error", "a hook needs an event and a command")]
            return {"event": spec["event"], "matcher": spec.get("matcher"), "handler": handler}, []
        if kind == "plugins":
            return {"plugin": spec.get("plugin") or view["id"]}, []
        if kind == "permissions":
            rules = spec.get("claude") or spec
            return {"rules": {b: list(rules.get(b) or []) for b in ("allow", "ask", "deny")}}, []
        return None, [issue("error", f"unknown kind {kind}")]

    def rules_file(self, target):
        return self.config_dir / "CLAUDE.md" if target.scope == "user" else Path(target.path) / "CLAUDE.md"

    def _settings(self, target):
        raw = read_text(self.settings_file(target))
        return json.loads(raw) if raw and raw.strip() else {}

    # -- writes ----------------------------------------------------------------
    def match(self, kind, target, name, rendered, current):
        """Find the native entry a rendered component corresponds to."""
        if kind == "hooks":
            return current.get(hook_name(rendered)) if rendered else None
        if kind == "permissions":
            have = (current.get("*").entry["rules"] if current.get("*") else {})
            if rendered and all(r in have.get(b, []) for b, rules in rendered["rules"].items() for r in rules):
                return NativeEntry(name, rendered, location=str(self.settings_file(target)))
            return None
        return current.get(name)

    def write(self, kind, target, name, entry, backup: Backup, prior=None):
        if kind == "mcp":
            return self._write_mcp(target, name, entry, backup)
        if kind == "skills":
            dest = (self.config_dir / "skills" if target.scope == "user" else Path(target.path) / ".claude" / "skills") / name
            return remove_skill_dir(dest, backup) if entry is None else write_skill_dir(dest, entry["files"], backup)
        if kind == "agents":
            base = self.config_dir / "agents" if target.scope == "user" else Path(target.path) / ".claude" / "agents"
            path = base / f"{name}.md"
            return remove_file_tracked(path, backup, "agent") if entry is None else \
                write_file_tracked(path, frontmatter(entry["meta"], entry["body"]), backup, "agent")
        if kind == "rules":
            path = self.rules_file(target)
            text = read_text(path) or ""
            return write_file_tracked(path, set_managed_block(text, name, None if entry is None else entry["body"]), backup, "rules")
        if kind == "hooks":
            old = (prior or {}).get("name")
            return self._settings_update(target, backup, lambda data: put_hook(data, old, entry))
        if kind == "plugins":
            raise Refused("Claude plugins are installed with /plugin; Agent Manager only switches installed ones on and off")
        if kind == "permissions":
            added = {}
            self._settings_update(target, backup, lambda data: added.update(put_permissions(data, (prior or {}).get("added") or {}, entry)))
            return {"added": added}
        raise Refused(f"cannot write {kind}")

    def _settings_update(self, target, backup, mutate):
        path = self.settings_file(target)
        before = read_text(path)
        json_update(path, mutate)
        after = read_text(path)
        if backup and before != after:
            backup.snapshot_file(path, before, after, "settings")

    def set_enabled(self, kind, target, name, enabled, backup):
        if kind == "plugins":
            return self._settings_update(target, backup, lambda d: d.setdefault("enabledPlugins", {}).__setitem__(name, bool(enabled)))
        if kind == "mcp" and target.scope in ("local", "project"):
            path = os.path.realpath(target.path)

            def mutate(data):
                project = data.setdefault("projects", {}).setdefault(path, {})
                disabled = [n for n in project.get("disabledMcpServers", []) or [] if n != name]
                if not enabled:
                    disabled.append(name)
                project["disabledMcpServers"] = disabled
            before = self.disabled_mcp(target.path)
            json_update(self.state_file, mutate)
            backup.record({"type": "claude-disabled", "path": path, "name": name, "before": before})
            return
        raise Refused(f"Claude Code has no native switch for {kind} at {target.scope} scope")

    def _write_mcp(self, target, name, entry, backup):
        before = copy.deepcopy(self.mcp_servers(target).get(name))
        cwd = target.path if target.scope != "user" else None
        if before is not None:
            out = run_cli([self.binary, "mcp", "remove", "-s", target.scope, name], cwd=cwd)
            if out["code"] != 0:
                raise Refused(f"claude mcp remove failed: {out['stderr'].strip() or out['stdout'].strip()}")
        if entry is not None:
            out = run_cli([self.binary, "mcp", "add-json", "-s", target.scope, name, "-"], cwd=cwd,
                          stdin=json.dumps(entry))
            if out["code"] != 0:
                if before is not None:  # put the old one back before failing
                    run_cli([self.binary, "mcp", "add-json", "-s", target.scope, name, "-"], cwd=cwd, stdin=json.dumps(before))
                raise Refused(f"claude mcp add-json failed: {out['stderr'].strip() or out['stdout'].strip()}")
        backup.record({"type": "claude-mcp", "scope": target.scope, "path": cwd, "name": name, "before": before})

    def undo(self, change, backup, force=False):
        if change["type"] == "claude-mcp":
            before = json.loads(backup.blob(change["blob"]) or "null")
            target = Target("claude", change["scope"], change["path"])
            current = self.mcp_servers(target).get(change["name"])
            if current is not None:
                run_cli([self.binary, "mcp", "remove", "-s", change["scope"], change["name"]], cwd=change["path"])
            if before is not None:
                out = run_cli([self.binary, "mcp", "add-json", "-s", change["scope"], change["name"], "-"],
                              cwd=change["path"], stdin=json.dumps(before))
                if out["code"] != 0:
                    raise Refused(out["stderr"].strip())
            return
        if change["type"] == "claude-disabled":
            before = json.loads(backup.blob(change["blob"]) or "[]")
            json_update(self.state_file, lambda d: d.setdefault("projects", {}).setdefault(change["path"], {})
                        .__setitem__("disabledMcpServers", before))
            return
        return super().undo(change, backup, force)

    # -- runtime -----------------------------------------------------------------
    def mcp_runtime(self, target: Target) -> dict:
        """Claude's own health check: ✔ Connected / ! Needs authentication / ✗ Failed."""
        out = run_cli([self.binary, "mcp", "list"], cwd=target.path or str(Path.home()), timeout=90)
        states = {}
        for line in out["stdout"].splitlines():
            match = re.match(r"^(.+?): .* - (.+)$", line.strip())
            if not match:
                continue
            name, status = match.group(1), match.group(2)
            if "Connected" in status:
                state = "connected"
            elif "authenticat" in status.lower():
                state = "auth_required"
            elif "Pending approval" in status:
                state = "pending"
            elif "disabled" in status.lower():
                state = "disabled"
            elif "Failed" in status or "✗" in status:
                state = "error"
            else:
                state = "unknown"
            states[name] = {"state": state, "detail": status, "source": "claude mcp list"}
        if out["code"] != 0 and not states:
            return {"_error": out["stderr"].strip() or "claude mcp list failed"}
        return states

    def mcp_login_argv(self, name, logout=False):
        return [self.binary, "mcp", "logout" if logout else "login", name]

    def files_to_watch(self):
        return [str(self.state_file), str(self.config_dir / "settings.json"), str(self.config_dir / "skills"),
                str(self.config_dir / "agents"), str(self.config_dir / "CLAUDE.md")]

    def launch_argv(self, session):
        """Session scope: extra servers via --mcp-config (a temp file without secrets)."""
        argv, notes = [self.binary], []
        servers = session.get("mcp_add") or {}
        if servers:
            argv += ["--mcp-config", json.dumps({"mcpServers": servers})]
        if session.get("mcp_off"):
            notes.append("Claude Code can't switch off a configured server for one session; use a project override")
        return {"argv": argv, "notes": notes}

    # -- import --------------------------------------------------------------------
    def import_components(self):
        found = []
        user = Target("claude", "user")
        for name, native in self.entries("mcp", user).items():
            found.append({"kind": "mcp", "name": name, "native": native, "target": user, "spec": spec_from_claude(native.entry)})
        for kind in ("skills", "agents", "hooks", "plugins", "permissions"):
            for name, native in self.entries(kind, user).items():
                found.append({"kind": kind, "name": name, "native": native, "target": user})
        return found


def secret_keys(entry):
    keys = []
    for field in ("env", "headers"):
        for name, value in (entry.get(field) or {}).items():
            if not (isinstance(value, str) and ENV_REF.match(value)):
                keys.append(f"{field}.{name}")
    return keys


def spec_from_claude(entry: dict) -> dict:
    """Native Claude MCP entry -> registry spec (literal values become {"native": true})."""
    transport = entry.get("type") or ("http" if entry.get("url") else "stdio")
    spec = {"transport": transport}
    for key in ("command", "args", "url", "cwd"):
        if entry.get(key) not in (None, [], ""):
            spec[key] = entry[key]
    for field in ("env", "headers"):
        values = entry.get(field) or {}
        if values:
            refs = {}
            for name, value in values.items():
                match = ENV_REF.match(value) if isinstance(value, str) else None
                refs[name] = {"env": match.group(1)} if match else {"native": True}
            spec[field] = refs
    if entry.get("oauth"):
        spec["oauth"] = {k: v for k, v in entry["oauth"].items() if "secret" not in k.lower()}
    return spec


def render_mcp(spec: dict, current: NativeEntry | None):
    issues = []
    transport = spec.get("transport", "stdio")
    entry = {"type": transport}
    if transport == "stdio":
        if not spec.get("command"):
            return None, [issue("error", "stdio server needs a command")]
        entry["command"] = spec["command"]
        entry["args"] = list(spec.get("args") or [])
    elif transport in ("http", "sse", "ws"):
        if not spec.get("url"):
            return None, [issue("error", f"{transport} server needs a url")]
        entry["url"] = spec["url"]
    else:
        return None, [issue("error", f"Claude Code has no '{transport}' transport")]
    for field in ("env", "headers"):
        values = {}
        for name, ref in (spec.get(field) or {}).items():
            if isinstance(ref, dict) and "env" in ref:
                values[name] = "${" + ref["env"] + "}"
            elif isinstance(ref, dict) and "value" in ref:
                values[name] = str(ref["value"])
            elif isinstance(ref, dict) and ref.get("native"):
                existing = ((current.entry if current else {}) or {}).get(field, {}).get(name)
                if existing is None:
                    issues.append(issue("error", f"{field}.{name} is kept only in another agent's config; "
                                                 f"set an env reference for Claude Code", field=f"{field}.{name}"))
                else:
                    values[name] = existing
        if values:
            entry[field] = values
    if field_unsupported := [k for k in ("enabled_tools", "disabled_tools", "startup_timeout_sec", "tool_timeout_sec") if spec.get(k)]:
        issues.append(issue("warning", "Codex-only options ignored for Claude Code: " + ", ".join(field_unsupported)))
    if spec.get("cwd") and transport == "stdio":
        issues.append(issue("warning", "Claude Code starts stdio servers in the project folder; cwd is ignored"))
    if spec.get("oauth"):
        entry["oauth"] = spec["oauth"]
    if issues and any(i["level"] == "error" for i in issues):
        return None, issues
    return entry, issues


def hook_name(entry):
    from ..fsutil import stable_hash
    return "h-" + stable_hash({"event": entry.get("event"), "matcher": entry.get("matcher") or None,
                               "handler": entry.get("handler")})


def put_hook(data, old_name, entry):
    """Remove the hook we wrote before (by content), add the new one. Nothing else moves."""
    hooks = data.setdefault("hooks", {})
    if old_name:
        for event in list(hooks):
            groups = hooks[event] or []
            for group in groups:
                group["hooks"] = [h for h in group.get("hooks") or []
                                  if hook_name({"event": event, "matcher": group.get("matcher"), "handler": h}) != old_name]
            hooks[event] = [g for g in groups if g.get("hooks")]
            if not hooks[event]:
                del hooks[event]
    if entry is not None:
        group = {"hooks": [dict(entry["handler"])]}
        if entry.get("matcher"):
            group = {"matcher": entry["matcher"], **group}
        hooks.setdefault(entry["event"], []).append(group)
    if not hooks:
        data.pop("hooks", None)


def put_permissions(data, previously_added, entry):
    """Take back only the rules we added earlier, then add the new ones.
    Returns what we added this time (kept in Agent Manager's own state)."""
    perms = data.setdefault("permissions", {})
    for bucket, rules in (previously_added or {}).items():
        perms[bucket] = [r for r in perms.get(bucket) or [] if r not in rules]
    added = {}
    if entry is not None:
        for bucket, rules in entry["rules"].items():
            current = perms.setdefault(bucket, [])
            new = [r for r in rules if r not in current]
            current.extend(new)
            if new:
                added[bucket] = new
    for bucket in ("allow", "ask", "deny"):
        if bucket in perms and not perms[bucket]:
            del perms[bucket]
    if not perms:
        data.pop("permissions", None)
    return added
