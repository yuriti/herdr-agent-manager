"""Agent Manager core tests. Each test runs against throwaway HOME / CODEX_HOME /
CLAUDE_CONFIG_DIR / AM_HOME folders and a fake `claude` CLI; real configs are
never touched.  Run:  python3 -m unittest discover -s tests -v
"""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "core"))

from am import tomledit  # noqa: E402
from am.fsutil import Refused, atomic_write  # noqa: E402
from am.providers.base import set_managed_block, managed_blocks  # noqa: E402


class Sandbox(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="am-test-"))
        self.home = self.tmp / "home"
        self.codex = self.home / ".codex"
        self.claude = self.home / ".claude"
        for d in (self.codex, self.claude, self.tmp / "bin"):
            d.mkdir(parents=True)
        fake = self.tmp / "bin" / "claude"
        shutil.copy(HERE / "fake_claude.py", fake)
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        (self.tmp / "bin" / "codex").write_text("#!/bin/sh\necho codex-cli 0.172.0\n")
        (self.tmp / "bin" / "codex").chmod(0o755)
        self.saved = dict(os.environ)
        os.environ.update(HOME=str(self.home), CODEX_HOME=str(self.codex), CLAUDE_CONFIG_DIR=str(self.claude),
                          AM_HOME=str(self.tmp / "am"), PATH=f"{self.tmp / 'bin'}:{os.environ['PATH']}")
        self.codex_config = "# my comment\nmodel = \"gpt-x\"\n\n[mcp_servers.keep]\ncommand = \"keep\" # inline note\n\n[tui]\nterminal_title = [\"session-id\"]\n"
        (self.codex / "config.toml").write_text(self.codex_config)
        (self.claude / ".claude.json").write_text(json.dumps({"numStartups": 3, "mcpServers": {
            "secretive": {"type": "http", "url": "https://x/mcp", "headers": {"Authorization": "Bearer LITERAL-SECRET"}}}}))
        (self.claude / "settings.json").write_text(json.dumps({"theme": "dark", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo mine"}]}]}}, indent=2))

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.saved)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def engine(self):
        from am.reconcile import Engine
        from am.registry import Registry
        return Engine(Registry())

    def amctl(self, *args, stdin=None):
        run = subprocess.run([sys.executable, str(HERE.parent / "core" / "amctl.py"), *args],
                             capture_output=True, text=True, input=stdin, env=os.environ)
        return json.loads(run.stdout)

    def save(self, component):
        return self.amctl("save", stdin=json.dumps(component))

    def select(self, *args):
        return self.amctl("select", *args)


class TomlEdit(unittest.TestCase):
    TEXT = "# top\nmodel = \"m\"\n\n[a]\nx = 1 # keep me\n\n# about b\n[mcp_servers.one]\ncommand = \"c\"\n\n[mcp_servers.one.env]\nK = \"v\"\n\n[z]\ny = 2\n"

    def test_replace_keeps_everything_else(self):
        out = tomledit.replace_table(self.TEXT, ["mcp_servers", "one"], {"command": "new", "args": ["-x"]})
        self.assertIn("x = 1 # keep me", out)
        self.assertIn("# about b", out)
        self.assertIn("[z]\ny = 2", out)
        self.assertNotIn("[mcp_servers.one.env]", out)
        self.assertEqual(tomllib.loads(out)["mcp_servers"]["one"], {"command": "new", "args": ["-x"]})

    def test_insert_and_remove_round_trip(self):
        added = tomledit.replace_table(self.TEXT, ["mcp_servers", "two words"], {"url": "https://h"})
        self.assertIn('[mcp_servers."two words"]', added)
        self.assertEqual(tomledit.replace_table(added, ["mcp_servers", "two words"], None).strip(), self.TEXT.strip())

    def test_set_key_only_touches_one_line(self):
        out = tomledit.set_key(self.TEXT, ["mcp_servers", "one"], "enabled", False)
        self.assertEqual(tomllib.loads(out)["mcp_servers"]["one"]["enabled"], False)
        self.assertEqual(tomledit.set_key(out, ["mcp_servers", "one"], "enabled", None), self.TEXT)

    def test_inline_tables_are_refused(self):
        with self.assertRaises(tomledit.TomlLayoutError):
            tomledit.replace_table('mcp_servers = { one = { command = "c" } }\n', ["mcp_servers", "one"], None)


class ManagedBlocks(unittest.TestCase):
    def test_block_round_trip_keeps_user_text(self):
        text = "# My rules\nbe nice\n"
        added = set_managed_block(text, "style", "use tabs")
        self.assertEqual(managed_blocks(added), {"style": "use tabs\n"})
        self.assertEqual(set_managed_block(added, "style", None), text)


class RegistryRules(Sandbox):
    def test_literal_secrets_are_refused(self):
        result = self.save({"kind": "mcp", "id": "x", "spec": {"command": "c", "env": {"API_TOKEN": "abc"}}})
        self.assertIn("literal secret", result["error"])
        result = self.save({"kind": "mcp", "id": "x", "spec": {"command": "c", "env": {"API_TOKEN": {"env": "API_TOKEN"}}}})
        self.assertTrue(result["ok"])

    def test_atomic_write_keeps_permissions(self):
        path = self.tmp / "f"
        path.write_text("a")
        path.chmod(0o600)
        atomic_write(path, "b")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.read_text(), "b")


class Scopes(Sandbox):
    def test_inheritance_and_per_agent_state(self):
        project = self.tmp / "proj"
        project.mkdir()
        self.save({"kind": "mcp", "id": "s", "spec": {"command": "c"}})
        from am.registry import Registry
        from am.scopes import resolve, state_for
        reg = Registry()
        self.assertEqual(resolve(reg, str(project))["components"]["mcp/s"]["state"], "disabled")  # registry != on
        self.select("--scope", "global", "--ref", "mcp/s", "--state", "enabled")
        self.select("--scope", "project", "--path", str(project), "--ref", "mcp/s", "--state", "disabled", "--provider", "codex")
        eff = resolve(reg, str(project))["components"]["mcp/s"]
        self.assertEqual(state_for(eff, "claude"), ("enabled", "global"))
        self.assertEqual(state_for(eff, "codex"), ("disabled", "project"))
        # a profile attached to the project turns another server on
        self.save({"kind": "mcp", "id": "p", "spec": {"command": "p"}})
        self.save({"kind": "profiles", "id": "web", "components": {"mcp/p": {"state": "enabled"}}})
        self.amctl("profile", "--scope", "project", "--path", str(project), "--attach", "web")
        self.assertEqual(resolve(reg, str(project))["components"]["mcp/p"]["origin"], "profile:web")
        self.assertEqual(resolve(reg, None, upto="global")["components"]["mcp/p"]["state"], "disabled")


class ImportAndApply(Sandbox):
    def test_import_then_plan_changes_nothing(self):
        report = self.amctl("import")
        self.assertIn("mcp/keep", report["imported"])
        self.assertIn("mcp/secretive", report["imported"])
        plan = self.amctl("plan", "--scope", "global")
        self.assertFalse([i for i in plan["items"] if i["ops"]], plan["summary"])
        # the registry has no secret value, only a marker
        manifest = (self.tmp / "am" / "registry" / "mcp" / "secretive" / "manifest.json").read_text()
        self.assertNotIn("LITERAL-SECRET", manifest)
        self.assertNotIn("LITERAL-SECRET", json.dumps(plan))

    def test_apply_codex_keeps_file_and_rolls_back_exactly(self):
        self.save({"kind": "mcp", "id": "docs", "providers": ["codex"],
                   "spec": {"transport": "stdio", "command": "npx", "args": ["-y", "docs"], "env": {"DOCS_KEY": {"env": "DOCS_KEY"}}}})
        self.select("--scope", "global", "--ref", "mcp/docs", "--state", "enabled")
        result = self.amctl("apply", "--scope", "global")
        self.assertEqual(result["applied"], 1, result)
        text = (self.codex / "config.toml").read_text()
        self.assertTrue(text.startswith(self.codex_config.rstrip("\n")), text)  # untouched prefix, comments kept
        server = tomllib.loads(text)["mcp_servers"]["docs"]
        self.assertEqual(server, {"command": "npx", "args": ["-y", "docs"], "env_vars": ["DOCS_KEY"]})
        self.assertEqual(self.amctl("plan", "--scope", "global")["summary"].get("pending", 0), 0)
        rollback = self.amctl("rollback", result["op"])
        self.assertFalse(rollback["failed"])
        self.assertEqual((self.codex / "config.toml").read_text(), self.codex_config)

    def test_disable_uses_native_switch_and_external_edit_is_a_conflict(self):
        self.amctl("import")
        self.select("--scope", "global", "--ref", "mcp/keep", "--state", "disabled")
        self.amctl("apply", "--scope", "global")
        self.assertIs(tomllib.loads((self.codex / "config.toml").read_text())["mcp_servers"]["keep"]["enabled"], False)
        # someone edits it by hand
        text = (self.codex / "config.toml").read_text().replace('command = "keep"', 'command = "edited"')
        (self.codex / "config.toml").write_text(text)
        self.select("--scope", "global", "--ref", "mcp/keep", "--state", "enabled")
        plan = self.amctl("plan", "--scope", "global", "--ref", "mcp/keep", "--provider", "codex")
        self.assertEqual(plan["items"][0]["status"], "conflict")
        result = self.amctl("apply", "--scope", "global", "--ref", "mcp/keep")
        self.assertEqual(result["skipped"], 1)
        self.assertIn('command = "edited"', (self.codex / "config.toml").read_text())

    def test_project_disable_of_a_global_server(self):
        project = self.tmp / "proj"
        project.mkdir()
        self.amctl("import")
        self.select("--scope", "project", "--path", str(project), "--ref", "mcp/keep", "--state", "disabled")
        self.select("--scope", "project", "--path", str(project), "--ref", "mcp/secretive", "--state", "disabled")
        result = self.amctl("apply", "--scope", "project", "--path", str(project))
        self.assertEqual(result["failed"], 0, result)
        codex_project = tomllib.loads((project / ".codex" / "config.toml").read_text())
        self.assertEqual(codex_project["mcp_servers"]["keep"], {"enabled": False})
        claude_state = json.loads((self.claude / ".claude.json").read_text())
        self.assertIn("secretive", claude_state["projects"][os.path.realpath(project)]["disabledMcpServers"])
        self.assertEqual(claude_state["numStartups"], 3)  # the rest of Claude's file is kept
        # back to inherit: the project switches go away again
        self.select("--scope", "project", "--path", str(project), "--ref", "mcp/keep", "--state", "inherit")
        self.select("--scope", "project", "--path", str(project), "--ref", "mcp/secretive", "--state", "inherit")
        self.amctl("apply", "--scope", "project", "--path", str(project))
        self.assertNotIn("keep", tomllib.loads((project / ".codex" / "config.toml").read_text()).get("mcp_servers", {}))
        claude_state = json.loads((self.claude / ".claude.json").read_text())
        self.assertNotIn("secretive", claude_state["projects"][os.path.realpath(project)]["disabledMcpServers"])

    def test_removing_a_claude_server_with_literal_secret_is_blocked(self):
        self.amctl("import")
        self.select("--scope", "global", "--ref", "mcp/secretive", "--state", "disabled")
        plan = self.amctl("plan", "--scope", "global", "--ref", "mcp/secretive", "--provider", "claude")
        self.assertEqual(plan["items"][0]["status"], "error")
        self.amctl("apply", "--scope", "global")
        self.assertIn("secretive", json.loads((self.claude / ".claude.json").read_text())["mcpServers"])

    def test_git_tracked_files_need_consent(self):
        project = self.tmp / "repo"
        project.mkdir()
        subprocess.run(["git", "init", "-q", str(project)], check=True)
        (project / "AGENTS.md").write_text("# Team rules\n")
        subprocess.run(["git", "-C", str(project), "add", "AGENTS.md"], check=True)
        self.save({"kind": "rules", "id": "style", "providers": ["codex"], "body": "Prefer small diffs."})
        self.select("--scope", "project", "--path", str(project), "--ref", "rules/style", "--state", "enabled")
        result = self.amctl("apply", "--scope", "project", "--path", str(project))
        self.assertEqual(result["skipped"], 1)
        self.assertIn("git-tracked", result["results"][0]["reason"])
        self.assertEqual((project / "AGENTS.md").read_text(), "# Team rules\n")
        result = self.amctl("apply", "--scope", "project", "--path", str(project), "--allow-tracked")
        self.assertEqual(result["applied"], 1)
        text = (project / "AGENTS.md").read_text()
        self.assertTrue(text.startswith("# Team rules\n") and "Prefer small diffs." in text)

    def test_claude_hooks_only_touch_our_entry(self):
        self.save({"kind": "hooks", "id": "fmt", "providers": ["claude"],
                   "spec": {"provider": "claude", "event": "PostToolUse", "matcher": "Edit",
                            "handler": {"type": "command", "command": "prettier -w"}}})
        self.select("--scope", "global", "--ref", "hooks/fmt", "--state", "enabled")
        self.amctl("apply", "--scope", "global")
        settings = json.loads((self.claude / "settings.json").read_text())
        self.assertEqual(settings["theme"], "dark")
        self.assertEqual(settings["hooks"]["Stop"][0]["hooks"][0]["command"], "echo mine")
        self.assertEqual(settings["hooks"]["PostToolUse"][0]["matcher"], "Edit")
        self.assertNotIn("_am", json.dumps(settings))
        self.select("--scope", "global", "--ref", "hooks/fmt", "--state", "disabled")
        self.amctl("apply", "--scope", "global")
        settings = json.loads((self.claude / "settings.json").read_text())
        self.assertNotIn("PostToolUse", settings["hooks"])
        self.assertIn("Stop", settings["hooks"])

    def test_skill_with_binary_asset_round_trip(self):
        skill = self.codex / "skills" / "pics"
        (skill / "assets").mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: pics\ndescription: d\n---\nbody\n")
        png = bytes(range(256))
        (skill / "assets" / "a.png").write_bytes(png)
        self.amctl("import")
        self.assertFalse([i for i in self.amctl("plan", "--scope", "global")["items"] if i["ops"]])
        self.select("--scope", "global", "--ref", "skills/pics", "--state", "enabled")
        self.amctl("apply", "--scope", "global")
        self.assertEqual((skill / "assets" / "a.png").read_bytes(), png)

    def test_session_launch_args(self):
        self.amctl("import")
        project = self.tmp / "p2"
        project.mkdir()
        self.amctl("session", "--terminal", "t9", "--ref", "mcp/keep", "--state", "disabled")
        argv = self.amctl("launch", "--provider", "codex", "--cwd", str(project), "--session", "t9")["argv"]
        self.assertEqual(argv[:2], ["codex", "--no-daemon"])
        self.assertIn("mcp_servers.keep.enabled=false", argv)


class Usage(Sandbox):
    def test_claude_dedupes_responses_and_tracks_context(self):
        from am import usage
        sid = "11111111-2222-3333-4444-555555555555"
        (self.claude / "sessions").mkdir()
        (self.claude / "sessions" / "4242.json").write_text(json.dumps({"pid": 4242, "sessionId": sid}))
        folder = self.claude / "projects" / "-tmp-x"
        folder.mkdir(parents=True)

        def msg(mid, inp, cr, out):
            return json.dumps({"type": "assistant", "message": {"id": mid, "model": "claude-x", "usage": {
                "input_tokens": inp, "cache_creation_input_tokens": 0, "cache_read_input_tokens": cr,
                "output_tokens": out, "output_tokens_details": {"thinking_tokens": 1}}}})
        lines = [msg("m1", 10, 100, 5), msg("m1", 10, 100, 5),  # one response, two content blocks
                 json.dumps({"type": "system", "subtype": "compact_boundary", "compactMetadata": {"preTokens": 150000}}),
                 msg("m2", 20, 30, 7)]
        path = folder / f"{sid}.jsonl"
        path.write_text("\n".join(lines) + "\n")
        sub = folder / sid / "subagents"
        sub.mkdir(parents=True)
        (sub / "agent-a.jsonl").write_text(msg("s1", 1000, 0, 1) + "\n")
        stats = usage.claude_usage(4242)
        self.assertEqual(stats["tokens"], 10 + 100 + 5 + 20 + 30 + 7)
        self.assertEqual(stats["cached"], 130)
        self.assertEqual(stats["context_tokens"], 50)  # after compaction, the newest request
        self.assertEqual(stats["compactions"], 1)
        self.assertEqual(stats["subagents"]["tokens"], 1001)  # separate, not in the session total
        with path.open("a") as handle:  # incremental read picks up only new lines
            handle.write(msg("m3", 1, 0, 1) + "\n")
        self.assertEqual(usage.claude_usage(4242)["tokens"], stats["tokens"] + 2)

    def test_codex_counter_restart_is_not_double_counted(self):
        from am import usage
        acc = {}

        def tc(total, last):
            return json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {
                "total_token_usage": {"total_tokens": total, "input_tokens": total, "cached_input_tokens": 0,
                                      "output_tokens": 0, "reasoning_output_tokens": 0},
                "last_token_usage": {"total_tokens": last}, "model_context_window": 1000}}}).encode()
        usage._codex_accumulate([tc(100, 50), tc(300, 80), tc(40, 40), tc(90, 60)], acc)
        self.assertEqual(acc["base_total"] + acc["seg_total"], 390)
        self.assertEqual(acc["context"], 60)


class VoiceParsing(unittest.TestCase):
    def test_claude_states(self):
        from am.voice import claude_state
        self.assertEqual(claude_state(["───", "❯ ", "───"]), "idle")
        self.assertEqual(claude_state(["● REC · tap to send"]), "listening")
        self.assertEqual(claude_state(["listening…"]), "listening")
        self.assertEqual(claude_state(["Transcribing…"]), "processing")
        self.assertEqual(claude_state(["Do you want to proceed?", "1. Yes"]), "unknown")

    def test_codex_states(self):
        from am.voice import codex_state
        self.assertEqual(codex_state("● x", ["voice live f9 mute  /voice stop"]), "live")
        self.assertEqual(codex_state("x", ["voice muted f9 unmute  /voice stop"]), "muted")
        self.assertEqual(codex_state("x", ["voice connecting… /voice stop"]), "busy")
        self.assertEqual(codex_state("x", ["›"]), "off")
        self.assertEqual(codex_state("x", ["approve? y/n"]), "unknown")


if __name__ == "__main__":
    unittest.main()
