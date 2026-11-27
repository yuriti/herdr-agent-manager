# Agent Manager

Two Herdr mods for people who run Claude Code and Codex. **Agent Manager** is a large dialog (opened from the command palette) that keeps one registry of what the agents load (MCP servers, skills, agents, hooks, rules, plugins, permissions, profiles) and shows, per agent, what is applied, pending or in conflict. **Active config** is a small sidebar block under the agents list that shows what is on for the focused terminal's folder; a click on a row opens the dialog on that item.

![Agent Manager](preview.png)

(The screenshot shows demo mode: `"props": {"demo": true}`, made-up data, nothing read or changed.)

## What you see

### Agent Manager dialog

An overlay dialog, 86% of the window wide and 86% high (`overlay: {kind: "dialog", width: 0.86, height: 0.86}`), background `theme().popover`, text `foreground`. Top to bottom:

1. **Header** (padding 16px sides, 14px top, 10px bottom, 1px bottom border, rows 10px apart):
   - Row 1: title "Agent Manager" (15px, semibold); one pill per agent ("Claude Code", "Codex": 22px high, fully rounded, `raised` background, 11.5px) with a 6px dot, green (`done`) if the CLI is installed, `dim` if not, then its version; a busy label with a 12px spinner (`mods/workspace-chrome/spinner.svg`, 900 ms) while a command runs; buttons **Import** and **Check MCP** (26px high, 6px radius, 1px border, 12px text); an X icon (14px) that closes the dialog, only when opened as an overlay.
   - Row 2: a segmented control **Global / Project / Worktree** (`raised` track, 2px padding, 22px segments, the active one has the `background` fill and a small shadow); a project picker button (26px high, bordered: "Space", the space name, "·", the folder shortened with `~`, a chevron-down); a 11.5px dim line saying what the scope means ("Global: every project, unless a project or worktree says otherwise", or "Project settings for ~/code/acme-api"); in Project or Worktree scope also **Start Claude Code** and **Start Codex** buttons.
2. **Kind tabs** (38px high, 1px bottom border): MCP, Skills, Agents, Hooks, Rules, Plugins, Permissions, Profiles. Each tab is 28px high, 12.5px text, with the item count in 10.5px dim; the active tab has the `selected` background. Right side of the strip: a search box (180px × 26px, 1px `input` border) and a segmented filter **All / On / Off / Issues**.
3. **Body**, two columns:
   - Left, 440px wide, 1px right border, scrolling list with a scrollbar. Each row is 48px high, 12px side padding, 7px radius: name (13px), when scope is not Global a small tag showing whether this scope overrides the inherited value (`accent`) or not (`dim`); under it a 11.5px dim description or a one-line summary (URL, or command + args, or hook event). On the right: one 18px chip per agent ("CC", "CX", 10.5px semibold, outlined in the state color at 40% alpha) and a 30×18px on/off switch (`accent` when on, `raised` when off). The Profiles tab lists profiles instead (48px rows: name, "N components · description").
   - Right, the selected item: name (14px semibold), buttons **Edit** and **Preview**, reference line `kind/id · source`, description; a "<SCOPE> scope" label with a segmented control (**Inherit / On / Off**; Global has only On / Off), the text `effective: <state> (<origin>)` and an `Inheritance: global=… → project=…` line; then one bordered, 8px-rounded card per agent with its own **Same / On / Off** control, a state pill, the target file scope, `wants` and `next` operations, issues, conflict text, and a now/desired diff in the terminal font. MCP cards add **Check**, and for URL servers **Sign in** / **Sign out**. When nothing is selected: "Select a component", or "The registry is empty. Import reads your current Claude Code and Codex setup."
4. **Footer** (44px, 1px top border): "N pending · N need attention · registry rev N" (12px; shows the error in `blocked` when there is one), **Roll back last apply** (only after an apply), **Refresh**, **Preview changes** (filled `solid` button when something is pending).

State colors (theme tokens): `connected` and `applied` = `done`; `pending`, `applying`, `connecting`, `authenticating`, `restart_required` = `working` (the in-progress ones show a 10px spinner); `auth_required`, `disconnected`, `error`, `conflict` = `blocked`; `disabled`, `unsupported` = `dim`; `unknown` = `unknown`. Pills are 20px high with the color at 12% background (`color + "1f"`).

Demo mode shows 5 MCP servers (GitHub, Linear, Sentry with an error, Playwright, Postgres), skills, agents, hooks and so on, project scope `/home/demo/code/acme-api`, registry revision 12.

### Active config sidebar block

Fills the sidebar slot under the agents list (`place: "none"`, title "Active agent config"). Background `chrome`, 1px top border. Top to bottom:

- Header row, 41px: label (11.5px, medium, `dim`) "Claude Code", "Codex" or "Active config"; then `· <project folder name>` (11px, `dim`, truncated; "Global" when there is no project); a 11px spinner while loading; a 13px settings icon (`settings.svg`) that opens the dialog.
- Rows grouped by kind in this order: MCP, Skills, Agents, Hooks, Rules, Plugins, Permissions. A group header is 30px high (11px medium `dim`: label and count; a 6px `blocked` dot if folded and containing a problem; a chevron-right when folded). Rows are 30px high, 8px radius, 13px: name (truncated), a 6px state dot only for problem states, and the origin on the right (11px, max 90px, `dim` for "global", `accent` for project, worktree or a profile name). Plugins and Permissions start folded.
- Messages: "Nothing imported yet. Open Agent Manager and click Import.", "<Agent> loads nothing managed here." or "Nothing is on for this project." (12px, `dim`); errors in 11.5px `blocked`.
- If the sidebar node is narrower than 160px the block draws only an empty chrome strip.

## How it behaves

- **Scopes.** Global, Project and Worktree. A component is On, Off or Inherit per scope, and an agent can be overridden separately (Same / On / Off). Project and worktree come from the chosen space's folder (its git repository, or the worktree inside it). The picker lists open spaces plus other registry projects, with a "shown" tag for the visible space, and has a folder picker (`pickFolder`, prompt "Use this folder"). The last tab and scope are remembered in `localStorage` (`am.tab`, `am.scope`).
- **Nothing is written until you apply.** Toggling stores the choice in the registry only. **Preview changes** (or **Preview** on one item) opens a plan panel replacing the right column: "N changes to apply", each item as `kind/id → Agent`, the operations, the target file, issues, and "Conflict: … (skipped)". Env and header values are hidden. If a target file is tracked by git, apply is blocked until the "Allow changes to git-tracked files" checkbox is ticked. Apply runs with `--expect-revision`, so a registry that changed meanwhile is refused. After applying: a toast "Applied N changes" (warning if some were skipped, error if some failed; "Running agents pick up most changes after a restart."), and **Roll back last apply** appears and undoes that operation from backups.
- **Safety.** Only entries Agent Manager wrote or adopted are changed or removed; entries you added yourself show as Conflict and stay. Every write is atomic, locked and backed up first.
- **Import** reads the current Claude Code and Codex configs into the registry (secrets are stored as `{"env": "NAME"}` references, never values) and toasts "N new, N unchanged" (warning if some differ and were kept).
- **Check MCP** asks each agent for its MCP health. **Check** on one card contacts or starts that server and prints "Reachable in N ms · N tools: …" or the failure. **Sign in / Sign out** opens a new Herdr tab (`tab.new`, with `argv`) running the agent's own `mcp login` command and closes the dialog; Start Claude Code / Start Codex opens a new tab in the folder with session overrides applied.
- **Edit / new** opens a JSON editor (gpui-base `Editor`, the terminal font) for the component; saving validates the JSON. Deleting removes it from the registry only ("Apply to take it out of the agents' configs too.").
- **Refresh.** The dialog reloads when the agents' native files change on disk ("Agent configs changed outside Agent Manager; refreshed.").
- **Sidebar block.** It follows the focused terminal: the agent is guessed from the terminal's agent or program name (`claude` or `codex`; anything else shows what any agent loads). It reloads on focus change and every 10 s while the window is visible. Row click opens the dialog on that component (`openOverlay` with `props: {cwd, space, select: "<kind>/<id>"}`); the settings icon opens it without a selection. Folding a group is saved in `localStorage` (`folded`). Remote spaces (`space.machine`) fall back to the home folder's global settings.
- Status: working, blocked, done and idle are Herdr terminal statuses and this mod does not show them; the states above are about configuration, not about a running agent.

## Built from

- `mods/agent-manager/mod.json`: `{"place": "none", "title": "Agent Manager", "overlay": {"kind": "dialog", "width": 0.86, "height": 0.86}}` plus two palette entries: "Agent Manager" (`mod.open {name: "agent-manager"}`) and "Agent Manager in a tab" (`tab.new {name: "Agents", mod: "agent-manager"}`).
- `mods/agent-manager/main.js` (the dialog, a `View` subclass), `core.js` (the bridge: finds Python, runs `amctl`, state names and colors, JSON templates for new components).
- `mods/agent-manager/core/` (Python, standard library only; 3.11+ for `tomllib`): `amctl.py`, a JSON command-line tool run once per request as `python3 -I core/amctl.py <command>` with commands such as `status`, `plan`, `apply`, `rollback`, `import`, `select`, `profile`, `save`, `delete`, `mcp-check`, `mcp-probe`, `login-argv`, `launch`, `active`; package `am/` with `registry.py`, `reconcile.py`, `scopes.py`, `fsutil.py`, `tomledit.py`, `importer.py`, `mcp_probe.py`, and `providers/claude.py`, `providers/codex.py`. Desired state lives in `~/.config/herdr-agent-manager/` (override with `AM_HOME`). `tests/` uses a fake `claude` CLI and a temporary `HOME`.
- `mods/agent-active/mod.json`: `{"place": "none", "title": "Active agent config"}`; `main.js` (the block). It has no code of its own for reading configs: it calls `~/.config/herdr-app/mods/agent-manager/core/amctl.py active --cwd <folder>`, so it requires the agent-manager mod installed beside it.
- Herdr API used: `View`, `div`, `svg` (gpui-kit); `v_flex`, `h_flex`, `Input`, `InputState`, `Editor`, `EditorState`, `Scrollbar` (gpui-base); `theme`, `settings`, `home`, `appHome`, `exec`, `writeTextFile`, `run` (`tab.new`), `notify`, `openOverlay`, `closeOverlay`, `pickFolder`, `props`, `focused`, `spaces`, `panes`, `terminals`, `layout`, `window`, `checking`. The sidebar block skips its timer and loading when `checking()` is true (`herdr-app check`). Icons come from the shipped `workspace-chrome` mod (`chevron-down`, `chevron-right`, `settings`, `spinner`, `x`). Theme tokens used: `popover`, `chrome`, `background`, `foreground`, `muted`, `dim`, `border`, `input`, `raised`, `selected`, `hover`, `accent`, `accent_foreground`, `solid`, `solid_foreground`, `done`, `working`, `blocked`, `unknown`.
- Programs run: Python (`/opt/homebrew/bin/python3`, `/usr/local/bin/python3`, then `python3`; the first one that imports `tomllib`), the `claude` and `codex` CLIs, `git`, and `hc` (`~/.local/bin/hc ls --json`) to find terminals.
- Art: none of its own; icons come from `workspace-chrome`.

## Watch out

- **What it reaches** (tell the person before installing):
  - **Runs programs** through `exec` and from Python: `python3`, `claude`, `codex`, `git` (to find repository roots), `hc`, and, when you press Check, the MCP servers' own `command` (spawned, then asked for its tool list). Sign in/out and Start open visible Herdr tabs running the agent CLI.
  - **Network:** only when you press Check on an MCP server with a URL: a POST to that server's URL (with headers or bearer token taken from the environment variables the entry names). The sidebar block never uses the network.
  - **Files outside its folder:** reads and, on Apply, edits the agents' own config: `~/.claude.json`, `~/.claude/` (settings, skills, agents), `~/.codex/` (`config.toml`, hooks, agents, sessions), and in a project `.mcp.json`, `.claude/`, `.codex/`. Reads and writes its registry and backups in `~/.config/herdr-agent-manager/`. The dialog writes drafts to `<appHome>/data/agent-manager/`.
  - Never changes an agent config without a preview and a backup; secret values are never copied into the registry.
- Both mods are `place: "none"` and have no `keys.json`. The dialog opens only from the command palette (⌘⇧P) or the sidebar block; no shortcut ships.
- The Python lookup list is macOS-oriented; on another system `python3` must be 3.11+. Python `-I` (isolated mode) is used so the folder's modules are not imported by accident.
- The sidebar block expects the folder `mods/agent-manager` next to it under the Herdr app home; renaming that folder breaks it.
- The sidebar block shows nothing until the registry has been imported once.
- Names in the code: the mod folders must be `agent-manager` and `agent-active` (the block opens `mod: "agent-manager"`).
- The footer strip under each terminal (tokens, context, push-to-talk) is a separate mod; core commands `usage`, `limits`, `voice` exist for it and nothing in these two mods calls them.
- Demo mode ignores local configuration: most buttons (Import, Check) only show a toast "demo".
- macOS is the tested platform; others are not verified.

## Done when

- `herdr-app check` passes for `agent-manager` and `agent-active`.
- ⌘⇧P lists "Agent Manager" and "Agent Manager in a tab"; the first opens a dialog about 86% of the window with the header, eight kind tabs, a 440px list and a 44px footer.
- With `"props": {"demo": true}` the dialog shows made-up servers with Sentry marked Error and no Python process is needed.
- **Import** fills the registry from your real Claude Code and Codex setup and reports counts; nothing in the agents' files changes.
- Toggling a component and pressing **Preview changes** lists the planned operations without writing; **Apply** writes them, creates a backup and **Roll back last apply** restores the previous files.
- An entry you added yourself to a Claude or Codex config shows as Conflict and survives Apply.
- Under the Agents list, the sidebar block shows the focused terminal's agent, the folder name and grouped rows with origins; clicking a row opens the dialog on that component.
- `cd mods/agent-manager && python3 -m unittest discover -s tests` passes.
