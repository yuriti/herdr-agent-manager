"""A minimal MCP client for "is it reachable, and what tools does it offer".

Used only on an explicit check. It speaks JSON-RPC initialize + tools/list
over stdio or streamable HTTP. It never reads OAuth tokens: an HTTP server
that answers 401 is reported as auth_required, and the agent's own
`mcp login` is the way to authenticate. Env/header values come from the
agent's native entry (already on disk there) straight into the child process
or request; they're never printed.
"""

from __future__ import annotations

import json
import os
import select
import subprocess
import time
import urllib.error
import urllib.request

PROTOCOL = "2025-06-18"
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": PROTOCOL, "capabilities": {},
                   "clientInfo": {"name": "herdr-agent-manager", "version": "1.0"}}}
INITIALIZED = {"jsonrpc": "2.0", "method": "notifications/initialized"}
TOOLS = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}


def _expand(value: str) -> str:
    return os.path.expandvars(value) if isinstance(value, str) else value


def probe_stdio(entry: dict, cwd: str | None, timeout=12.0) -> dict:
    env = dict(os.environ)
    for name, value in (entry.get("env") or {}).items():
        env[name] = _expand(value)
    argv = [entry["command"], *[_expand(a) for a in entry.get("args") or []]]
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                cwd=entry.get("cwd") or cwd, env=env)
    except OSError as error:
        return {"state": "error", "error": f"can't start {entry['command']}: {error.strerror}"}
    deadline = time.monotonic() + timeout
    buffer = b""

    def send(message):
        proc.stdin.write((json.dumps(message) + "\n").encode())
        proc.stdin.flush()

    def receive(wanted_id):
        nonlocal buffer
        while time.monotonic() < deadline:
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if message.get("id") == wanted_id:
                    return message
            ready, _, _ = select.select([proc.stdout], [], [], max(0.0, deadline - time.monotonic()))
            if not ready:
                break
            chunk = os.read(proc.stdout.fileno(), 65536)
            if not chunk:
                break
            buffer += chunk
        return None

    try:
        send(INIT)
        init = receive(1)
        if not init:
            stderr = b""
            if proc.poll() is not None:
                stderr = proc.stderr.read()[-400:]
            return {"state": "error", "error": "no initialize response" + (f": {stderr.decode(errors='ignore').strip()}" if stderr else "")}
        if "error" in init:
            return {"state": "error", "error": init["error"].get("message", "initialize failed")}
        send(INITIALIZED)
        send(TOOLS)
        tools = receive(2)
        return {"state": "connected", "server": (init.get("result") or {}).get("serverInfo"),
                "tools": [t.get("name") for t in ((tools or {}).get("result") or {}).get("tools", [])],
                "tools_known": bool(tools and "result" in tools)}
    except (BrokenPipeError, OSError) as error:
        return {"state": "error", "error": str(error)}
    finally:
        proc.kill()
        proc.wait(timeout=2)


def _post(url, payload, headers, session=None, timeout=10.0):
    data = json.dumps(payload).encode()
    request = urllib.request.Request(url, data=data, method="POST", headers={
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": PROTOCOL, **headers, **({"Mcp-Session-Id": session} if session else {})})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read().decode(errors="ignore")
        kind = response.headers.get("Content-Type", "")
        session = response.headers.get("Mcp-Session-Id") or session
    if "event-stream" in kind:
        for line in body.splitlines():
            if line.startswith("data:"):
                try:
                    message = json.loads(line[5:].strip())
                except ValueError:
                    continue
                if message.get("id") == payload.get("id"):
                    return message, session
        return None, session
    return (json.loads(body) if body.strip() else None), session


def probe_http(entry: dict, timeout=10.0) -> dict:
    headers = {}
    for name, value in (entry.get("headers") or entry.get("http_headers") or {}).items():
        headers[name] = _expand(value)
    for name, var in (entry.get("env_http_headers") or {}).items():
        if os.environ.get(var):
            headers[name] = os.environ[var]
    if entry.get("bearer_token_env_var") and os.environ.get(entry["bearer_token_env_var"]):
        headers["Authorization"] = "Bearer " + os.environ[entry["bearer_token_env_var"]]
    url = entry["url"]
    try:
        init, session = _post(url, INIT, headers, timeout=timeout)
        if not init or "error" in init:
            return {"state": "error", "error": (init or {}).get("error", {}).get("message", "no initialize response")}
        try:
            _post(url, INITIALIZED, headers, session, timeout=timeout)
        except urllib.error.HTTPError:
            pass
        tools, _ = _post(url, TOOLS, headers, session, timeout=timeout)
        return {"state": "connected", "server": (init.get("result") or {}).get("serverInfo"),
                "tools": [t.get("name") for t in ((tools or {}).get("result") or {}).get("tools", [])],
                "tools_known": bool(tools and "result" in tools)}
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            return {"state": "auth_required", "error": f"HTTP {error.code}: sign in with the agent's mcp login",
                    "note": "Agent Manager doesn't use the agent's OAuth tokens"}
        return {"state": "error", "error": f"HTTP {error.code}"}
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        return {"state": "disconnected", "error": str(getattr(error, "reason", error))}


def probe(entry: dict, cwd: str | None = None) -> dict:
    started = time.monotonic()
    if entry.get("command"):
        result = probe_stdio(entry, cwd)
    elif entry.get("url"):
        if entry.get("type") == "sse":
            return {"state": "unknown", "error": "SSE servers are checked by Claude Code's own health check"}
        result = probe_http(entry)
    else:
        result = {"state": "error", "error": "no command or url"}
    result["ms"] = int((time.monotonic() - started) * 1000)
    return result
