# Herdr Agent Manager

A Herdr mod that manages what Claude Code and Codex load (MCP servers, skills,
agents, hooks, rules, plugins, permissions, profiles) at the Global, Profile,
Project, Worktree and Session scopes. It works together with the `agent-footer`
mod, the 32 px strip under each agent terminal (tokens, context, push-to-talk).

Herdr itself is not modified. Everything is built from documented mechanisms:
mods (gpui-kit), `exec`, `hc`, the command palette, pane headers, and each
agent's official CLI and config files.

## Sidebar block: Active config

`mods/agent-active` sits in the sidebar under Agents (`sidebar-lists` column of
`layouts/main-agent-footer.json`, weight 1, min 90 px; drag the divider to resize).
It shows what is on for the project of the focused terminal: MCP, skills, agents, hooks, rules,
plugins and permissions in folding groups. CC/CX are colored by each agent's state
(green = applied/connected, yellow = pending/restart, red = error/conflict/auth).
Clicking a row opens Agent Manager on that component. The ⚙ opens Agent Manager for that project.
Data comes from `amctl active --cwd`, refreshed on focus change and every 10 s while the window is visible.

In Agent Manager the "Space · folder" button chooses which project to configure: local spaces
(where their shown tab's terminal is), projects the registry already knows, or any folder.

## Demo mode

Set layout or tab props to `{ "demo": true }` for screenshots. Demo mode shows
made-up data and changes nothing in your configuration.

## Installation

Requirements: Herdr Desktop with herdr-core (`hc`), Python 3.11+ (`tomllib`;
`/opt/homebrew/bin/python3` is used first), and Claude Code and/or Codex.
No third-party packages.

1. The mods live in `~/.config/herdr-app/mods/agent-manager` and `~/.config/herdr-app/mods/agent-footer`.
2. Run `herdr-app check ~/.config/herdr-app/mods/agent-manager` (and the same for `agent-footer`).
3. Open the Agent Manager from the palette (⌘⇧P → "Agent Manager", or "Agent Manager in a tab").
4. Click **Import**. It reads your current Claude Code and Codex setup into the registry
   and doesn't change any agent config. Values marked as secrets aren't copied.
5. Footer: Herdr gives a pane exactly one strip (`pane.header`, top or bottom); there's no footer slot.
   So `layouts/main-agent-footer.json` keeps Herdr's own header on top of every pane (`"mod": "pane"`)
   and puts a separate 32 px block under the terminals (`main-col` column → `agent-bottom` block,
   `{"mod": "agent-footer", "props": {"follow": true}}`). It shows the agent in focus,
   or the last one focused in the shown tab; it's one line per tab, not per split.
   Used as a pane header instead (without `follow`), the same mod draws per-pane stats.
6. Optional hotkey: add `"<key>": "agent-footer.voice"` to `keys.json`. A key has no release
   event, so this works as a toggle. Pick a key that isn't bound yet; check with `herdr-app status` / Settings.

Data lives in `~/.config/herdr-agent-manager/` (override with `AM_HOME`):
`registry/`, `state/` (ownership, runtime, usage caches), `backups/` (0700), `trash/`.

Tests: `cd ~/.config/herdr-app/mods/agent-manager && python3 -m unittest discover -s tests -v`
(21 tests, temporary HOME, fake `claude` CLI; real configs are never touched).

## Architecture

```
main.js / core.js          UI (gpui-kit). Never writes agent configs; calls amctl
core/amctl.py              JSON command line: status, plan, apply, rollback, import, usage, voice…
core/am/registry.py        Versioned registry (revision counter + .history/ journal); secret-free by validation
core/am/scopes.py          Global → Profiles → Project → Worktree → Session resolution, per-agent states
core/am/reconcile.py       Desired vs applied: plan (redacted preview), apply (lock + backup), rollback, ownership
core/am/importer.py        Native → registry (shared spec + overrides/<provider>), adopts what it imports
core/am/providers/base.py  AgentProvider contract, capabilities, native stores, Backup
core/am/providers/claude.py, codex.py   ClaudeCodeProvider, CodexProvider
core/am/tomledit.py        Table-level TOML edits (comments and foreign keys kept byte for byte)
core/am/mcp_probe.py       Reachability + tools/list over stdio / streamable HTTP (no OAuth tokens)
core/am/usage.py           Per-session token statistics from local logs
core/am/voice.py           Voice adapters (each agent's built-in voice, through its key bindings)
```

To add another agent (Hermes, OpenCode), subclass `AgentProvider`, declare its
`capabilities()`, implement `entries/render/write/set_enabled`, and register it
in `providers/__init__.py`. The UI picks up new providers from `amctl status`.

### Three kinds of state, kept apart

- **Desired**: the registry plus scope selections, resolved per agent (`amctl resolve`).
- **Applied**: what the agent's config files say now, compared with the desired entry
  (`Applied`, `Pending`, `Conflict`, `Disabled`, `Unsupported`, `Error`).
- **Runtime**: only what an agent or a probe has confirmed. `Connected` comes from
  Claude's own health check (`claude mcp list`) or a successful probe. Codex's
  `mcp list` reports auth state only, so Codex servers stay `Unknown` until probed.
  `Restart required` means agents started before the last apply that touched the item.

### Safety rules (enforced in code, covered by tests)

- The agent's own write path is used where one exists. Claude MCP: `claude mcp add-json/remove`
  with JSON on stdin. Otherwise the smallest possible edit: one TOML table or key,
  one JSON path, a delimited `<!-- herdr-agent-manager:begin id -->` block in CLAUDE.md / AGENTS.md.
- Writes are atomic with compare-and-swap. If the file changed meanwhile, the edit is retried
  or refused; it never clobbers the file. Concurrent applies are serialized with a lock.
- Every apply is backed up change by change. Rollback refuses to overwrite a file that
  changed since then (`--force` overrides that).
- Ownership: only entries Agent Manager wrote or adopted on import are edited or removed.
  A changed entry is shown as `Conflict` and skipped. A same-named unmanaged entry is never overwritten.
- Git-tracked files (`.mcp.json`, `CLAUDE.md`, `AGENTS.md`, `.codex/config.toml`, …) are skipped
  unless the preview's "Allow changes to git-tracked files" is checked.
- Secrets: the registry stores `{"env": "NAME"}` or `{"native": true}` (the value stays in
  that agent's config), never literal values. Previews and the UI redact env and header values.
  Backups are 0600 because a restored native entry may contain the user's own value.
- Claude's user-scope MCP entries have no on/off switch. Removing one that holds a literal
  secret is blocked; disable it per project instead.
- Nothing is installed or connected automatically. Import only reads. New MCP servers,
  skills, hooks and plugins come from you (the editor) and take effect only on apply.

## What is actually supported

| | Claude Code 2.1.x | Codex 0.17x |
|---|---|---|
| MCP stdio / HTTP | yes | yes |
| MCP SSE / WS | yes / health only | unsupported |
| MCP on/off | per project (`disabledMcpServers`); user scope = remove | `enabled = false` (user, project) |
| MCP OAuth | `claude mcp login/logout` in a Herdr tab | `codex mcp login/logout` in a Herdr tab |
| MCP health | `claude mcp list` | auth state via `codex mcp list --json`; reachability via probe |
| MCP tools list | via Agent Manager probe | via probe |
| Env references | `${VAR}` | `env_vars` (same name only), `env_http_headers`, `bearer_token_env_var` |
| Skills (SKILL.md) | `~/.claude/skills`, `<proj>/.claude/skills` | `$CODEX_HOME/skills`, `<proj>/.agents/skills`; native off switch (user) |
| Agents | `agents/*.md` (tools, model as overrides) | `agents/*.toml` (`developer_instructions`) |
| Hooks | settings.json, only our entry (no auto-conversion between agents) | hooks.json; Codex asks to trust new hooks; plugin hooks on/off |
| Rules | managed block in CLAUDE.md | managed block in AGENTS.md |
| Plugins | on/off of installed (`enabledPlugins`) | on/off of installed (`[plugins]`) |
| Permissions | allow/ask/deny rules we added | `approval_policy`, `sandbox_mode` (previous value restored) |
| Profiles | Agent Manager profiles (no native equivalent) | same (`[profiles.*]` not edited) |
| Session scope | `--mcp-config` adds servers; can't turn one off | `codex --no-daemon -c …` (add/turn off) |
| Footer stats | pid → `~/.claude/sessions/<pid>.json` → transcript | session id in title, or a unique thread name + cwd |
| Voice | `voice:pushToTalk`: tap mode = two presses, hold mode = key auto-repeat while held | `toggle_voice` / `toggle_voice_mute` (default F8/F9, read from `tui.keymap.chat`) |

## Limitations

- **Claude context window** isn't written to Claude's logs. The footer uses 1M when the model
  is `[1m]` or the session has exceeded 200k; otherwise it uses 200k. An inferred window is marked `≈`.
- **Codex session mapping**: the Codex TUI talks to a shared daemon, so a process can't be
  mapped to its thread. The footer needs `session-id` in `tui.terminal_title` or a uniquely
  named thread; otherwise it says so. Codex sub-agents are separate threads and aren't added in.
- **Claude sub-agents** are counted separately (tooltip/details) and never in the main total or context.
- **Push-to-talk**:
  - Claude in hold mode depends on emulating key auto-repeat through `hc keys`.
    Recording starts only from a visible empty prompt and is confirmed on screen
    ("REC" / "listening…"); otherwise it stops with a message.
  - For Codex, push-to-talk means unmute while held and mute on release. The voice session
    stays open until `/voice stop`.
  - The keyboard hotkey is a toggle: Herdr key bindings have no key-up.
  - Releasing the mouse anywhere in the window, the window losing focus, or the pane closing ends recording.
- `claude mcp add-json -` refuses stdin when it runs inside a Claude Code session (its own
  safeguard). Herdr runs it outside a session, so it works from the Agent Manager. Running amctl
  from inside a Claude session reports that refusal instead of working around it.
- Codex loads `<project>/.codex/config.toml` only for trusted projects; the plan warns.
- No live event stream from the agents is available for MCP state. Runtime state comes from an
  explicit check (Check MCP / Check). External file changes are detected by polling every 5 s while the window is visible.
- **Subscription limits** (footer, after context): account-wide, not per session. Codex: the newest
  `rate_limits` in its rollouts (only the windows your plan has, e.g. weekly only; credits in the tooltip).
  Claude: only its status line receives `rate_limits.five_hour/seven_day`, so `amctl limits-setup` adds
  `statusLine` → `core/claude_statusline.py` to `~/.claude/settings.json` (only if no statusLine is set;
  backup in `backups/`). It records the numbers and prints nothing. Values update after each Claude reply.
