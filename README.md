# Herdr Agent Manager

Unofficial; not affiliated with Herdr.

> Manage what Claude Code and Codex load (MCP servers, skills, agents, hooks, rules, plugins, permissions) from one place inside [Herdr](https://herdr.dev).

## What it is

Agent Manager is a [Herdr](https://herdr.dev) mod with two parts:

- **Agent Manager** (`mods/agent-manager`): a dialog that keeps one registry of agent settings and applies it to Claude Code and Codex at the Global, Profile, Project, Worktree and Session scopes. It shows what is applied, what is pending and what conflicts, and it never edits an agent's config without a preview.
- **Active config** (`mods/agent-active`): a sidebar block that shows what is on for the project of the focused terminal. Clicking a row opens Agent Manager on that item.
- **Recent sessions** (`mods/agent-sessions`): command palette → "Resume a closed session". Lists Claude Code and Codex sessions from the last 7 days whose terminal is gone (closed by accident or not) and brings one back with `claude --resume <id>` / `codex resume <id>` in its folder, with its full context. Helpers started with [herdr-delegate](https://github.com/yuriti/herdr-delegate) that died with it come back too, each in its own tab (`hc-delegate revive`). Read-only until you press Resume. Contract: [docs/sessions-contract.md](docs/sessions-contract.md). The same mod also works as a sidebar block, "Recently closed", under Agents: click a row to resume it, hover and press × to hide it. Add `{ "id": "agent-sessions", "type": "block", "size": { "weight": 1 }, "content": { "mod": "agent-sessions", "props": { "sidebar": true } } }` to your layout's sidebar column.

The mod recipe for the Herdr gallery is in [RECIPE.md](RECIPE.md). The detailed documentation (architecture, safety rules, per-agent support table, limitations) is in [mods/agent-manager/README.md](mods/agent-manager/README.md).

The footer strip under each agent terminal (tokens, context, push-to-talk) is a separate mod in a separate repository (`agent-footer`). Agent Manager works without it. Where the detailed docs mention the footer, it is optional.

## Screenshot

![Agent Manager in demo mode](preview.png)

Shown in demo mode (`"props": {"demo": true}`): made-up data, nothing is read or changed.

## Requirements

- [Herdr](https://herdr.dev) Desktop with herdr-core (`hc`) and the `herdr-app` command on your `PATH`
- Python 3.11 or newer (uses `tomllib`; the standard library only, no third-party packages)
- Claude Code and/or Codex installed
- macOS is the tested platform. Other platforms are not verified.

## Install

```sh
git clone <repo-url> herdr-agent-manager
cd herdr-agent-manager
./install.sh
```

`install.sh` symlinks both mods into `~/.config/herdr-app/mods/`. It never overwrites a real folder: if `agent-manager` or `agent-active` is already installed as a copy, it skips that mod and prints the `mv` command to move the copy aside. If `herdr-app` is on your `PATH`, it then runs `herdr-app check` on each linked mod.

Then open Herdr, press ⌘⇧P, and choose **Agent Manager** (or **Agent Manager in a tab**). Click **Import** to read your current Claude Code and Codex setup into the registry. Import only reads; it does not change any agent config, and secret values are not copied.

For the footer strip and other optional layout steps, see [mods/agent-manager/README.md](mods/agent-manager/README.md#installation).

## How it works

- The Herdr UI (`main.js`, `core.js`) never writes agent configs. It calls `core/amctl.py`, a JSON command-line tool that is run once per request.
- Desired state lives in a versioned registry under `~/.config/herdr-agent-manager/` (override with `AM_HOME`). It stores secret references such as `{"env": "NAME"}`, never literal secret values.
- A plan step compares the desired state with what each agent's config files say now. Apply writes through the agent's own CLI where one exists (for example `claude mcp add-json`); otherwise it makes the smallest edit to the agent's file. Writes are atomic, serialized by a lock, and backed up before every change.
- Only entries that Agent Manager wrote or adopted on import are changed or removed. Entries you added yourself are shown as conflicts and left alone.
- The `agent-active` block runs `amctl active` on focus change and every 10 seconds while the window is visible.

## Tests

```sh
cd mods/agent-manager
python3 -m unittest discover -s tests -v
```

The tests use a temporary `HOME` and a fake `claude` CLI, so your real agent configs are never touched.

Before every commit run `scripts/check-private.sh`: it fails if the tree contains secrets or personal data.

```sh
scripts/check-private.sh .
```

## License

[MIT](LICENSE). Herdr and gpui-kit are Apache-2.0 and are not redistributed here; the generated `gpui-kit.d.ts` / `herdr.d.ts` / `jsconfig.json` are rewritten by Herdr on every start and are git-ignored.
