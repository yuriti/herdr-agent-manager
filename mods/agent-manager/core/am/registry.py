"""The local, versioned component registry.

registry/
  registry.json              schema + revision counter
  global.json                what the Global scope turns on/off
  mcp|skills|agents|hooks|rules|plugins|permissions/<id>/manifest.json
      (+ SKILL.md / AGENT.md / RULES.md and overrides/<provider>/ files)
  profiles/<id>/manifest.json
  projects/<id>/manifest.json   per-project selection, profiles, worktrees
  .history/<revision>.json      one entry per change: what changed, before/after

Secrets never land here: env/header values are stored as references
({"env": "NAME"}) or as {"native": true} = "the value stays in the agent's own
config". `validate_no_secrets` enforces it on every write.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import shutil
from pathlib import Path

from . import COMPONENT_KINDS, KINDS, SCHEMA
from .fsutil import Refused, atomic_write, locked, read_text, stable_hash

ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.@:-]{0,127}$")
BODY_FILES = {"skills": "SKILL.md", "agents": "AGENT.md", "rules": "RULES.md"}
STATES = ("inherit", "enabled", "disabled")
SECRET_HINT = re.compile(r"(token|secret|password|passwd|api[_-]?key|authorization|bearer|cookie|credential|private)", re.I)


def now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def am_home() -> Path:
    return Path(os.environ.get("AM_HOME") or Path.home() / ".config" / "herdr-agent-manager")


def safe_id(value: str) -> str:
    value = re.sub(r"[^A-Za-z0-9_.@:-]+", "-", value.strip()).strip("-.")
    return value[:120] or "item"


def project_id(path: str) -> str:
    return safe_id(Path(path).name) + "-" + stable_hash(os.path.realpath(path))[:8]


def validate_no_secrets(value, where="") -> list[str]:
    """Find literal values that look like secrets inside env/header maps."""
    found = []
    if isinstance(value, dict):
        for key, item in value.items():
            here = f"{where}.{key}" if where else key
            if key in ("env", "headers", "http_headers") and isinstance(item, dict):
                for name, ref in item.items():
                    if isinstance(ref, str) or (isinstance(ref, dict) and "value" in ref and SECRET_HINT.search(name)):
                        found.append(f"{here}.{name}")
            else:
                found.extend(validate_no_secrets(item, here))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found.extend(validate_no_secrets(item, f"{where}[{index}]"))
    return found


class Registry:
    def __init__(self, root: Path | None = None):
        self.home = Path(root) if root else am_home()
        self.root = self.home / "registry"
        self.lock = self.home / "state" / "registry.lock"

    # ---- bootstrap -------------------------------------------------------
    def ensure(self):
        self.root.mkdir(parents=True, exist_ok=True)
        for kind in KINDS + ("projects",):
            (self.root / kind).mkdir(exist_ok=True)
        (self.root / ".history").mkdir(exist_ok=True)
        if not (self.root / "registry.json").exists():
            atomic_write(self.root / "registry.json", json.dumps({"schema": SCHEMA, "revision": 0}, indent=2) + "\n")
        if not (self.root / "global.json").exists():
            atomic_write(self.root / "global.json", json.dumps({"components": {}, "profiles": []}, indent=2) + "\n")
        readme = self.root / "README.md"
        if not readme.exists():
            atomic_write(readme, "Herdr Agent Manager registry. Managed by `amctl`; secrets are never stored here.\n")
        return self

    def _read_json(self, path: Path, default=None):
        raw = read_text(path)
        if raw is None:
            return default
        return json.loads(raw)

    def revision(self) -> int:
        return int((self._read_json(self.root / "registry.json", {}) or {}).get("revision", 0))

    def _bump(self, change: dict) -> int:
        meta = self._read_json(self.root / "registry.json", {"schema": SCHEMA, "revision": 0})
        meta["revision"] = int(meta.get("revision", 0)) + 1
        atomic_write(self.root / "registry.json", json.dumps(meta, indent=2) + "\n")
        change = {"revision": meta["revision"], "at": now(), **change}
        atomic_write(self.root / ".history" / f"{meta['revision']:06d}.json",
                     json.dumps(change, indent=2, ensure_ascii=False) + "\n")
        return meta["revision"]

    def history(self, limit=50):
        files = sorted((self.root / ".history").glob("*.json"))[-limit:]
        return [json.loads(p.read_text()) for p in reversed(files)]

    # ---- components ------------------------------------------------------
    def component_dir(self, kind: str, cid: str) -> Path:
        if kind not in KINDS:
            raise Refused(f"unknown kind {kind}")
        if not ID.match(cid):
            raise Refused(f"invalid id {cid!r}")
        return self.root / kind / cid

    def list(self, kind: str | None = None) -> list[dict]:
        kinds = [kind] if kind else list(KINDS)
        items = []
        for k in kinds:
            base = self.root / k
            if not base.exists():
                continue
            for manifest in sorted(base.glob("*/manifest.json")):
                try:
                    items.append(self.load(k, manifest.parent.name))
                except (ValueError, OSError) as error:
                    items.append({"kind": k, "id": manifest.parent.name, "invalid": str(error)})
        return items

    def load(self, kind: str, cid: str) -> dict:
        directory = self.component_dir(kind, cid)
        data = self._read_json(directory / "manifest.json")
        if data is None:
            raise Refused(f"{kind}/{cid} is not in the registry")
        data.setdefault("kind", kind)
        data.setdefault("id", cid)
        body_name = BODY_FILES.get(kind)
        if body_name:
            data["body"] = read_text(directory / body_name)
            data["body_overrides"] = {}
            overrides = directory / "overrides"
            if overrides.exists():
                for provider_dir in overrides.iterdir():
                    text = read_text(provider_dir / body_name)
                    if text is not None:
                        data["body_overrides"][provider_dir.name] = text
        return data

    def exists(self, kind, cid) -> bool:
        return (self.component_dir(kind, cid) / "manifest.json").exists()

    def save(self, component: dict, reason: str = "edit") -> dict:
        kind, cid = component["kind"], component["id"]
        if kind not in KINDS:
            raise Refused(f"unknown kind {kind}")
        leaks = validate_no_secrets({k: v for k, v in component.items() if k not in ("body", "body_overrides")})
        if leaks:
            raise Refused("literal secret values are not allowed in the registry: " + ", ".join(leaks)
                          + ". Use {\"env\": \"NAME\"} or keep the value in the agent's config ({\"native\": true}).")
        directory = self.component_dir(kind, cid)
        with locked(self.lock):
            before = self._read_json(directory / "manifest.json")
            manifest = {k: v for k, v in component.items() if k not in ("body", "body_overrides")}
            manifest["schema"] = SCHEMA
            manifest["revision"] = int((before or {}).get("revision", 0)) + 1
            manifest["updated"] = now()
            manifest.setdefault("created", (before or {}).get("created", manifest["updated"]))
            directory.mkdir(parents=True, exist_ok=True)
            body_name = BODY_FILES.get(kind)
            if body_name and component.get("body") is not None:
                atomic_write(directory / body_name, component["body"])
            for provider, text in (component.get("body_overrides") or {}).items():
                if body_name and text is not None:
                    atomic_write(directory / "overrides" / provider / body_name, text)
            atomic_write(directory / "manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
            self._bump({"op": reason, "ref": f"{kind}/{cid}", "before": before, "after": manifest})
        return self.load(kind, cid)

    def delete(self, kind, cid):
        directory = self.component_dir(kind, cid)
        with locked(self.lock):
            before = self._read_json(directory / "manifest.json")
            if before is None:
                raise Refused(f"{kind}/{cid} is not in the registry")
            trash = self.home / "trash" / f"{kind}-{cid}-{int(datetime.datetime.now().timestamp())}"
            trash.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(directory), trash)
            self._bump({"op": "delete", "ref": f"{kind}/{cid}", "before": before, "after": None, "trash": str(trash)})
        # Forget selections that pointed at it.
        ref = f"{kind}/{cid}"
        self.update_selection("global", None, lambda sel: sel["components"].pop(ref, None))
        for project in self.projects():
            self.update_selection("project", project["path"], lambda sel: sel["components"].pop(ref, None))

    # ---- scopes ----------------------------------------------------------
    def global_selection(self) -> dict:
        data = self._read_json(self.root / "global.json", {"components": {}, "profiles": []})
        data.setdefault("components", {})
        data.setdefault("profiles", [])
        return data

    def projects(self) -> list[dict]:
        items = []
        for manifest in sorted((self.root / "projects").glob("*/manifest.json")):
            items.append(json.loads(manifest.read_text()))
        return items

    def project_for(self, path: str) -> dict | None:
        real = os.path.realpath(path)
        for project in self.projects():
            if os.path.realpath(project["path"]) == real:
                return project
        return None

    def ensure_project(self, path: str) -> dict:
        found = self.project_for(path)
        if found:
            return found
        real = os.path.realpath(path)
        project = {"id": project_id(real), "path": real, "name": Path(real).name,
                   "profiles": [], "components": {}, "worktrees": {},
                   "targets": {"claude": "local", "codex": "project"}, "created": now()}
        directory = self.root / "projects" / project["id"]
        directory.mkdir(parents=True, exist_ok=True)
        atomic_write(directory / "manifest.json", json.dumps(project, indent=2, ensure_ascii=False) + "\n")
        self._bump({"op": "project.add", "ref": f"projects/{project['id']}", "before": None, "after": project})
        return project

    def save_project(self, project: dict, reason="project.edit"):
        directory = self.root / "projects" / project["id"]
        before = self._read_json(directory / "manifest.json")
        atomic_write(directory / "manifest.json", json.dumps(project, indent=2, ensure_ascii=False) + "\n")
        self._bump({"op": reason, "ref": f"projects/{project['id']}", "before": before, "after": project})

    def selection(self, scope: str, path: str | None = None, worktree: str | None = None) -> dict:
        if scope == "global":
            return self.global_selection()
        if scope == "profile":
            return self.load("profiles", path)
        project = self.project_for(path) if path else None
        if not project:
            return {"components": {}, "profiles": []}
        if scope == "worktree":
            return project.get("worktrees", {}).get(os.path.realpath(worktree), {"components": {}, "profiles": []})
        return project

    def update_selection(self, scope: str, path: str | None, mutate, worktree: str | None = None):
        with locked(self.lock):
            if scope == "global":
                data = self.global_selection()
                before = json.loads(json.dumps(data))
                mutate(data)
                atomic_write(self.root / "global.json", json.dumps(data, indent=2, ensure_ascii=False) + "\n")
                self._bump({"op": "select", "ref": "global", "before": before, "after": data})
                return data
            if scope == "profile":
                profile = self.load("profiles", path)
                profile.setdefault("components", {})
                mutate(profile)
                directory = self.component_dir("profiles", path)
                atomic_write(directory / "manifest.json", json.dumps(profile, indent=2, ensure_ascii=False) + "\n")
                self._bump({"op": "select", "ref": f"profiles/{path}", "after": profile})
                return profile
        project = self.ensure_project(path)
        with locked(self.lock):
            project = self.project_for(path)
            if scope == "worktree":
                key = os.path.realpath(worktree)
                node = project.setdefault("worktrees", {}).setdefault(key, {"components": {}, "profiles": []})
                mutate(node)
            else:
                project.setdefault("components", {})
                project.setdefault("profiles", [])
                mutate(project)
            self.save_project(project, "select")
        return project


def set_component_state(selection: dict, ref: str, state: str, overrides: dict | None = None,
                        provider: str | None = None):
    """state for the whole component, or (with provider) for one agent only."""
    if state not in STATES:
        raise Refused(f"state must be one of {STATES}")
    components = selection.setdefault("components", {})
    entry = components.setdefault(ref, {"state": "inherit"})
    if provider:
        per = entry.setdefault("providers", {})
        if state == "inherit":
            per.pop(provider, None)
        else:
            per[provider] = state
        if not per:
            entry.pop("providers", None)
    else:
        entry["state"] = state
        if state != "inherit":
            entry.pop("providers", None)
    if entry.get("state", "inherit") == "inherit" and not entry.get("providers") and not entry.get("overrides") and not overrides:
        components.pop(ref, None)
        return
    if overrides is not None:
        if overrides:
            entry["overrides"] = overrides
        else:
            entry.pop("overrides", None)
