"""Voice adapters: drive each agent's own built-in voice input through its
own key bindings, in one specific terminal. No recorder or transcriber of ours.

Claude Code  voice:pushToTalk (default space, ~/.claude/keybindings.json).
             mode "tap":  a press starts recording, the next press stops it.
                          Push-to-talk = press on mouse down, press on mouse up.
             mode "hold": Claude detects a held key from keyboard auto-repeat.
                          Push-to-talk = we repeat the key while the button is held,
                          and stop on release; Claude ends the recording itself.
             Screen cues: "REC" (tap), "listening…" / "keep holding…" (hold),
             "Transcribing…".
Codex        tui.keymap.chat.toggle_voice (default f8) starts/stops a live voice
             session, toggle_voice_mute (default f9) mutes it. Push-to-talk =
             start or unmute while held, mute on release. Cues: the "voice …
             /voice stop" strip, "● " prefix on the title while listening.

Every press is checked against the screen first and confirmed after; when the
state can't be confirmed we stop and say so instead of guessing.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import time
from pathlib import Path

from .registry import am_home

HC = os.environ.get("AM_HC") or str(Path.home() / ".local/bin/hc")
TERMINAL = re.compile(r"^(?:[A-Za-z0-9_.-]+/)?t[0-9a-z]+$")


def hc(*args, timeout=2.0):
    run = subprocess.run([HC, *args, "--json"], capture_output=True, text=True, timeout=timeout)
    if run.returncode != 0:
        raise RuntimeError(run.stderr.strip() or "herdr-core didn't confirm the terminal action")
    return json.loads(run.stdout) if run.stdout.strip() else {}


def press(address, key):
    subprocess.run([HC, "keys", address, key], capture_output=True, timeout=2)


def terminal(address):
    info = hc("get", address)
    if info.get("state") != "live":
        raise RuntimeError("the terminal is gone")
    return info


def screen_rows(address, last=14):
    screen = hc("read", address)
    if not screen.get("complete") or screen.get("how") != "screen":
        return None
    return [line.rstrip() for line in screen.get("text", "").splitlines() if line.strip()][-last:]


def provider_of(info):
    app = ((info.get("status") or {}).get("app")) or ""
    fg = info.get("foreground") or {}
    argv0 = os.path.basename((fg.get("argv") or [""])[0])
    if app == "claude-code" or argv0 == "claude":
        return "claude"
    if app == "codex" or argv0 == "codex" or fg.get("name") == "codex":
        return "codex"
    return None


def _lock(address):
    directory = am_home() / "state" / "voice"
    directory.mkdir(parents=True, exist_ok=True)
    handle = open(directory / f"{address.replace('/', '_')}.lock", "a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    return handle


def stop_flag(address) -> Path:
    return am_home() / "state" / "voice" / f"{address.replace('/', '_')}.release"


# ---------------------------------------------------------------------------
# Claude Code

def claude_settings():
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    try:
        settings = json.loads((config / "settings.json").read_text())
    except (OSError, ValueError):
        settings = {}
    voice = settings.get("voice") or {}
    enabled = voice.get("enabled", settings.get("voiceEnabled", False))
    key = "space"
    try:
        bindings = json.loads((config / "keybindings.json").read_text())
        for block in bindings.get("bindings", []) if isinstance(bindings, dict) else []:
            if block.get("context") == "Chat":
                for combo, action in (block.get("bindings") or {}).items():
                    if action == "voice:pushToTalk":
                        key = combo
    except (OSError, ValueError):
        pass
    return {"enabled": bool(enabled), "mode": voice.get("mode", "hold"), "key": key}


def hc_key(combo: str) -> str:
    """Claude's key names -> hc keys names (ctrl+x stays ctrl+x)."""
    return combo.replace("meta+", "alt+").replace("option+", "alt+")


def claude_state(rows):
    if rows is None:
        return "unknown"
    text = "\n".join(rows)
    if "Transcribing…" in text:
        return "processing"
    if re.search(r"\bREC\b", text) or "listening…" in text or "keep holding…" in text:
        return "listening"
    composer = any(r.lstrip().startswith("❯") for r in rows[-8:])
    return "idle" if composer else "unknown"


def claude_hold(address, max_seconds=120):
    """Repeat the push-to-talk key until the release flag appears (mouse up)."""
    info = terminal(address)
    if provider_of(info) != "claude":
        return {"error": "not a Claude Code terminal"}
    settings = claude_settings()
    if not settings["enabled"]:
        return {"error": "Claude Code voice is off: run /voice in Claude Code once to enable it"}
    if (info.get("status") or {}).get("state") == "blocked":
        return {"error": "Claude Code is waiting for an answer; voice input is paused"}
    lock = _lock(address)
    if not lock:
        return {"error": "voice input is already active in this terminal"}
    flag = stop_flag(address)
    started_at = time.time()
    try:  # a release that already happened (very short click) counts; a stale one doesn't
        if flag.exists() and flag.stat().st_mtime < started_at - 5:
            flag.unlink()
    except OSError:
        pass
    try:
        if flag.exists():
            return {"state": "idle", "note": "released before voice started"}
        state = claude_state(screen_rows(address))
        if state != "idle":
            return {"error": "the Claude Code prompt isn't visible; voice not started", "state": state}
        key = hc_key(settings["key"])
        if settings["mode"] == "tap":
            press(address, key)
            confirmed = _wait(lambda: claude_state(screen_rows(address)) == "listening", 2.0)
            if not confirmed:
                return {"error": "Claude Code didn't start recording (the prompt must be empty)", "state": "unknown"}
            _wait(lambda: flag.exists(), max_seconds)
            press(address, key)  # tap again: stop
            return {"state": "processing", "mode": "tap"}
        # hold: emulate keyboard auto-repeat (~30 Hz) while held
        deadline = time.monotonic() + max_seconds
        started = False
        checked = time.monotonic()
        while not flag.exists() and time.monotonic() < deadline:
            press(address, key)
            time.sleep(0.033)
            if not started and time.monotonic() - checked > 1.2:
                started = claude_state(screen_rows(address)) == "listening"
                if not started:
                    return {"error": "Claude Code didn't start listening; check /voice and the prompt", "state": "unknown"}
        return {"state": "processing" if started else "idle", "mode": "hold"}
    finally:
        flag.unlink(missing_ok=True)
        lock.close()


# ---------------------------------------------------------------------------
# Codex

VOICE_ROW = re.compile(r"^voice(?:\s.*)?\s/voice stop$")


def codex_keys():
    from .providers.codex import CodexProvider
    try:
        return CodexProvider().keymap()
    except Exception:
        return {"toggle_voice": "f8", "toggle_voice_mute": "f9"}


def codex_state(title, rows):
    if rows is None:
        return "unknown"
    listening = (title or "").startswith("● ")
    controls = [r.strip() for r in rows[-12:] if VOICE_ROW.fullmatch(r.strip())]
    if len(controls) > 1:
        return "unknown"
    if controls:
        row = controls[0]
        if " connecting" in row:
            return "busy"
        if listening and re.search(r"\smute\s+/voice stop$", row, re.I) and "unmute" not in row.lower():
            return "live"
        if not listening and re.search(r"\sunmute\s+/voice stop$", row, re.I):
            return "muted"
        return "unknown"
    if listening or any(r.strip().startswith("voice ") for r in rows[-12:]):
        return "unknown"
    return "off" if any(r.strip() == "›" or r.strip().startswith("› ") for r in rows[-7:]) else "unknown"


def codex_observe(address):
    info = terminal(address)
    if provider_of(info) != "codex":
        return "unknown"
    return codex_state(info.get("title"), screen_rows(address))


def codex_set(address, want_live: bool):
    lock = _lock(address)
    if not lock:
        return {"error": "Codex is already switching voice in this terminal"}
    try:
        keys = codex_keys()
        state = codex_observe(address)
        if want_live:
            action = {"off": keys["toggle_voice"], "muted": keys["toggle_voice_mute"]}.get(state)
            if state == "live":
                return {"state": "live"}
        else:
            action = {"live": keys["toggle_voice_mute"]}.get(state)
            if state in ("muted", "off"):
                return {"state": state}
        if not action:
            return {"error": "Codex voice state isn't confirmed on screen; check its indicator", "state": state}
        press(address, action)
        wanted = "live" if want_live else "muted"
        if _wait(lambda: codex_observe(address) == wanted, 10.0 if state == "off" else 3.0):
            return {"state": wanted}
        return {"error": "Codex hasn't confirmed the switch yet; check its indicator", "state": codex_observe(address)}
    finally:
        lock.close()


def _wait(predicate, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if predicate():
                return True
        except (RuntimeError, subprocess.TimeoutExpired):
            return False
        time.sleep(0.12)
    return False


# ---------------------------------------------------------------------------
# entry points used by amctl

def state(address):
    info = terminal(address)
    provider = provider_of(info)
    if provider == "claude":
        settings = claude_settings()
        return {"provider": "claude", "mode": settings["mode"], "enabled": settings["enabled"],
                "key": settings["key"], "state": claude_state(screen_rows(address)), "ptt": True}
    if provider == "codex":
        return {"provider": "codex", "mode": "session", "enabled": True, "keys": codex_keys(),
                "state": codex_observe(address), "ptt": True,
                "note": "push-to-talk keeps Codex's voice session open and mutes it on release"}
    return {"provider": None, "state": "unsupported"}


def down(address):
    if not TERMINAL.match(address):
        raise ValueError("bad terminal address")
    info = terminal(address)
    provider = provider_of(info)
    if provider == "claude":
        return claude_hold(address)   # returns on release
    if provider == "codex":
        return codex_set(address, True)
    return {"error": "voice input needs Claude Code or Codex in this terminal"}


def up(address):
    if not TERMINAL.match(address):
        raise ValueError("bad terminal address")
    flag = stop_flag(address)
    flag.parent.mkdir(parents=True, exist_ok=True)
    flag.write_text(str(time.time()))
    try:
        info = terminal(address)
    except RuntimeError:
        return {"state": "gone"}
    if provider_of(info) == "codex":
        flag.unlink(missing_ok=True)
        return codex_set(address, False)
    return {"state": "released"}
