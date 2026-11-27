"""Scope resolution: Global -> Profiles -> Project -> Worktree -> Session.

Each layer may say `enabled`, `disabled` or nothing (inherit) for a component
and may add overrides. The last layer that speaks decides the state; overrides
deep-merge in layer order. Nothing is on unless some layer turns it on: being
in the registry is not the same as being connected.
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path

from .fsutil import git_main_root, git_root
from .registry import Registry, am_home


def deep_merge(base, extra):
    if not isinstance(base, dict) or not isinstance(extra, dict):
        return copy.deepcopy(extra)
    result = copy.deepcopy(base)
    for key, value in extra.items():
        if value is None:
            result.pop(key, None)
        elif isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def locate(cwd: str | None) -> dict:
    """Which project / worktree a folder belongs to (git-aware)."""
    if not cwd:
        return {"project": None, "worktree": None}
    top = git_root(cwd)
    main = git_main_root(cwd)
    if top and main and os.path.realpath(top) != os.path.realpath(main):
        return {"project": os.path.realpath(main), "worktree": os.path.realpath(top)}
    return {"project": os.path.realpath(top or cwd), "worktree": None}


def session_file(session: str) -> Path:
    return am_home() / "state" / "sessions" / f"{session}.json"


def load_session(session: str | None) -> dict:
    if not session:
        return {}
    try:
        return json.loads(session_file(session).read_text())
    except (FileNotFoundError, ValueError):
        return {}


def layers(registry: Registry, cwd: str | None = None, session: str | None = None, upto: str = "session"):
    """Ordered (scope_name, selection) pairs that apply to `cwd`."""
    where = locate(cwd) if upto != "global" else {"project": None, "worktree": None}
    order = []
    glob = registry.global_selection()
    order.append(("global", glob))
    project = registry.project_for(where["project"]) if where["project"] else None
    worktree = (project or {}).get("worktrees", {}).get(where["worktree"] or "", None)
    sess = load_session(session) if upto == "session" else {}
    profile_ids = list(glob.get("profiles", []))
    profile_ids += list((project or {}).get("profiles", []))
    if upto in ("worktree", "session"):
        profile_ids += list((worktree or {}).get("profiles", []))
    profile_ids += list(sess.get("profiles", []))
    seen = set()
    for pid in profile_ids:
        if pid in seen:
            continue
        seen.add(pid)
        try:
            order.append((f"profile:{pid}", registry.load("profiles", pid)))
        except Exception:
            order.append((f"profile:{pid}", {"components": {}, "missing": True}))
    if project:
        order.append(("project", project))
    if upto in ("worktree", "session") and worktree:
        order.append(("worktree", worktree))
    if upto == "session" and sess:
        order.append(("session", sess))
    return order, where


def resolve(registry: Registry, cwd: str | None = None, session: str | None = None, upto: str = "session") -> dict:
    """{ref: {state, origin, overridden, overrides, trail}} for every registry component."""
    order, where = layers(registry, cwd, session, upto)
    result = {}
    refs = {f"{c['kind']}/{c['id']}" for c in registry.list() if c.get("kind") != "profiles" and "invalid" not in c}
    for _name, selection in order:
        refs.update(selection.get("components", {}).keys())
    for ref in sorted(refs):
        state, origin, overrides, trail = "disabled", "default", {}, []
        by_provider = {}
        for name, selection in order:
            entry = selection.get("components", {}).get(ref)
            if not entry:
                continue
            say = entry.get("state", "inherit")
            per = entry.get("providers") or {}
            trail.append({"scope": name, "state": say, "providers": per, "overrides": bool(entry.get("overrides"))})
            if say in ("enabled", "disabled"):
                state, origin = say, name
                by_provider = {}  # a plain decision at a later scope resets per-agent choices
            for provider, pstate in per.items():
                if pstate in ("enabled", "disabled"):
                    by_provider[provider] = {"state": pstate, "origin": name}
            if entry.get("overrides"):
                overrides = deep_merge(overrides, entry["overrides"])
        result[ref] = {"state": state, "origin": origin, "overridden": bool(overrides),
                       "overrides": overrides, "trail": trail, "by_provider": by_provider}
    return {"where": where, "layers": [name for name, _ in order], "components": result}


def component_for(component: dict, provider: str, overrides: dict | None = None) -> dict:
    """The component as one provider sees it: shared spec + provider overrides
    from the manifest + scope overrides (shared, then provider-specific)."""
    spec = copy.deepcopy(component.get("spec") or {})
    spec = deep_merge(spec, (component.get("overrides") or {}).get(provider) or {})
    overrides = overrides or {}
    shared = {k: v for k, v in overrides.items() if k not in ("claude", "codex", "providers")}
    spec = deep_merge(spec, shared)
    spec = deep_merge(spec, overrides.get(provider) or {})
    body = component.get("body")
    body = (component.get("body_overrides") or {}).get(provider, body)
    providers = overrides.get("providers") or component.get("providers") or []
    return {**component, "spec": spec, "body": body, "providers": providers}


def state_for(effective: dict | None, provider: str) -> tuple[str, str]:
    """(state, origin) of one resolved component for one agent."""
    if not effective:
        return "disabled", "default"
    per = (effective.get("by_provider") or {}).get(provider)
    if per:
        return per["state"], per["origin"]
    return effective["state"], effective["origin"]
