#!/usr/bin/env python3
"""Stand-in for the `claude` CLI in tests: the subset Agent Manager calls
(--version, mcp add-json/remove/list), writing $CLAUDE_CONFIG_DIR/.claude.json
the way Claude Code does (user scope at the top, local scope per project)."""
import json
import os
import sys

state_path = os.path.join(os.environ["CLAUDE_CONFIG_DIR"], ".claude.json")


def load():
    try:
        return json.load(open(state_path))
    except FileNotFoundError:
        return {}


def save(data):
    json.dump(data, open(state_path, "w"), indent=2)


args = sys.argv[1:]
if args == ["--version"]:
    print("2.1.332 (Claude Code)")
    sys.exit(0)
if args[:2] == ["mcp", "add-json"]:
    scope, name, payload = args[3], args[4], args[5]
    entry = json.loads(sys.stdin.read() if payload == "-" else payload)
    data = load()
    node = data if scope == "user" else data.setdefault("projects", {}).setdefault(os.path.realpath(os.getcwd()), {})
    servers = node.setdefault("mcpServers", {})
    if name in servers:
        print(f"MCP server {name} already exists", file=sys.stderr)
        sys.exit(1)
    servers[name] = entry
    save(data)
    sys.exit(0)
if args[:2] == ["mcp", "remove"]:
    scope, name = args[3], args[4]
    data = load()
    node = data if scope == "user" else data.get("projects", {}).get(os.path.realpath(os.getcwd()), {})
    if name not in node.get("mcpServers", {}):
        print(f"No MCP server named {name}", file=sys.stderr)
        sys.exit(1)
    del node["mcpServers"][name]
    save(data)
    sys.exit(0)
if args[:2] == ["mcp", "list"]:
    for name in load().get("mcpServers", {}):
        print(f"{name}: x - ✔ Connected")
    sys.exit(0)
sys.exit(2)
