"""Codex CLI adapter.

Native layout (codex-cli 0.17x):
  $CODEX_HOME/config.toml        [mcp_servers.<name>] (enabled = false is the native switch),
                                 [plugins."<id>"] enabled, [[skills.config]] path/enabled,
                                 [hooks.state."<key>"] enabled/trusted_hash, approval_policy,
                                 sandbox_mode, [tui.keymap.chat] toggle_voice/_mute, [profiles.*]
  <project>/.codex/config.toml   same keys, loaded only for trusted projects
  $CODEX_HOME/skills/<name>/, <project>/.agents/skills/<name>/
  $CODEX_HOME/agents/<name>.toml (name, description, developer_instructions, model...)
  $CODEX_HOME/hooks.json, <project>/.codex/hooks.json  ({"hooks": {Event: [...]}}; Codex asks
                                 the user to trust new hooks itself)
  $CODEX_HOME/AGENTS.md, <project>/AGENTS.md
  $CODEX_HOME/sessions/YYYY/MM/DD/rollout-*-<thread>.jsonl  token_count events

config.toml is edited one table at a time (tomledit) with compare-and-swap,
so Codex's own writes and the user's comments survive.
"""

from __future__ import annotations

import json
import os
import tomllib
from pathlib import Path

from .. import tomledit
from ..fsutil import Conflict, Refused, atomic_write, json_update, read_text, sha
from .base import (NO, PARTIAL, YES, AgentProvider, Backup, NativeEntry, Target, issue, managed_blocks,
                   remove_file_tracked, remove_skill_dir, run_cli, set_managed_block, skill_entries,
                   write_file_tracked, write_skill_dir)

MCP_KNOWN = {"command", "args", "env", "env_vars", "cwd", "url", "http_headers", "env_http_headers",
             "bearer_token_env_var", "enabled"}


class CodexProvider(AgentProvider):
    id = "codex"
    name = "Codex"
    binary = "codex"

    @property
    def home(self) -> Path:
        return Path(self.env.get("CODEX_HOME") or Path.home() / ".codex")

    def config_file(self, target: Target) -> Path:
        return self.home / "config.toml" if target.scope == "user" else Path(target.path) / ".codex" / "config.toml"

    def capabilities(self):
        return {
            "mcp": {"support": YES},
            "mcp.stdio": {"support": YES},
            "mcp.http": {"support": YES, "note": "streamable HTTP"},
            "mcp.sse": {"support": NO, "note": "Codex speaks stdio and streamable HTTP only"},
            "mcp.toggle": {"support": YES, "note": "enabled = false"},
            "mcp.oauth": {"support": YES, "note": "codex mcp login/logout"},
            "mcp.health": {"support": PARTIAL, "note": "codex mcp list reports auth state, not a live connection; Agent Manager probes"},
            "mcp.tools": {"support": PARTIAL, "note": "enabled_tools/disabled_tools filters; listing via probe"},
            "mcp.env_refs": {"support": PARTIAL, "note": "env_vars passes same-named variables; env_http_headers for headers"},
            "skills": {"support": YES},
            "skills.toggle": {"support": YES, "note": "[[skills.config]] enabled (user scope)"},
            "agents": {"support": YES, "note": "agents/<name>.toml"},
            "hooks": {"support": PARTIAL, "note": "hooks.json; Codex asks to trust new hooks"},
            "hooks.toggle": {"support": YES, "note": "[hooks.state] enabled for trusted hooks"},
            "rules": {"support": YES, "note": "managed block in AGENTS.md"},
            "plugins": {"support": PARTIAL, "note": "enable/disable installed plugins; install from Codex"},
            "plugins.toggle": {"support": YES},
            "permissions": {"support": YES, "note": "approval_policy, sandbox_mode"},
            "profiles.native": {"support": PARTIAL, "note": "[profiles.<name>] are listed, not edited"},
            "session.launch": {"support": YES, "note": "-c overrides at launch (codex --no-daemon)"},
            "usage": {"support": PARTIAL, "note": "needs the session id in the terminal title (tui.terminal_title: session-id)"},
            "voice": {"support": PARTIAL, "note": "toggle_voice + toggle_voice_mute; push-to-talk = unmute while held"},
        }

    def scope_for(self, registry_scope, path, project_targets=None):
        if registry_scope == "global":
            return Target("codex", "user")
        return Target("codex", "project", path)

    # -- reading ---------------------------------------------------------------
    def config(self, target) -> dict:
        raw = read_text(self.config_file(target))
        try:
            return tomllib.loads(raw or "")
        except tomllib.TOMLDecodeError as error:
            raise Refused(f"{self.config_file(target)} is not valid TOML: {error}")

    def trusted(self, path) -> bool | None:
        projects = self.config(Target("codex", "user")).get("projects", {})
        real = os.path.realpath(path)
        for candidate, info in projects.items():
            if os.path.realpath(candidate) == real or real.startswith(os.path.realpath(candidate) + os.sep):
                return info.get("trust_level") == "trusted"
        return False

    def entries(self, kind, target):
        if kind == "mcp":
            servers = self.config(target).get("mcp_servers", {}) or {}
            return {name: NativeEntry(name, entry, enabled=entry.get("enabled", True) is not False,
                                      location=str(self.config_file(target)), secrets=secret_keys(entry))
                    for name, entry in servers.items()}
        if kind == "skills":
            base = self.home / "skills" if target.scope == "user" else Path(target.path) / ".agents" / "skills"
            found = skill_entries(base, target.scope)
            switches = {os.path.realpath(item.get("path", "")): item.get("enabled", True)
                        for item in (self.config(target).get("skills", {}) or {}).get("config", []) or []}
            for name, native in found.items():
                native.enabled = switches.get(os.path.realpath(str(Path(native.location) / "SKILL.md")), True) is not False
            return found
        if kind == "agents":
            base = self.home / "agents" if target.scope == "user" else Path(target.path) / ".codex" / "agents"
            found = {}
            if base.is_dir():
                for file in sorted(base.glob("*.toml")):
                    try:
                        found[file.stem] = NativeEntry(file.stem, tomllib.loads(read_text(file) or ""), location=str(file))
                    except tomllib.TOMLDecodeError as error:
                        found[file.stem] = NativeEntry(file.stem, {}, location=str(file), external=True, note=str(error))
            return found
        if kind == "rules":
            file = self.rules_file(target)
            return {bid: NativeEntry(bid, {"body": body}, location=str(file))
                    for bid, body in managed_blocks(read_text(file) or "").items()}
        if kind == "hooks":
            file = self.hooks_file(target)
            data = json.loads(read_text(file) or "{}") or {}
            state = (self.config(Target("codex", "user")).get("hooks", {}) or {}).get("state", {}) or {}
            found = {}
            for event, groups in (data.get("hooks") or {}).items():
                for gi, group in enumerate(groups or []):
                    for hi, hook in enumerate(group.get("hooks") or []):
                        entry = {"event": event, "matcher": group.get("matcher"), "handler": hook}
                        from .claude import hook_name
                        name = hook_name(entry)
                        key = f"{file}:{event.lower()}:{gi}:{hi}"
                        st = state.get(key, {})
                        found[name] = NativeEntry(name, entry, enabled=st.get("enabled", True) is not False,
                                                  location=str(file),
                                                  note="trusted" if st.get("trusted_hash") else "not trusted yet (Codex asks)")
            for key, st in state.items():
                if "@" in key.split(":")[0]:  # plugin hooks: plugin@market:hooks/x.json:event:i:j
                    found[key] = NativeEntry(key, {"state_key": key}, enabled=st.get("enabled", True) is not False,
                                             location=str(self.config_file(Target("codex", "user"))), external=True,
                                             note="from a plugin")
            return found
        if kind == "plugins":
            return {name: NativeEntry(name, {"plugin": name}, enabled=(info or {}).get("enabled", True) is not False,
                                      location=str(self.config_file(target)))
                    for name, info in (self.config(target).get("plugins", {}) or {}).items()}
        if kind == "permissions":
            config = self.config(target)
            values = {k: config[k] for k in ("approval_policy", "sandbox_mode") if k in config}
            return {"*": NativeEntry("*", values, location=str(self.config_file(target)))} if values else {}
        return {}

    def rules_file(self, target):
        return self.home / "AGENTS.md" if target.scope == "user" else Path(target.path) / "AGENTS.md"

    def hooks_file(self, target):
        return self.home / "hooks.json" if target.scope == "user" else Path(target.path) / ".codex" / "hooks.json"

    # -- rendering ---------------------------------------------------------------
    def render(self, kind, view, target, current):
        spec = view.get("spec") or {}
        if kind == "mcp":
            return render_mcp(spec, current)
        if kind == "skills":
            return {"files": view.get("_files") or {}}, []
        if kind == "agents":
            entry = {"name": view["id"], "description": spec.get("description") or view.get("description") or "",
                     "developer_instructions": view.get("body") or ""}
            for key in ("model", "model_reasoning_effort", "sandbox_mode"):
                if spec.get(key):
                    entry[key] = spec[key]
            issues = []
            if spec.get("tools"):
                issues.append(issue("warning", "Claude-style tool lists don't exist in Codex agents; not converted"))
            if not entry["description"]:
                return None, [issue("error", "Codex agents need a description")]
            return entry, issues
        if kind == "rules":
            return {"body": view.get("body") or ""}, []
        if kind == "hooks":
            if spec.get("provider") not in (None, "codex"):
                return None, [issue("error", "hook semantics differ between agents; this hook is for " + spec["provider"])]
            if not spec.get("event") or not (spec.get("handler") or {}).get("command"):
                return None, [issue("error", "a hook needs an event and a command")]
            return {"event": spec["event"], "matcher": spec.get("matcher"), "handler": spec["handler"]}, []
        if kind == "plugins":
            return {"plugin": spec.get("plugin") or view["id"]}, []
        if kind == "permissions":
            values = {k: v for k, v in (spec.get("codex") or spec).items() if k in ("approval_policy", "sandbox_mode")}
            if not values:
                return None, [issue("error", "Codex permissions are approval_policy and sandbox_mode")]
            return values, []
        return None, [issue("error", f"unknown kind {kind}")]

    def match(self, kind, target, name, rendered, current):
        if kind == "hooks":
            from .claude import hook_name
            return current.get(hook_name(rendered)) if rendered else None
        if kind == "permissions":
            have = current.get("*").entry if current.get("*") else {}
            if rendered and all(have.get(k) == v for k, v in rendered.items()):
                return NativeEntry(name, rendered, location=str(self.config_file(target)))
            return None
        return current.get(name)

    # -- writing -------------------------------------------------------------------
    def _edit_config(self, target, backup, edit, label="config"):
        path = self.config_file(target)
        for _attempt in range(5):
            before = read_text(path)
            after = edit(before or "")
            if after == (before or ""):
                return
            try:
                atomic_write(path, after, expected_sha=sha(before))
            except Conflict:
                continue
            if backup:
                backup.snapshot_file(path, before, after, label)
            return
        raise Conflict(f"{path} kept changing; try again")

    def write(self, kind, target, name, entry, backup: Backup, prior=None):
        if kind == "mcp":
            def edit(text):
                existing = tomledit.get(text, ["mcp_servers", name]) or {}
                table = None
                if entry is not None:
                    # keep keys we don't model (tool filters, timeouts, oauth settings...)
                    table = {**{k: v for k, v in existing.items() if k not in MCP_KNOWN}, **entry}
                return tomledit.replace_table(text, ["mcp_servers", name], table)
            return self._edit_config(target, backup, edit, "mcp")
        if kind == "skills":
            dest = (self.home / "skills" if target.scope == "user" else Path(target.path) / ".agents" / "skills") / name
            return remove_skill_dir(dest, backup) if entry is None else write_skill_dir(dest, entry["files"], backup)
        if kind == "agents":
            base = self.home / "agents" if target.scope == "user" else Path(target.path) / ".codex" / "agents"
            path = base / f"{name}.toml"
            if entry is None:
                return remove_file_tracked(path, backup, "agent")
            text = "".join(f"{tomledit.quote_key(k)} = {tomledit.dump_value(v)}\n" for k, v in entry.items())
            return write_file_tracked(path, text, backup, "agent")
        if kind == "rules":
            path = self.rules_file(target)
            return write_file_tracked(path, set_managed_block(read_text(path) or "", name, None if entry is None else entry["body"]),
                                      backup, "rules")
        if kind == "hooks":
            from .claude import put_hook
            path = self.hooks_file(target)
            before = read_text(path)
            json_update(path, lambda data: put_hook(data, (prior or {}).get("name"), entry))
            if backup:
                backup.snapshot_file(path, before, read_text(path), "hooks")
            return
        if kind == "permissions":
            previous = (prior or {}).get("previous")
            current = self.entries("permissions", target).get("*")
            current = current.entry if current else {}
            keep = previous if previous is not None else {k: current.get(k) for k in ("approval_policy", "sandbox_mode")}

            def edit(text):
                values = entry if entry is not None else keep
                for key in ("approval_policy", "sandbox_mode"):
                    if entry is None or key in values:
                        text = tomledit.set_root_key(text, key, values.get(key))
                return text
            self._edit_config(target, backup, edit, "permissions")
            return {"previous": keep}
        if kind == "plugins":
            raise Refused("Codex plugins are installed from Codex; Agent Manager switches installed ones on and off")
        raise Refused(f"cannot write {kind}")

    def set_enabled(self, kind, target, name, enabled, backup):
        if kind == "mcp":
            def edit(text):
                table = tomledit.get(text, ["mcp_servers", name]) or {}
                if enabled and target.scope != "user" and set(table) <= {"enabled"}:
                    return tomledit.replace_table(text, ["mcp_servers", name], None)  # only our off switch was here
                return tomledit.set_key(text, ["mcp_servers", name], "enabled", None if enabled else False)
            return self._edit_config(target, backup, edit, "mcp")
        if kind == "plugins":
            return self._edit_config(target, backup, lambda t: tomledit.set_key(t, ["plugins", name], "enabled", bool(enabled)), "plugins")
        if kind == "skills" and target.scope == "user":
            path = str(self.home / "skills" / name / "SKILL.md")
            return self._edit_config(target, backup, lambda t: set_skill_switch(t, path, enabled), "skills")
        if kind == "hooks":
            native = self.entries("hooks", target).get(name)
            if native and native.external:
                key = name
            else:
                raise Refused("Codex hook switches apply to hooks Codex already trusts; edit or remove this one instead")
            return self._edit_config(Target("codex", "user"), backup,
                                     lambda t: tomledit.set_key(t, ["hooks", "state", key], "enabled", bool(enabled)), "hooks")
        raise Refused(f"Codex has no native switch for {kind} at {target.scope} scope")

    # -- runtime ---------------------------------------------------------------------
    def mcp_runtime(self, target):
        out = run_cli([self.binary, "mcp", "list", "--json"], cwd=target.path or str(Path.home()), timeout=60)
        if out["code"] != 0:
            return {"_error": out["stderr"].strip() or "codex mcp list failed"}
        try:
            servers = json.loads(out["stdout"])
        except ValueError:
            return {"_error": "codex mcp list returned no JSON"}
        states = {}
        for server in servers:
            auth = server.get("auth_status")
            if not server.get("enabled", True):
                state = "disabled"
            elif auth == "not_logged_in":
                state = "auth_required"
            else:
                # Codex reports configuration/auth, not whether the server answers.
                state = "unknown"
            states[server["name"]] = {"state": state, "auth": auth, "detail": server.get("disabled_reason") or auth,
                                      "transport": (server.get("transport") or {}).get("type"), "source": "codex mcp list"}
        return states

    def mcp_login_argv(self, name, logout=False):
        return [self.binary, "mcp", "logout" if logout else "login", name]

    def files_to_watch(self):
        return [str(self.home / "config.toml"), str(self.home / "skills"), str(self.home / "agents"),
                str(self.home / "hooks.json"), str(self.home / "AGENTS.md")]

    def launch_argv(self, session):
        argv, notes = [self.binary, "--no-daemon"], []
        for name in session.get("mcp_off") or []:
            argv += ["-c", f"mcp_servers.{tomledit.quote_key(name)}.enabled=false"]
        for name, entry in (session.get("mcp_add") or {}).items():
            argv += ["-c", f"mcp_servers.{tomledit.quote_key(name)}={tomledit.dump_value(entry)}"]
        return {"argv": argv, "notes": notes}

    def import_components(self):
        found = []
        user = Target("codex", "user")
        for name, native in self.entries("mcp", user).items():
            found.append({"kind": "mcp", "name": name, "native": native, "target": user, "spec": spec_from_codex(native.entry)})
        for kind in ("skills", "agents", "hooks", "plugins", "permissions"):
            for name, native in self.entries(kind, user).items():
                found.append({"kind": kind, "name": name, "native": native, "target": user})
        return found

    def keymap(self) -> dict:
        chat = ((self.config(Target("codex", "user")).get("tui", {}) or {}).get("keymap", {}) or {}).get("chat", {}) or {}
        return {"toggle_voice": chat.get("toggle_voice") or "f8", "toggle_voice_mute": chat.get("toggle_voice_mute") or "f9"}


def set_skill_switch(text, skill_path, enabled):
    """[[skills.config]] is an array of tables: rewrite only that array."""
    items = list(((tomllib.loads(text or "").get("skills") or {}).get("config")) or [])
    items = [i for i in items if os.path.realpath(i.get("path", "")) != os.path.realpath(skill_path)]
    if not enabled:
        items.append({"path": skill_path, "enabled": False})
    lines = text.splitlines(keepends=True)
    ranges = [(s, e) for s, e in tomledit.table_ranges(text, ["skills", "config"])]
    for start, end in sorted(ranges, reverse=True):
        del lines[start:end]
    text = "".join(lines)
    block = "".join(f"[[skills.config]]\npath = {tomledit.dump_value(i['path'])}\nenabled = {tomledit.dump_value(i.get('enabled', True))}\n\n"
                    for i in items)
    if block:
        text = (text.rstrip("\n") + "\n\n" if text.strip() else "") + block
    tomllib.loads(text)
    return text


def secret_keys(entry):
    keys = [f"env.{k}" for k in (entry.get("env") or {})]
    keys += [f"http_headers.{k}" for k in (entry.get("http_headers") or {})]
    if entry.get("bearer_token"):
        keys.append("bearer_token")
    return keys


def spec_from_codex(entry: dict) -> dict:
    spec = {"transport": "http" if entry.get("url") else "stdio"}
    for key in ("command", "args", "url", "cwd"):
        if entry.get(key) not in (None, [], ""):
            spec[key] = entry[key]
    env = {name: {"native": True} for name in (entry.get("env") or {})}
    env.update({name: {"env": name} for name in entry.get("env_vars") or []})
    if env:
        spec["env"] = env
    headers = {name: {"native": True} for name in (entry.get("http_headers") or {})}
    headers.update({name: {"env": var} for name, var in (entry.get("env_http_headers") or {}).items()})
    if entry.get("bearer_token_env_var"):
        headers["Authorization"] = {"env": entry["bearer_token_env_var"], "format": "Bearer {}"}
    if headers:
        spec["headers"] = headers
    extra = {k: entry[k] for k in ("startup_timeout_sec", "tool_timeout_sec", "enabled_tools", "disabled_tools") if k in entry}
    if extra:
        spec["_codex"] = extra
    return spec


def render_mcp(spec, current: NativeEntry | None):
    issues = []
    transport = spec.get("transport", "stdio")
    existing = (current.entry if current else {}) or {}
    entry = {}
    if transport == "stdio":
        if not spec.get("command"):
            return None, [issue("error", "stdio server needs a command")]
        entry["command"] = spec["command"]
        if spec.get("args"):
            entry["args"] = list(spec["args"])
        if spec.get("cwd"):
            entry["cwd"] = spec["cwd"]
        env, env_vars = {}, []
        for name, ref in (spec.get("env") or {}).items():
            if ref.get("env"):
                if ref["env"] != name:
                    issues.append(issue("error", f"env.{name}: Codex passes variables through only under their own name "
                                                 f"(env_vars); rename the reference to {name}"))
                env_vars.append(name)
            elif "value" in ref:
                env[name] = str(ref["value"])
            elif ref.get("native"):
                if name in (existing.get("env") or {}):
                    env[name] = existing["env"][name]
                else:
                    issues.append(issue("error", f"env.{name} is kept only in another agent's config; set an env reference"))
        if env:
            entry["env"] = env
        if env_vars:
            entry["env_vars"] = env_vars
    elif transport == "http":
        if not spec.get("url"):
            return None, [issue("error", "http server needs a url")]
        entry["url"] = spec["url"]
        literal, from_env = {}, {}
        for name, ref in (spec.get("headers") or {}).items():
            if ref.get("env") and name.lower() == "authorization" and ref.get("format", "Bearer {}") == "Bearer {}":
                entry["bearer_token_env_var"] = ref["env"]
            elif ref.get("env"):
                from_env[name] = ref["env"]
            elif "value" in ref:
                literal[name] = str(ref["value"])
            elif ref.get("native"):
                if name in (existing.get("http_headers") or {}):
                    literal[name] = existing["http_headers"][name]
                else:
                    issues.append(issue("error", f"headers.{name} is kept only in another agent's config; set an env reference"))
        if literal:
            entry["http_headers"] = literal
        if from_env:
            entry["env_http_headers"] = from_env
    else:
        return None, [issue("error", f"Codex doesn't support the '{transport}' transport (stdio and streamable HTTP only)")]
    for key, value in (spec.get("_codex") or {}).items():
        entry[key] = value
    if spec.get("oauth"):
        issues.append(issue("warning", "Codex discovers OAuth itself; Claude-specific oauth settings are ignored"))
    if any(i["level"] == "error" for i in issues):
        return None, issues
    return entry, issues
