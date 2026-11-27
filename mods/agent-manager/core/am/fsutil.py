"""Safe file primitives: atomic compare-and-swap writes, locks, git checks."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path


class Conflict(Exception):
    """The file changed between our read and our write."""


class Refused(Exception):
    """A safety rule blocked the operation (git-tracked file, secret loss, ...)."""


def sha(data) -> str | None:
    if data is None:
        return None
    if isinstance(data, str):
        data = data.encode()
    return hashlib.sha256(data).hexdigest()


def stable_hash(value) -> str:
    return sha(json.dumps(value, sort_keys=True, ensure_ascii=False))[:16]


def read_text(path) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def atomic_write(path, text: str, expected_sha: str | None | type(...) = ..., mode: int | None = None) -> None:
    """Replace `path` atomically. With `expected_sha`, refuse if the file moved on
    (None means "must not exist"). Existing permissions are kept."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if expected_sha is not ...:
        current = read_text(path)
        if sha(current) != expected_sha:
            raise Conflict(f"{path} changed while it was being edited")
    try:
        keep = path.stat().st_mode & 0o777
    except FileNotFoundError:
        keep = mode if mode is not None else 0o644
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.am-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, keep)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise
    with contextlib.suppress(OSError):
        dfd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)


def remove_file(path, expected_sha: str | None = None) -> None:
    path = Path(path)
    if expected_sha is not None and sha(read_text(path)) != expected_sha:
        raise Conflict(f"{path} changed while it was being edited")
    with contextlib.suppress(FileNotFoundError):
        path.unlink()


def detect_indent(text: str | None) -> int:
    for line in (text or "").splitlines()[1:6]:
        match = re.match(r"^( +)\S", line)
        if match:
            return len(match.group(1))
    return 2


def json_update(path, mutate, retries: int = 6, create: bool = True):
    """Read-modify-write a JSON file with optimistic concurrency.

    Running agents rewrite their own JSON files (~/.claude.json) constantly, so
    we re-read and retry when the file moves under us instead of clobbering it.
    `mutate(data)` changes the dict in place and returns any value."""
    path = Path(path)
    for attempt in range(retries):
        raw = read_text(path)
        if raw is None and not create:
            raise FileNotFoundError(path)
        data = json.loads(raw) if raw and raw.strip() else {}
        if not isinstance(data, dict):
            raise Refused(f"{path} is not a JSON object")
        result = mutate(data)
        text = json.dumps(data, indent=detect_indent(raw), ensure_ascii=False) + "\n"
        if raw == text:
            return result
        try:
            atomic_write(path, text, expected_sha=sha(raw), mode=0o600 if path.name.startswith(".") else None)
            return result
        except Conflict:
            time.sleep(0.04 * (attempt + 1))
    raise Conflict(f"{path} kept changing; try again")


@contextlib.contextmanager
def locked(lock_path, timeout: float = 15.0):
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a") as handle:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise Refused("another Agent Manager operation is still running")
                time.sleep(0.1)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def git_tracked(path) -> bool:
    """True when `path` (or anything under it, for folders) is tracked by git."""
    path = Path(path)
    parent = path if path.is_dir() else path.parent
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    try:
        run = subprocess.run(
            ["git", "-C", str(parent), "ls-files", "--", str(path)],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return run.returncode == 0 and bool(run.stdout.strip())


def git_root(path) -> str | None:
    try:
        run = subprocess.run(["git", "-C", str(path), "rev-parse", "--show-toplevel", "--git-common-dir"],
                             capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if run.returncode != 0:
        return None
    return run.stdout.splitlines()[0].strip() or None


def git_main_root(path) -> str | None:
    """The main checkout of a repository (a worktree's parent repo), or None."""
    try:
        run = subprocess.run(["git", "-C", str(path), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                             capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if run.returncode != 0:
        return None
    common = Path(run.stdout.strip())
    return str(common.parent) if common.name == ".git" else None
