"""Import existing native configuration into the registry, without copying secrets.

Same-named components found in both agents become one component: the shared
spec comes from the first agent, the other agent's differences go to
overrides/<provider>. Imported entries are adopted (Agent Manager owns them
from now on) and the Global scope reflects what was on natively.

Import never writes native configs, and never overwrites a registry component
that already exists with different content (reported as a conflict).
"""

from __future__ import annotations

from pathlib import Path

from .fsutil import read_text, sha
from .providers.base import Target, parse_frontmatter
from .reconcile import Engine
from .registry import safe_id, set_component_state


def _skill_files(location: str) -> dict:
    files = {}
    root = Path(location)
    for item in sorted(root.rglob("*")):
        if item.is_file() and item.name != ".DS_Store":
            files[str(item.relative_to(root))] = item.read_bytes()
    return files


def build(found: list) -> dict:
    """Group native findings by (kind, id) into registry components."""
    grouped = {}
    for f in found:
        kind, native, provider = f["kind"], f["native"], f["target"].provider
        if native.external:
            continue
        if kind == "mcp":
            cid = safe_id(f["name"])
            spec = f["spec"]
        elif kind == "skills":
            cid = safe_id(f["name"])
            files = _skill_files(native.location)
            spec = {"files": files}
        elif kind == "agents":
            cid = safe_id(f["name"])
            if provider == "claude":
                meta, body = native.entry["meta"], native.entry["body"]
                tools = [t.strip() for t in meta.get("tools", "").split(",") if t.strip()]
                spec = {"description": meta.get("description", ""), "body": body,
                        "claude": {k: v for k, v in {"tools": tools, "model": meta.get("model"), "color": meta.get("color")}.items() if v}}
            else:
                e = native.entry
                spec = {"description": e.get("description", ""), "body": e.get("developer_instructions", ""),
                        "codex": {k: e[k] for k in ("model", "model_reasoning_effort", "sandbox_mode") if k in e}}
        elif kind == "hooks":
            e = native.entry
            cid = safe_id(f"{provider}-{e['event']}-{native.name[2:10]}")
            spec = {"provider": provider, "event": e["event"], "matcher": e.get("matcher"), "handler": e["handler"]}
        elif kind == "plugins":
            cid = safe_id(f"{provider}.{f['name']}")
            spec = {"plugin": f["name"], "provider": provider}
        elif kind == "permissions":
            cid = safe_id(f"{provider}-user-permissions")
            spec = {provider: native.entry.get("rules") if provider == "claude" else native.entry, "provider": provider}
        else:
            continue
        key = (kind, cid)
        group = grouped.setdefault(key, {"kind": kind, "id": cid, "native": {}, "specs": {}})
        group["native"][provider] = native
        group["specs"][provider] = spec
    return grouped


def to_component(group) -> dict:
    kind, cid, specs = group["kind"], group["id"], group["specs"]
    providers = sorted(specs)
    first = providers[0]
    component = {"kind": kind, "id": cid, "name": cid, "providers": providers,
                 "source": {"type": "imported", "from": providers}, "trusted": True, "overrides": {}}
    if kind == "mcp":
        component["spec"] = {k: v for k, v in specs[first].items() if k != "_codex"}
        for provider in providers:
            spec = specs[provider]
            diff = {k: v for k, v in spec.items() if component["spec"].get(k) != v and k != "_codex"}
            if spec.get("_codex"):
                diff["_codex"] = spec["_codex"]
            if diff:
                component["overrides"][provider] = diff
    elif kind == "skills":
        shared = specs[first]["files"]
        component["body"] = shared.get("SKILL.md", b"").decode("utf-8", "replace")
        meta, _ = parse_frontmatter(component["body"])
        component["description"] = meta.get("description", "")
        component["spec"] = {}
        component["_files"] = {first: shared}
        component["body_overrides"] = {}
        for provider in providers[1:]:
            other = specs[provider]["files"]
            if other.get("SKILL.md", b"").decode("utf-8", "replace") != component["body"]:
                component["body_overrides"][provider] = other.get("SKILL.md", b"").decode("utf-8", "replace")
            component["_files"][provider] = other
    elif kind == "agents":
        component["description"] = specs[first]["description"]
        component["body"] = specs[first]["body"]
        component["spec"] = {}
        component["body_overrides"] = {p: specs[p]["body"] for p in providers[1:] if specs[p]["body"] != component["body"]}
        for p in providers:
            extra = dict(specs[p].get(p) or {})
            if specs[p]["description"] != component["description"]:
                extra["description"] = specs[p]["description"]
            if extra:
                component["overrides"][p] = extra
    else:
        component["spec"] = specs[first]
        component["providers"] = [specs[first].get("provider", first)] if kind in ("hooks", "plugins", "permissions") else providers
    if not component["overrides"]:
        component.pop("overrides")
    return component


def run_import(engine: Engine, dry_run=False, kinds=None) -> dict:
    registry = engine.registry
    found = []
    for provider in engine.providers.values():
        if not provider.detect()["installed"]:
            continue
        found.extend(f for f in provider.import_components() if not kinds or f["kind"] in kinds)
    groups = build(found)
    report = {"imported": [], "unchanged": [], "conflicts": [], "skipped_external": 0}
    report["skipped_external"] = sum(1 for f in found if f["native"].external)
    for (kind, cid), group in sorted(groups.items()):
        component = to_component(group)
        ref = f"{kind}/{cid}"
        files = component.pop("_files", None)
        if registry.exists(kind, cid):
            existing = registry.load(kind, cid)
            same = existing.get("spec") == component.get("spec") and existing.get("body") == component.get("body")
            (report["unchanged"] if same else report["conflicts"]).append(ref)
            if not same:
                continue
        elif dry_run:
            report["imported"].append(ref)
            continue
        else:
            registry.save(component, reason="import")
            if files:  # skill folders: copy the remaining (text) files, provider-specific ones as overrides
                directory = registry.component_dir("skills", cid)
                from .providers.base import write_bytes_tracked
                first = component["providers"][0]
                for rel, data in files[first].items():
                    if rel != "SKILL.md":
                        write_bytes_tracked(directory / rel, data, None)
                for provider, other in files.items():
                    if provider == first:
                        continue
                    for rel, data in other.items():
                        if rel != "SKILL.md" and files[first].get(rel) != data:
                            write_bytes_tracked(directory / "overrides" / provider / rel, data, None)
            report["imported"].append(ref)
        if dry_run:
            continue
        # Global scope mirrors what was on natively; adopt the native entries.
        def select(sel, group=group, ref=ref):
            states = {p: ("enabled" if n.enabled else "disabled") for p, n in group["native"].items()}
            values = set(states.values())
            if len(values) == 1:
                set_component_state(sel, ref, values.pop())
            else:
                set_component_state(sel, ref, "enabled")
                for p, st in states.items():
                    if st == "disabled":
                        set_component_state(sel, ref, "disabled", provider=p)
        registry.update_selection("global", None, select)
        for provider_id, native in group["native"].items():
            target = Target(provider_id, "user")
            extra = {}
            if kind == "permissions":
                extra = {"added": native.entry.get("rules")} if provider_id == "claude" else {"previous": None}
            engine.set_owned(target, kind, ref, {"name": native.name, "hash": native.hash, "written": True,
                                                 "adopted": True, **extra})
    return report
