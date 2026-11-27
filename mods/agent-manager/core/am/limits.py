"""Subscription limits (5-hour and weekly windows) for Claude Code and Codex.

Both come from what the agent itself already reports locally; no OAuth token
is read and no usage API is called.

Codex       every token_count event in a rollout carries `rate_limits`
            (primary/secondary: used_percent, window_minutes, resets_at) plus
            credits. Limits are per account, so the newest event across recent
            rollouts wins.
Claude Code the status line command receives `rate_limits.five_hour` and
            `.seven_day` (used_percentage, resets_at) for subscribers.
            core/claude_statusline.py records just that block into
            state/limits/claude.json and prints nothing. It is installed as
            `statusLine` in ~/.claude/settings.json only if none is set.
            Until a Claude session has made a request, there is nothing to show.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

from .registry import am_home

SCRIPT = Path(__file__).resolve().parent.parent / "claude_statusline.py"


def state_file() -> Path:
    return am_home() / "state" / "limits" / "claude.json"


def label(minutes) -> str:
    if not minutes:
        return "?"
    if minutes == 300:
        return "5h"
    if minutes == 10080:
        return "week"
    if minutes % 1440 == 0:
        return f"{minutes // 1440}d"
    return f"{round(minutes / 60)}h"


def _window(key, pct, resets_at, now):
    if pct is None:
        return None
    expired = bool(resets_at) and resets_at <= now
    return {"key": key, "used": 0.0 if expired else round(float(pct), 1), "resets_at": resets_at, "expired": expired}


# ---------------------------------------------------------------------------
# Claude Code

def record_claude(payload: dict) -> None:
    """Called by the status line command. Keeps only the limit numbers."""
    limits = payload.get("rate_limits")
    if not isinstance(limits, dict):
        return
    keep = {}
    for key in ("five_hour", "seven_day", "spend_limit"):
        entry = limits.get(key)
        if isinstance(entry, dict) and isinstance(entry.get("used_percentage"), (int, float)):
            keep[key] = {k: entry[k] for k in ("used_percentage", "resets_at", "period") if k in entry}
    if not keep:
        return
    path = state_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"updated_at": time.time(), "rate_limits": keep}))
    os.replace(tmp, path)


def claude_limits(now=None) -> dict:
    now = now or time.time()
    try:
        data = json.loads(state_file().read_text())
    except (OSError, ValueError):
        return {"provider": "claude", "windows": [], "note": claude_setup_note()}
    limits = data.get("rate_limits") or {}
    windows = []
    for key, name in (("five_hour", "5h"), ("seven_day", "week"), ("spend_limit", "spend")):
        entry = limits.get(key) or {}
        w = _window(name, entry.get("used_percentage"), entry.get("resets_at"), now)
        if w:
            windows.append(w)
    return {"provider": "claude", "windows": windows, "updated_at": data.get("updated_at")}


def claude_settings_path() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "settings.json"


def claude_setup_note():
    try:
        current = (json.loads(claude_settings_path().read_text()) or {}).get("statusLine")
    except (OSError, ValueError):
        current = None
    if current and str(SCRIPT) not in json.dumps(current):
        return "Claude reports limits only to its status line, and another statusLine command is set"
    if not current:
        return "run `amctl limits-setup` to let Claude report limits"
    return "Claude hasn't reported limits yet (after the next reply)"


def setup_claude(python: str) -> dict:
    """Add our statusLine to Claude's user settings if none is set. Backed up first."""
    from .fsutil import json_update, read_text
    path = claude_settings_path()
    command = f"{python} -I {SCRIPT}"
    backup = am_home() / "backups" / f"claude-settings-{time.strftime('%Y%m%d-%H%M%S')}.json"
    before = read_text(path)
    if before is not None:
        backup.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        backup.write_text(before)
        os.chmod(backup, 0o600)

    def mutate(data):
        current = data.get("statusLine")
        if current:
            return "ours" if str(SCRIPT) in json.dumps(current) else "taken"
        data["statusLine"] = {"type": "command", "command": command}
        return "added"

    result = json_update(path, mutate)
    if result != "added" and before is not None:
        backup.unlink(missing_ok=True)
    return {"result": result, "command": command, "backup": str(backup) if result == "added" else None}


# ---------------------------------------------------------------------------
# Codex

def _codex_rollouts(limit=6):
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
    days = sorted(home.glob("*/*/*"), reverse=True)[:3]
    files = [f for d in days for f in d.glob("rollout-*.jsonl")]
    files.sort(key=lambda f: f.stat().st_mtime, reverse=True)
    return files[:limit]


def _last_rate_limits(path: Path, tail=512 * 1024):
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - tail))
            chunk = handle.read()
    except OSError:
        return None
    for raw in reversed(chunk.splitlines()):
        if b'"rate_limits"' not in raw or b'"token_count"' not in raw:
            continue
        try:
            record = json.loads(raw)
        except ValueError:
            continue
        limits = (record.get("payload") or {}).get("rate_limits")
        if isinstance(limits, dict):
            return record.get("timestamp") or "", limits
    return None


def codex_limits(now=None) -> dict:
    now = now or time.time()
    best = None
    for path in _codex_rollouts():
        found = _last_rate_limits(path)
        if found and (best is None or found[0] > best[0]):
            best = found
    if not best:
        return {"provider": "codex", "windows": [], "note": "Codex hasn't reported limits yet"}
    stamp, limits = best
    windows = []
    for slot in ("primary", "secondary"):
        entry = limits.get(slot) or {}
        w = _window(label(entry.get("window_minutes")), entry.get("used_percent"), entry.get("resets_at"), now)
        if w:
            windows.append(w)
    windows.sort(key=lambda w: {"5h": 0, "week": 2}.get(w["key"], 1))
    credits = limits.get("credits") or {}
    out = {"provider": "codex", "windows": windows, "updated_at": stamp, "plan": limits.get("plan_type"),
           "reached": limits.get("rate_limit_reached_type")}
    if credits.get("has_credits") and not credits.get("unlimited") and credits.get("balance") is not None:
        try:
            out["credits"] = round(float(credits["balance"]), 2)
        except ValueError:
            pass
    return out


def for_provider(provider):
    if provider == "claude":
        return claude_limits()
    if provider == "codex":
        return codex_limits()
    return None
