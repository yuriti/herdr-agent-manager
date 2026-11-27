#!/usr/bin/env python3
"""amctl: Herdr Agent Manager command line. Prints JSON; exit 1 with {"error"} on failure.

  amctl detect                         agents, versions, capabilities
  amctl list [--kind K]                registry components
  amctl get K ID | save (JSON on stdin) | delete K ID
  amctl select --scope S [--path P] --ref K/ID --state enabled|disabled|inherit [--provider p] [--overrides JSON]
  amctl profile --scope S [--path P] --attach ID | --detach ID
  amctl resolve [--cwd P] [--session T]
  amctl status --scope global|project|worktree [--path P]     desired / applied / runtime per agent
  amctl plan   --scope ... [--kind K] [--ref R]
  amctl apply  --scope ... [--kind K] [--ref R] [--allow-tracked] [--force] [--expect-revision N]
  amctl backups | rollback OP [--force] | history
  amctl import [--dry-run]
  amctl mcp-check --scope ... [--path P]                       agents' own health/auth checks
  amctl mcp-probe --ref mcp/ID --provider p --scope ... [--path P]   reachability + tools
  amctl login-argv --provider p --name N [--logout]
  amctl launch --provider p --cwd P [--session T]              argv with session-scope overrides
  amctl sessions [--hours H] [--limit N]              recent resumable sessions
  amctl usage --terminal T                                      footer statistics for one terminal (+ subscription limits)
  amctl limits                                                  Claude / Codex 5-hour and weekly limits
  amctl limits-setup                                            let Claude report limits (statusLine, only if unset)
  amctl voice state|down|up --terminal T
  amctl fingerprint                                             hashes of watched native files
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from am import COMPONENT_KINDS, KINDS  # noqa: E402
from am.fsutil import Conflict, Refused, read_text, sha  # noqa: E402
from am.providers.base import Target  # noqa: E402
from am.reconcile import Engine, public  # noqa: E402
from am.registry import Registry, set_component_state  # noqa: E402
from am.scopes import resolve, session_file  # noqa: E402


def out(value):
    print(json.dumps(value, ensure_ascii=False, default=str))


def engine():
    return Engine(Registry())


def runtime_path(eng):
    return eng.registry.home / "state" / "runtime.json"


def load_runtime(eng):
    try:
        return json.loads(runtime_path(eng).read_text())
    except (OSError, ValueError):
        return {}


def save_runtime(eng, data):
    path = runtime_path(eng)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    os.replace(tmp, path)


def running_agents():
    """Live agent terminals with their process start time (for Restart required)."""
    try:
        listing = json.loads(subprocess.run([os.path.expanduser("~/.local/bin/hc"), "ls", "--json"],
                                            capture_output=True, text=True, timeout=3).stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []
    agents = []
    for t in listing.get("terminals", []):
        provider = {"claude-code": "claude", "codex": "codex"}.get(t.get("agent"))
        if not provider:
            continue
        try:
            info = json.loads(subprocess.run([os.path.expanduser("~/.local/bin/hc"), "get", t["address"], "--json"],
                                             capture_output=True, text=True, timeout=3).stdout)
            pid = (info.get("foreground") or {}).get("pid")
            etime = subprocess.run(["ps", "-o", "etime=", "-p", str(pid)], capture_output=True, text=True, timeout=2).stdout.strip()
        except (OSError, ValueError, subprocess.TimeoutExpired):
            continue
        agents.append({"address": t["address"], "provider": provider, "cwd": t.get("cwd"),
                       "started": time.time() - parse_etime(etime) if etime else None})
    return agents


def parse_etime(text):
    days = 0
    if "-" in text:
        d, text = text.split("-", 1)
        days = int(d)
    parts = [int(p) for p in text.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0)
    h, m, s = parts
    return days * 86400 + h * 3600 + m * 60 + s


def iso_to_ts(value):
    import datetime
    try:
        return datetime.datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError):
        return None


def cmd_status(args):
    eng = engine()
    plan = eng.plan(args.scope, args.path)
    runtime = load_runtime(eng)
    owned = eng.owned_all().get("targets", {})
    agents = running_agents() if not args.no_agents else []
    registry_items = {f"{c['kind']}/{c['id']}": c for c in eng.registry.list() if "invalid" not in c}
    rows = {}
    for item in public(plan)["items"]:
        ref = item["ref"]
        row = rows.setdefault(ref, {"ref": ref, "kind": item["kind"], "id": item["id"],
                                    "name": registry_items.get(ref, {}).get("name") or item["id"],
                                    "description": registry_items.get(ref, {}).get("description", ""),
                                    "providers_declared": registry_items.get(ref, {}).get("providers", []),
                                    "source": registry_items.get(ref, {}).get("source"),
                                    "agents": {}})
        status = item["status"]
        record = owned.get(item["target_key"], {}).get(item["kind"], {}).get(ref)
        applied_at = iso_to_ts((record or {}).get("at"))
        rt = (runtime.get(item["target_key"]) or {}).get("servers", {}).get(item["name"]) if item["kind"] == "mcp" else None
        restart = False
        if status == "applied" and applied_at and not (record or {}).get("adopted"):
            for a in agents:
                if a["provider"] == item["provider"] and a["started"] and a["started"] < applied_at - 1 and \
                        (item["target"]["scope"] == "user" or (a["cwd"] or "").startswith(item["target"]["path"] or "\0")):
                    restart = True
        state = status
        if status == "applied":
            if restart:
                state = "restart_required"
            elif item["kind"] == "mcp":
                state = (rt or {}).get("state") or "unknown"
                if state == "disabled":
                    state = "unknown"
        row["agents"][item["provider"]] = {
            "state": state, "plan_status": status, "desired": item["desired"], "origin": item["origin"],
            "target": item["target"], "ops": [o["op"] for o in item["ops"]], "issues": item["issues"],
            "conflict": item["conflict"], "tracked": item["tracked"], "runtime": rt,
            "before": item["before"], "after": item["after"], "want": item.get("want"),
        }
    resolution = resolve(eng.registry, args.path, upto=args.scope)["components"] if args.scope != "global" \
        else resolve(eng.registry, None, upto="global")["components"]
    for ref, row in rows.items():
        eff = resolution.get(ref, {})
        row["effective"] = {"state": eff.get("state"), "origin": eff.get("origin"), "overridden": eff.get("overridden"),
                            "trail": eff.get("trail"), "by_provider": eff.get("by_provider")}
    detect = {p.id: {**p.detect(), "name": p.name, "capabilities": p.capabilities()} for p in eng.providers.values()}
    project = eng.registry.project_for(args.path) if args.path else None
    out({"scope": args.scope, "path": args.path, "project": project, "revision": plan["revision"],
         "summary": plan["summary"], "components": list(rows.values()), "agents": detect,
         "running": agents, "runtime_checked": {k: v.get("at") for k, v in runtime.items()},
         "profiles": [c for c in eng.registry.list("profiles")]})


def cmd_mcp_check(args):
    eng = engine()
    runtime = load_runtime(eng)
    result = {}
    for provider, target in eng.targets(args.scope, args.path):
        if args.provider and provider.id != args.provider:
            continue
        if not provider.detect()["installed"]:
            continue
        states = provider.mcp_runtime(target)
        runtime[target.key] = {"at": time.time(), "servers": {k: v for k, v in states.items() if not k.startswith("_")},
                               "error": states.get("_error")}
        result[target.key] = runtime[target.key]
    save_runtime(eng, runtime)
    out(result)


def cmd_mcp_probe(args):
    from am.mcp_probe import probe
    eng = engine()
    kind, cid = args.ref.split("/", 1)
    component = eng.registry.load(kind, cid)
    for provider, target in eng.targets(args.scope, args.path):
        if provider.id != args.provider:
            continue
        name = eng.native_name(component)
        native = provider.entries("mcp", target).get(name) or provider.entries("mcp", Target(provider.id, "user")).get(name)
        if native is None or native.external:
            out({"state": "unknown", "error": f"{name} isn't configured in {provider.name} here; apply first"})
            return
        result = probe(native.entry, cwd=target.path)
        runtime = load_runtime(eng)
        node = runtime.setdefault(target.key, {"at": time.time(), "servers": {}})
        previous = node["servers"].get(name, {})
        node["servers"][name] = {**previous, "probe": result, "probed_at": time.time(),
                                 "state": result["state"] if result["state"] != "connected" or previous.get("state") != "auth_required" else previous["state"],
                                 "source": "probe" if not previous else previous.get("source")}
        if result["state"] == "connected":
            node["servers"][name]["state"] = "connected"
        save_runtime(eng, runtime)
        out(result)
        return
    out({"error": "no such agent"})


def cmd_active(args):
    """What applies to a folder right now: components on for at least one agent,
    grouped by kind, with each agent's applied/runtime state. For sidebars."""
    from am.scopes import locate
    eng = engine()
    where = locate(args.cwd) if args.cwd else {"project": None, "worktree": None}
    scope, path = ("worktree", where["worktree"]) if where["worktree"] else \
        ("project", where["project"]) if where["project"] else ("global", None)
    plan = eng.plan(scope, path)
    runtime = load_runtime(eng)
    names = {f"{c['kind']}/{c['id']}": c for c in eng.registry.list() if "invalid" not in c}
    groups = {}
    for item in plan["items"]:
        if item["desired"] != "enabled" or item["status"] == "unsupported":
            continue
        state = item["status"]
        if state == "applied" and item["kind"] == "mcp":
            rt = (runtime.get(item["target_key"]) or {}).get("servers", {}).get(item["name"]) or {}
            state = rt.get("state") or "applied"
            if state == "disabled":
                state = "applied"
        row = groups.setdefault(item["kind"], {}).setdefault(item["ref"], {
            "ref": item["ref"], "id": item["id"], "name": names.get(item["ref"], {}).get("name") or item["id"],
            "origin": item["origin"], "agents": {}, "origins": {}})
        row["agents"][item["provider"]] = state
        row["origins"][item["provider"]] = item["origin"]
    project = eng.registry.project_for(where["project"]) if where["project"] else None
    out({"scope": scope, "path": path, "where": where, "known": bool(project),
         "profiles": (project or {}).get("profiles", []), "empty_registry": not names,
         "groups": {kind: list(rows.values()) for kind, rows in groups.items()}})


def cmd_select(args):
    reg = Registry().ensure()
    overrides = json.loads(args.overrides) if args.overrides else None
    if args.ref.split("/")[0] not in COMPONENT_KINDS or not reg.exists(*args.ref.split("/", 1)):
        raise Refused(f"{args.ref} is not in the registry")
    target = args.profile if args.scope == "profile" else args.path
    result = reg.update_selection(args.scope, target,
                                  lambda sel: set_component_state(sel, args.ref, args.state, overrides, args.provider),
                                  worktree=args.worktree)
    out({"ok": True, "revision": reg.revision(), "selection": result.get("components", {}).get(args.ref)})


def cmd_profile(args):
    reg = Registry().ensure()
    pid = args.attach or args.detach
    if not reg.exists("profiles", pid):
        raise Refused(f"no profile {pid}")

    def mutate(sel):
        profiles = sel.setdefault("profiles", [])
        if args.attach and pid not in profiles:
            profiles.append(pid)
        if args.detach and pid in profiles:
            profiles.remove(pid)
    sel = reg.update_selection(args.scope, args.path, mutate, worktree=args.worktree)
    out({"ok": True, "profiles": sel.get("profiles", [])})


def cmd_save(args):
    reg = Registry().ensure()
    if args.file:
        component = json.loads(Path(args.file).read_text())
        Path(args.file).unlink(missing_ok=True)
    else:
        component = json.loads(sys.stdin.read())
    from am.registry import ID
    if not ID.match(component.get("id", "")):
        raise Refused("id: letters, digits and - _ . @ : only")
    if component.get("kind") not in KINDS:
        raise Refused("unknown kind")
    if component.get("kind") == "mcp":
        spec = component.get("spec") or {}
        if spec.get("transport", "stdio") == "stdio" and not spec.get("command"):
            raise Refused("a stdio server needs a command")
        if spec.get("transport") in ("http", "sse") and not spec.get("url"):
            raise Refused("an http/sse server needs a url")
    component.setdefault("source", {"type": "manual"})
    saved = reg.save(component, reason="save")
    out({"ok": True, "component": saved, "revision": reg.revision()})


def cmd_launch(args):
    eng = engine()
    provider = eng.providers[args.provider]
    res = resolve(eng.registry, args.cwd, session=args.session)["components"]
    base = resolve(eng.registry, args.cwd, upto="worktree")["components"]
    session = {"mcp_add": {}, "mcp_off": []}
    for ref, eff in res.items():
        if not ref.startswith("mcp/") or eff["origin"] != "session":
            continue
        component = eng.registry.load("mcp", ref.split("/", 1)[1])
        name = eng.native_name(component)
        if eff["state"] == "disabled" and base.get(ref, {}).get("state") == "enabled":
            session["mcp_off"].append(name)
        elif eff["state"] == "enabled":
            view = eng.view_for(component, provider, eff["overrides"])
            rendered, issues = provider.render("mcp", view, provider.scope_for("global", None), None)
            if rendered and not any(i["level"] == "error" for i in issues):
                session["mcp_add"][name] = rendered
    out(provider.launch_argv(session))


def cmd_fingerprint(_args):
    eng = engine()
    files = {}
    for provider in eng.providers.values():
        for path in provider.files_to_watch():
            p = Path(path)
            if p.is_dir():
                files[path] = sha("".join(sorted(f"{x}:{x.stat().st_mtime_ns}" for x in p.rglob("*") if x.is_file())))
            else:
                text = read_text(p)
                files[path] = sha(text)[:16] if text is not None else None
    out({"files": files, "revision": eng.registry.revision()})


def main(argv=None):
    parser = argparse.ArgumentParser(prog="amctl")
    sub = parser.add_subparsers(dest="cmd", required=True)
    scoped = argparse.ArgumentParser(add_help=False)
    scoped.add_argument("--scope", default="global", choices=["global", "project", "worktree"])
    scoped.add_argument("--path")
    sub.add_parser("detect")
    p = sub.add_parser("list"); p.add_argument("--kind")
    p = sub.add_parser("get"); p.add_argument("kind"); p.add_argument("id")
    p = sub.add_parser("save"); p.add_argument("--file")
    p = sub.add_parser("delete"); p.add_argument("kind"); p.add_argument("id")
    p = sub.add_parser("select")
    p.add_argument("--scope", default="global", choices=["global", "project", "worktree", "profile"])
    p.add_argument("--path"); p.add_argument("--worktree"); p.add_argument("--profile")
    p.add_argument("--ref", required=True); p.add_argument("--state", required=True)
    p.add_argument("--provider"); p.add_argument("--overrides")
    p = sub.add_parser("profile"); p.add_argument("--scope", default="project"); p.add_argument("--path")
    p.add_argument("--worktree"); p.add_argument("--attach"); p.add_argument("--detach")
    p = sub.add_parser("resolve"); p.add_argument("--cwd"); p.add_argument("--session")
    p = sub.add_parser("where"); p.add_argument("--cwd", required=True)
    p = sub.add_parser("active"); p.add_argument("--cwd")
    sub.add_parser("projects")
    p = sub.add_parser("status", parents=[scoped]); p.add_argument("--no-agents", action="store_true")
    for name in ("plan", "apply"):
        p = sub.add_parser(name, parents=[scoped])
        p.add_argument("--kind", action="append"); p.add_argument("--ref", action="append")
        p.add_argument("--provider", action="append")
        if name == "apply":
            p.add_argument("--allow-tracked", action="store_true"); p.add_argument("--force", action="store_true")
            p.add_argument("--expect-revision", type=int)
    sub.add_parser("backups")
    p = sub.add_parser("rollback"); p.add_argument("op"); p.add_argument("--force", action="store_true")
    sub.add_parser("history")
    p = sub.add_parser("import"); p.add_argument("--dry-run", action="store_true"); p.add_argument("--kind", action="append")
    p = sub.add_parser("mcp-check", parents=[scoped]); p.add_argument("--provider")
    p = sub.add_parser("mcp-probe", parents=[scoped]); p.add_argument("--ref", required=True); p.add_argument("--provider", required=True)
    p = sub.add_parser("login-argv"); p.add_argument("--provider", required=True); p.add_argument("--name", required=True)
    p.add_argument("--logout", action="store_true")
    p = sub.add_parser("launch"); p.add_argument("--provider", required=True); p.add_argument("--cwd", required=True)
    p.add_argument("--session")
    p = sub.add_parser("session"); p.add_argument("--terminal", required=True); p.add_argument("--ref")
    p.add_argument("--state"); p.add_argument("--clear", action="store_true")
    p = sub.add_parser("sessions"); p.add_argument("--hours", type=float, default=72); p.add_argument("--limit", type=int, default=40)
    p = sub.add_parser("usage"); p.add_argument("--terminal", required=True)
    sub.add_parser("limits")
    sub.add_parser("limits-setup")
    p = sub.add_parser("voice"); p.add_argument("action", choices=["state", "down", "up"]); p.add_argument("--terminal", required=True)
    sub.add_parser("fingerprint")
    args = parser.parse_args(argv)

    if args.cmd == "detect":
        eng = engine()
        out({p.id: {**p.detect(), "name": p.name, "capabilities": p.capabilities()} for p in eng.providers.values()})
    elif args.cmd == "list":
        out(Registry().ensure().list(args.kind))
    elif args.cmd == "get":
        out(Registry().ensure().load(args.kind, args.id))
    elif args.cmd == "save":
        cmd_save(args)
    elif args.cmd == "delete":
        Registry().ensure().delete(args.kind, args.id)
        out({"ok": True})
    elif args.cmd == "select":
        cmd_select(args)
    elif args.cmd == "profile":
        cmd_profile(args)
    elif args.cmd == "resolve":
        out(resolve(Registry().ensure(), args.cwd, args.session))
    elif args.cmd == "where":
        from am.scopes import locate
        reg = Registry().ensure()
        where = locate(args.cwd)
        out({**where, "known": bool(where["project"] and reg.project_for(where["project"]))})
    elif args.cmd == "projects":
        out([{"id": p["id"], "path": p["path"], "name": p.get("name"), "profiles": p.get("profiles", []),
              "components": len(p.get("components", {})), "worktrees": list((p.get("worktrees") or {}).keys())}
             for p in Registry().ensure().projects()])
    elif args.cmd == "active":
        cmd_active(args)
    elif args.cmd == "status":
        cmd_status(args)
    elif args.cmd == "plan":
        out(public(engine().plan(args.scope, args.path, args.kind, args.provider, args.ref)))
    elif args.cmd == "apply":
        out(engine().apply(args.scope, args.path, args.kind, args.ref, args.provider,
                           allow_tracked=args.allow_tracked, force=args.force, expect_revision=args.expect_revision))
    elif args.cmd == "backups":
        out(engine().backups_list())
    elif args.cmd == "rollback":
        out(engine().rollback(args.op, force=args.force))
    elif args.cmd == "history":
        out(Registry().ensure().history())
    elif args.cmd == "import":
        from am.importer import run_import
        out(run_import(engine(), dry_run=args.dry_run, kinds=args.kind))
    elif args.cmd == "mcp-check":
        cmd_mcp_check(args)
    elif args.cmd == "mcp-probe":
        cmd_mcp_probe(args)
    elif args.cmd == "login-argv":
        out({"argv": engine().providers[args.provider].mcp_login_argv(args.name, args.logout)})
    elif args.cmd == "launch":
        cmd_launch(args)
    elif args.cmd == "session":
        path = session_file(args.terminal)
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {} if args.clear else (json.loads(read_text(path) or "{}"))
        if args.ref and args.state:
            set_component_state(data, args.ref, args.state)
        path.write_text(json.dumps(data))
        out({"ok": True, "session": data})
    elif args.cmd == "sessions":
        from am.sessions import list_sessions
        out(list_sessions(args.hours, args.limit))
    elif args.cmd == "usage":
        from am.usage import for_terminal
        info = json.loads(subprocess.run([os.path.expanduser("~/.local/bin/hc"), "get", args.terminal, "--json"],
                                         capture_output=True, text=True, timeout=3).stdout or "{}")
        stats = for_terminal(info)
        try:
            from am.limits import for_provider
            stats["limits"] = for_provider(stats.get("provider"))
        except Exception as e:  # limits never break token stats
            stats["limits"] = {"error": str(e)}
        out({**stats, "terminal": args.terminal})
    elif args.cmd == "limits":
        from am.limits import claude_limits, codex_limits
        out({"claude": claude_limits(), "codex": codex_limits()})
    elif args.cmd == "limits-setup":
        from am.limits import setup_claude
        out(setup_claude(sys.executable))
    elif args.cmd == "voice":
        from am import voice
        out(getattr(voice, args.action)(args.terminal))
    elif args.cmd == "fingerprint":
        cmd_fingerprint(args)


if __name__ == "__main__":
    try:
        main()
    except (Refused, Conflict, ValueError, KeyError, OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        out({"error": str(error) or type(error).__name__})
        sys.exit(1)
