"""The AgentProvider contract and the native stores providers build on.

A provider answers, for each kind of component and each native scope
("user", "local", "project"):
  - entries(kind, target): what is there now   {name: NativeEntry}
  - render(kind, view, target, current): the native form of a registry
    component, or issues explaining why it can't be expressed
  - write(kind, target, name, entry|None, backup): put it there / remove it
  - set_enabled(kind, target, name, bool, backup): the native on/off switch,
    only where the agent has one (capability "<kind>.toggle")

Capabilities are explicit: anything a provider can't do is reported as
"no" with the reason, and the UI shows Unsupported rather than faking it.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from ..fsutil import Conflict, Refused, atomic_write, read_text, remove_file, sha, stable_hash

YES, PARTIAL, NO = "yes", "partial", "no"


@dataclass
class Target:
    provider: str
    scope: str            # user | local | project
    path: str | None = None  # project/worktree folder for local/project

    @property
    def key(self) -> str:
        return f"{self.provider}:{self.scope}:{self.path or '~'}"

    def to_json(self):
        return {"provider": self.provider, "scope": self.scope, "path": self.path}


@dataclass
class NativeEntry:
    name: str
    entry: dict
    enabled: bool = True
    location: str = ""
    secrets: list = field(default_factory=list)
    external: bool = False   # owned by something else (a plugin, claude.ai sync)
    note: str = ""

    @property
    def hash(self) -> str:
        return stable_hash({"entry": self.entry, "enabled": self.enabled})

    def to_json(self, redact=True):
        return {"name": self.name, "entry": redact_entry(self.entry) if redact else self.entry,
                "enabled": self.enabled, "location": self.location, "secrets": self.secrets,
                "external": self.external, "note": self.note, "hash": self.hash}


SECRET_KEYS = ("env", "headers", "http_headers")


def redact_entry(entry):
    """Values of env/header maps are never shown, logged or returned."""
    if not isinstance(entry, dict):
        return entry
    result = {}
    for key, value in entry.items():
        if key in SECRET_KEYS and isinstance(value, dict):
            result[key] = {name: "••••" for name in value}
        elif key in ("bearer_token",):
            result[key] = "••••"
        elif isinstance(value, dict):
            result[key] = redact_entry(value)
        else:
            result[key] = value
    return result


def issue(level, message, **extra):
    return {"level": level, "message": message, **extra}


class Backup:
    """Collects what an apply changed, so it can be undone change by change.

    Each change records an inverse ("restore file text", "put this entry
    back"). Files in backups/ are 0600 because a restored native entry may
    hold the user's own secret, exactly as the agent's config already does."""

    def __init__(self, root: Path, op_id: str, description: str):
        self.dir = root / op_id
        self.op_id = op_id
        self.description = description
        self.changes = []

    def snapshot_file(self, path, before: str | None, after: str | None, label=""):
        self.changes.append({"type": "file", "path": str(path), "label": label,
                             "before_sha": sha(before), "after_sha": sha(after),
                             "blob": self._blob(before)})

    def record_bytes(self, path, before: bytes | None, after: bytes | None, label=""):
        import base64
        self.changes.append({"type": "bytes", "path": str(path), "label": label,
                             "before_sha": None if before is None else sha(before),
                             "after_sha": None if after is None else sha(after),
                             "blob": self._blob(None if before is None else base64.b64encode(before).decode())})

    def record(self, change: dict):
        if "before" in change:
            change = {**change, "blob": self._blob(json.dumps(change.pop("before")))}
        self.changes.append(change)

    def _blob(self, text):
        if text is None:
            return None
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        name = f"{len(self.changes):04d}.blob"
        atomic_write(self.dir / name, text, mode=0o600)
        os.chmod(self.dir / name, 0o600)
        return name

    def save(self, meta: dict):
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        manifest = {"op": self.op_id, "description": self.description, "changes": self.changes, **meta}
        atomic_write(self.dir / "manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", mode=0o600)
        return manifest

    def blob(self, name):
        return None if name is None else read_text(self.dir / name)


def write_file_tracked(path, text, backup: Backup | None, label=""):
    before = read_text(path)
    if before == text:
        return
    atomic_write(path, text, expected_sha=sha(before))
    if backup:
        backup.snapshot_file(path, before, text, label)


def remove_file_tracked(path, backup: Backup | None, label=""):
    before = read_text(path)
    if before is None:
        return
    remove_file(path, expected_sha=sha(before))
    if backup:
        backup.snapshot_file(path, before, None, label)


def run_cli(argv, cwd=None, stdin=None, timeout=60, env=None):
    try:
        done = subprocess.run(argv, cwd=cwd, input=stdin, capture_output=True, text=True,
                              timeout=timeout, env={**os.environ, **(env or {})})
    except FileNotFoundError:
        return {"code": 127, "stdout": "", "stderr": f"{argv[0]} not found"}
    except subprocess.TimeoutExpired:
        return {"code": 124, "stdout": "", "stderr": f"{' '.join(argv[:3])} timed out"}
    return {"code": done.returncode, "stdout": done.stdout, "stderr": done.stderr}


# ---------------------------------------------------------------------------
# Markdown helpers shared by skills, agents and rules.

FRONTMATTER = re.compile(r"^---\n(.*?)\n---\n?", re.S)


def parse_frontmatter(text: str) -> tuple[dict, str]:
    match = FRONTMATTER.match(text or "")
    if not match:
        return {}, text or ""
    meta = {}
    for line in match.group(1).splitlines():
        if ":" in line and not line.startswith((" ", "\t", "-")):
            key, value = line.split(":", 1)
            meta[key.strip()] = value.strip().strip('"')
    return meta, text[match.end():]


def frontmatter(meta: dict, body: str) -> str:
    lines = ["---"]
    for key, value in meta.items():
        if value is None or value == "" or value == []:
            continue
        if isinstance(value, list):
            value = ", ".join(value)
        text = str(value)
        if re.search(r"[:#\n]|^\s|\s$", text):
            text = json.dumps(text, ensure_ascii=False)
        lines.append(f"{key}: {text}")
    lines.append("---")
    return "\n".join(lines) + "\n\n" + (body or "").lstrip("\n")


BEGIN = "<!-- herdr-agent-manager:begin {id} -->"
END = "<!-- herdr-agent-manager:end {id} -->"


def managed_blocks(text: str) -> dict:
    blocks = {}
    for match in re.finditer(r"<!-- herdr-agent-manager:begin (\S+) -->\n(.*?)<!-- herdr-agent-manager:end \1 -->",
                             text or "", re.S):
        blocks[match.group(1)] = match.group(2)
    return blocks


def set_managed_block(text: str, block_id: str, body: str | None) -> str:
    text = text or ""
    pattern = re.compile(rf"\n?<!-- herdr-agent-manager:begin {re.escape(block_id)} -->\n.*?"
                         rf"<!-- herdr-agent-manager:end {re.escape(block_id)} -->\n?", re.S)
    if body is None:
        return pattern.sub("\n", text).rstrip("\n") + ("\n" if text.strip() else "")
    block = BEGIN.format(id=block_id) + "\n" + body.rstrip("\n") + "\n" + END.format(id=block_id) + "\n"
    if pattern.search(text):
        return pattern.sub(lambda _m: "\n" + block, text, count=1)
    return (text.rstrip("\n") + "\n\n" if text.strip() else "") + block


# ---------------------------------------------------------------------------
# Folder-per-component store (skills).

def dir_files(path: Path) -> dict:
    files = {}
    if not path.is_dir():
        return files
    for item in sorted(path.rglob("*")):
        if item.is_file() and ".herdr-managed" not in item.name and not item.name.startswith(".DS_Store"):
            files[str(item.relative_to(path))] = sha(item.read_bytes())[:16]
    return files


def skill_entries(base: Path, location_label: str) -> dict:
    found = {}
    if not base.is_dir():
        return found
    for child in sorted(base.iterdir()):
        if child.name.startswith(".") or not child.is_dir():
            continue
        skill = child / "SKILL.md"
        if not skill.exists():
            found[child.name] = NativeEntry(child.name, {"files": dir_files(child)}, location=str(child),
                                            external=True, note="not a SKILL.md folder (synced or managed elsewhere)")
            continue
        meta, _body = parse_frontmatter(read_text(skill) or "")
        found[child.name] = NativeEntry(child.name, {"files": dir_files(child), "description": meta.get("description", "")},
                                        location=str(child), external=child.is_symlink(),
                                        note="symlink" if child.is_symlink() else "")
    return found


def materialize_skill(view: dict, source_dir: Path, provider: str) -> dict:
    """{relative path: bytes} for a skill: shared files, provider overrides on top.
    Binary assets (images) travel too: a skill folder is copied whole."""
    files = {}
    for root in (source_dir, source_dir / "overrides" / provider):
        if not root.is_dir():
            continue
        for item in sorted(root.rglob("*")):
            rel = item.relative_to(root)
            if not item.is_file() or item.name in ("manifest.json", ".DS_Store"):
                continue
            if root == source_dir and rel.parts[0] == "overrides":
                continue
            files[str(rel)] = item.read_bytes()
    if view.get("body") is not None:
        files["SKILL.md"] = view["body"].encode()
    return files


def write_bytes_tracked(path, data: bytes, backup: Backup | None, label=""):
    path = Path(path)
    before = path.read_bytes() if path.exists() else None
    if before == data:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.am-tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    if backup:
        backup.record_bytes(path, before, data, label)


def remove_bytes_tracked(path, backup: Backup | None, label=""):
    path = Path(path)
    if not path.exists():
        return
    before = path.read_bytes()
    path.unlink()
    if backup:
        backup.record_bytes(path, before, None, label)


def write_skill_dir(dest: Path, files: dict, backup: Backup | None):
    existing = set(dir_files(dest))
    for rel, data in files.items():
        write_bytes_tracked(dest / rel, data, backup, "skill")
    for rel in existing - set(files):
        remove_bytes_tracked(dest / rel, backup, "skill")


def remove_skill_dir(dest: Path, backup: Backup | None):
    for rel in list(dir_files(dest)):
        remove_bytes_tracked(dest / rel, backup, "skill")
    # Leave the folder only if something we don't know about is still in it.
    try:
        for leftover in sorted(dest.rglob("*"), reverse=True):
            if leftover.is_dir():
                leftover.rmdir()
        dest.rmdir()
    except OSError:
        pass


class AgentProvider:
    id = "base"
    name = "Base"
    binary = None

    def __init__(self, env=None):
        self.env = env or os.environ

    # -- discovery ---------------------------------------------------------
    def detect(self) -> dict:
        path = shutil.which(self.binary) if self.binary else None
        if not path:
            for candidate in (Path.home() / ".local/bin" / (self.binary or ""), Path("/opt/homebrew/bin") / (self.binary or "")):
                if candidate.exists():
                    path = str(candidate)
        if not path:
            return {"installed": False, "version": None, "path": None}
        out = run_cli([path, "--version"], timeout=15)
        version = re.search(r"\d+\.\d+\.\d+", out["stdout"] + out["stderr"])
        return {"installed": out["code"] == 0, "version": version.group(0) if version else None, "path": path}

    def capabilities(self) -> dict:
        return {}

    def supports(self, capability: str) -> bool:
        return self.capabilities().get(capability, {}).get("support") in (YES, PARTIAL)

    def scope_for(self, registry_scope: str, path: str | None, project_targets: dict | None = None) -> Target:
        raise NotImplementedError

    # -- per kind ----------------------------------------------------------
    def entries(self, kind: str, target: Target) -> dict:
        return {}

    def render(self, kind: str, view: dict, target: Target, current: NativeEntry | None):
        return None, [issue("error", f"{self.name} has no {kind}")]

    def match(self, kind, target, name, rendered, current):
        return current.get(name)

    def write(self, kind, target, name, entry, backup, prior=None):
        raise Refused(f"{self.name}: writing {kind} is not supported")

    def set_enabled(self, kind, target, name, enabled, backup):
        raise Refused(f"{self.name}: {kind} have no native on/off switch")

    def undo(self, change: dict, backup: Backup, force=False):
        if change["type"] == "file":
            current = read_text(change["path"])
            if sha(current) != change["after_sha"] and not force:
                raise Conflict(f"{change['path']} changed after the apply; rollback would overwrite it")
            before = backup.blob(change["blob"])
            if before is None:
                remove_file(change["path"])
            else:
                atomic_write(change["path"], before)
            return
        if change["type"] == "bytes":
            import base64
            path = Path(change["path"])
            current = path.read_bytes() if path.exists() else None
            if (None if current is None else sha(current)) != change["after_sha"] and not force:
                raise Conflict(f"{path} changed after the apply; rollback would overwrite it")
            blob = backup.blob(change["blob"])
            if blob is None:
                path.unlink(missing_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(base64.b64decode(blob))
            return
        raise Refused(f"cannot undo {change['type']}")

    def import_components(self) -> list:
        return []

    def mcp_runtime(self, target: Target) -> dict:
        return {}

    def mcp_login_argv(self, name: str, logout=False):
        return None

    def files_to_watch(self) -> list:
        return []

    def launch_argv(self, session_view: dict) -> dict:
        return {"argv": [self.binary], "notes": []}
