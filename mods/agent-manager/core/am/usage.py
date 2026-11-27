"""Per-session token statistics from the agents' own local logs.

Claude Code
  terminal foreground pid -> ~/.claude/sessions/<pid>.json (sessionId) ->
  ~/.claude/projects/*/<sessionId>.jsonl. One API response is written as
  several lines sharing message.id with the same usage: counted once.
  Context = the last main-thread response's input + cache tokens (a compaction
  shows up as a smaller next request). Sub-agents live in
  <sessionId>/subagents/*.jsonl and are counted separately, never mixed into
  the main context.
Codex
  the thread id must be visible in the terminal title (tui.terminal_title
  with "session-id"); the TUI talks to a shared daemon, so the process id
  can't be mapped to a thread. token_count events carry cumulative totals;
  a counter that goes backwards (resumed in a new process) starts a new
  segment that is added, not double counted.

Totals follow one convention for both agents: every request's input
(including cached reads) plus its output, as Codex's total_tokens does.
"""

from __future__ import annotations

import datetime
import glob
import json
import os
import re
import sqlite3
from pathlib import Path

from .registry import am_home

CODEX_PREFIX = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{5}"
CODEX_TITLE = re.compile(r"(?:^| )(" + CODEX_PREFIX + r")(?:[0-9a-f]{7}|\.\.\.)$")
CODEX_SESSION = re.compile(CODEX_PREFIX + r"[0-9a-f]{7}")


def _cache_path(key):
    return am_home() / "state" / "usage" / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', key)}.json"


def _load_cache(key):
    try:
        return json.loads(_cache_path(key).read_text())
    except (OSError, ValueError):
        return None


def _save_cache(key, data):
    path = _cache_path(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


def _read_new_lines(path: Path, state: dict):
    """Complete lines appended since state['offset'] (restarts if the file was replaced)."""
    stat = path.stat()
    if state.get("inode") != stat.st_ino or stat.st_size < state.get("offset", 0):
        state.clear()
        state.update(inode=stat.st_ino, offset=0)
    with path.open("rb") as handle:
        handle.seek(state["offset"])
        data = handle.read()
    end = data.rfind(b"\n")
    if end < 0:
        return []
    state["offset"] += end + 1
    return data[: end + 1].splitlines()


# ---------------------------------------------------------------------------
# Claude Code

def claude_session_for_pid(pid: int, config_dir: Path | None = None) -> dict | None:
    config_dir = config_dir or Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    try:
        data = json.loads((config_dir / "sessions" / f"{int(pid)}.json").read_text())
    except (OSError, ValueError):
        return None
    return data if data.get("pid") == int(pid) and data.get("sessionId") else None


def claude_transcript(session_id: str, config_dir: Path | None = None) -> Path | None:
    config_dir = config_dir or Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    if not re.fullmatch(r"[0-9a-f-]{36}", session_id):
        return None
    matches = glob.glob(str(config_dir / "projects" / "*" / f"{session_id}.jsonl"))
    return Path(max(matches, key=os.path.getmtime)) if matches else None


def _claude_accumulate(lines, acc: dict, main: bool):
    for raw in lines:
        if b'"usage"' not in raw and b'compact_boundary' not in raw:
            continue
        try:
            record = json.loads(raw)
        except ValueError:
            continue
        if record.get("type") == "system" and record.get("subtype") == "compact_boundary":
            acc["compactions"] = acc.get("compactions", 0) + 1
            meta = record.get("compactMetadata") or {}
            acc["peak_context"] = max(acc.get("peak_context", 0), int(meta.get("preTokens") or 0))
            continue
        if record.get("type") != "assistant":
            continue
        message = record.get("message") or {}
        usage = message.get("usage") or {}
        if not usage or message.get("model") == "<synthetic>":
            continue
        mid = message.get("id") or record.get("requestId")
        if mid and mid == acc.get("last_id"):
            continue  # same response, another content block
        acc["last_id"] = mid
        inp = int(usage.get("input_tokens") or 0)
        cc = int(usage.get("cache_creation_input_tokens") or 0)
        cr = int(usage.get("cache_read_input_tokens") or 0)
        out = int(usage.get("output_tokens") or 0)
        think = int((usage.get("output_tokens_details") or {}).get("thinking_tokens") or 0)
        acc["input"] = acc.get("input", 0) + inp + cc
        acc["cached"] = acc.get("cached", 0) + cr
        acc["output"] = acc.get("output", 0) + out
        acc["reasoning"] = acc.get("reasoning", 0) + think
        acc["requests"] = acc.get("requests", 0) + 1
        if main and not record.get("isSidechain"):
            acc["context"] = inp + cc + cr
            acc["peak_context"] = max(acc.get("peak_context", 0), inp + cc + cr)
            acc["model"] = message.get("model")
            if record.get("effort"):
                acc["effort"] = record.get("effort")


def claude_window(model: str | None, peak: int, settings_model: str | None) -> tuple[int, bool]:
    """Context window size and whether it is inferred. Claude's logs don't record it."""
    configured = (settings_model or "") + " " + (model or "")
    if "[1m]" in configured or "1m" in configured.lower().split("-"):
        return 1_000_000, False
    if peak > 200_000:
        return 1_000_000, True
    return 200_000, True


def claude_usage(pid: int) -> dict:
    session = claude_session_for_pid(pid)
    if not session:
        return {"error": "Claude Code hasn't registered this process yet (~/.claude/sessions)"}
    sid = session["sessionId"]
    path = claude_transcript(sid)
    if not path:
        return {"provider": "claude", "session": sid, "tokens": None, "note": "no transcript yet"}
    cache = _load_cache(f"claude-{sid}") or {}
    main = cache.get("main", {})
    if cache.get("path") != str(path):
        main = {}
    _claude_accumulate(_read_new_lines(path, main.setdefault("_file", {})), main, True)
    subs = cache.get("subs", {})
    for sub in sorted(glob.glob(str(path.with_suffix("") / "subagents" / "*.jsonl"))):
        acc = subs.setdefault(sub, {})
        _claude_accumulate(_read_new_lines(Path(sub), acc.setdefault("_file", {})), acc, False)
    _save_cache(f"claude-{sid}", {"path": str(path), "main": main, "subs": subs})
    settings_model = None
    try:
        settings_model = json.loads((Path.home() / ".claude" / "settings.json").read_text()).get("model")
    except (OSError, ValueError):
        pass
    window, inferred = claude_window(main.get("model"), main.get("peak_context", 0), settings_model)
    total = main.get("input", 0) + main.get("cached", 0) + main.get("output", 0)
    sub_total = sum(a.get("input", 0) + a.get("cached", 0) + a.get("output", 0) for a in subs.values())
    context = main.get("context")
    return {
        "provider": "claude", "session": sid, "model": main.get("model"), "effort": main.get("effort"),
        "tokens": total if main.get("requests") else None,
        "input": main.get("input", 0), "output": main.get("output", 0), "cached": main.get("cached", 0),
        "reasoning": main.get("reasoning") or None, "requests": main.get("requests", 0),
        "context_tokens": context, "window": window, "window_inferred": inferred,
        "context": None if context is None else min(100, round(100 * context / window)),
        "compactions": main.get("compactions", 0),
        "subagents": {"count": len(subs), "tokens": sub_total},
    }


# ---------------------------------------------------------------------------
# Codex

def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def codex_rollout(prefix: str):
    home = codex_home()
    candidates = set()
    try:
        with sqlite3.connect((home / "state_5.sqlite").resolve().as_uri() + "?mode=ro", uri=True, timeout=0.3) as db:
            rows = db.execute("SELECT id, rollout_path FROM threads WHERE id >= ? AND id < ? LIMIT 3",
                              (prefix, prefix + "g")).fetchall()
        if len(rows) > 1:
            raise ValueError("several Codex threads match the id in the title")
        candidates.update(Path(p) for _, p in rows if p)
    except sqlite3.Error:
        pass
    ms = int(prefix.replace("-", "")[:12], 16)  # UUIDv7 creation time
    day = datetime.datetime.fromtimestamp(ms / 1000).date()
    for offset in (-1, 0, 1):
        folder = (day + datetime.timedelta(days=offset)).strftime("%Y/%m/%d")
        candidates.update((home / "sessions" / folder).glob(f"rollout-*-{prefix}*.jsonl"))
    valid = {}
    for candidate in candidates:
        try:
            path = candidate.resolve()
            with path.open("rb") as handle:
                meta = json.loads(handle.readline(1 << 20))
        except (OSError, ValueError):
            continue
        sid = ((meta or {}).get("payload") or {}).get("id", "")
        if meta.get("type") == "session_meta" and CODEX_SESSION.fullmatch(sid or "") and sid.startswith(prefix):
            valid[path] = sid
    if len(valid) > 1:
        raise ValueError("several rollouts match the id in the title")
    return valid.popitem() if valid else None


def _codex_accumulate(lines, acc):
    for raw in lines:
        if b'"token_count"' not in raw and b'"turn_context"' not in raw:
            continue
        try:
            record = json.loads(raw)
        except ValueError:
            continue
        payload = record.get("payload") or {}
        if record.get("type") == "turn_context":
            acc["model"] = payload.get("model") or acc.get("model")
            acc["effort"] = payload.get("effort") or ((payload.get("collaboration_mode") or {}).get("settings") or {}).get("reasoning_effort") or acc.get("effort")
            continue
        if record.get("type") != "event_msg" or payload.get("type") != "token_count":
            continue
        info = payload.get("info") or {}
        total = info.get("total_token_usage") or {}
        if not total:
            continue
        current = int(total.get("total_tokens") or 0)
        if current < acc.get("seg_total", 0):  # counter restarted: keep the finished segment
            for key in ("input", "cached", "output", "reasoning", "total"):
                acc[f"base_{key}"] = acc.get(f"base_{key}", 0) + acc.get(f"seg_{key}", 0)
        acc["seg_total"] = current
        acc["seg_input"] = int(total.get("input_tokens") or 0)
        acc["seg_cached"] = int(total.get("cached_input_tokens") or 0)
        acc["seg_output"] = int(total.get("output_tokens") or 0)
        acc["seg_reasoning"] = int(total.get("reasoning_output_tokens") or 0)
        last = info.get("last_token_usage") or {}
        acc["context"] = int(last.get("total_tokens") or 0) if last else acc.get("context")
        acc["window"] = info.get("model_context_window") or acc.get("window")


def codex_thread_by_name(title: str, cwd: str | None):
    """A named thread shows its name in the title instead of the id: "<name> | <project>".
    Accept only one unarchived thread with that name (and that working folder)."""
    name = re.sub(r"^[^\w\s]+\s+", "", (title or "").strip()).split(" | ")[0].strip()
    if not name:
        return None
    try:
        with sqlite3.connect((codex_home() / "state_5.sqlite").resolve().as_uri() + "?mode=ro", uri=True, timeout=0.3) as db:
            rows = db.execute("SELECT id, rollout_path, cwd FROM threads WHERE archived = 0 AND name = ? "
                              "ORDER BY updated_at DESC LIMIT 5", (name,)).fetchall()
    except sqlite3.Error:
        return None
    if cwd:
        exact = [r for r in rows if os.path.realpath(r[2] or "") == os.path.realpath(cwd)]
        rows = exact or rows
    if len(rows) != 1 or not rows[0][1]:
        return None
    path = Path(rows[0][1])
    return (path, rows[0][0]) if path.exists() else None


def codex_usage(title: str, cwd: str | None = None) -> dict:
    match = CODEX_TITLE.search(title or "")
    found, matched_by = None, "session-id"
    if match:
        found = codex_rollout(match.group(1).lower())
    else:
        found, matched_by = codex_thread_by_name(title, cwd), "thread name"
        if not found:
            return {"provider": "codex", "error": "can't tell which Codex session this is: add \"session-id\" to "
                                                  "tui.terminal_title in ~/.codex/config.toml (or name the thread uniquely)"}
    prefix = match.group(1).lower() if match else None
    if not found:
        return {"provider": "codex", "tokens": None, "note": "no rollout yet", "session": prefix}
    path, sid = found
    cache = _load_cache(f"codex-{sid}") or {}
    if cache.get("path") != str(path):
        cache = {"path": str(path), "acc": {}}
    acc = cache["acc"]
    _codex_accumulate(_read_new_lines(path, acc.setdefault("_file", {})), acc)
    _save_cache(f"codex-{sid}", cache)
    if "seg_total" not in acc:
        return {"provider": "codex", "session": sid, "tokens": None, "model": acc.get("model"), "effort": acc.get("effort"), "note": "no token usage yet"}
    get = lambda k: acc.get(f"base_{k}", 0) + acc.get(f"seg_{k}", 0)
    window, context = acc.get("window"), acc.get("context")
    return {"provider": "codex", "session": sid, "matched_by": matched_by, "model": acc.get("model"), "effort": acc.get("effort"), "tokens": get("total"),
            "input": get("input") - get("cached"), "cached": get("cached"), "output": get("output"),
            "reasoning": get("reasoning"), "context_tokens": context, "window": window, "window_inferred": False,
            "context": min(100, round(100 * context / window)) if window and context is not None else None,
            "subagents": {"note": "Codex sub-agents are separate threads"}}


def for_terminal(info: dict) -> dict:
    """info = `hc get <t> --json` output."""
    foreground = info.get("foreground") or {}
    app = ((info.get("status") or {}).get("app")) or ""
    argv0 = os.path.basename((foreground.get("argv") or [""])[0])
    if app == "claude-code" or argv0 == "claude":
        if not foreground.get("pid"):
            return {"provider": "claude", "error": "no foreground process"}
        return claude_usage(int(foreground["pid"]))
    if app == "codex" or argv0 == "codex" or foreground.get("name") == "codex":
        return codex_usage(info.get("title") or "", foreground.get("cwd") or info.get("cwd"))
    return {"provider": None, "error": "not a Claude Code or Codex terminal"}
