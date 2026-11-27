# Recent sessions: contract

Lets a person bring back a Claude Code or Codex session whose terminal was closed (by accident or not): the
transcript stays on disk, and `claude --resume <id>` / `codex resume <id>` in the same folder continues it with
its full context.

## Core: `amctl sessions [--hours 72] [--limit 40]`

Prints JSON `{"sessions": [...]}`, newest first (by last activity). Each item:

| field | meaning |
|---|---|
| `agent` | `"claude"` or `"codex"` |
| `id` | session id (Claude: transcript file stem / `sessionId`; Codex: `session_meta.payload.id`) |
| `cwd` | folder the session ran in; `cwd_exists` false when it is gone (e.g. a removed worktree) |
| `title` | Claude: last `ai-title` (or `custom-title`); Codex: thread name if known; else the first prompt, one line, at most 80 chars |
| `first_prompt` | first real user message, one line, at most 200 chars (no system reminders / tool results) |
| `last_ts` | last activity, epoch seconds (file mtime) |
| `started_ts` | first entry time, epoch seconds |
| `messages` | number of real user messages |
| `running` | true when a live Herdr terminal runs this session now |
| `terminal` | that terminal's address when running, else null |
| `helper` | `{"name", "parent", "task"}` when the session was a helper started by hc-delegate (from the hc-delegate cost journal `$HC_DELEGATE_HOME/costs.jsonl`, default `~/.config/herdr-delegate/costs.jsonl`, matched by `session`), else null |
| `resume` | `{"argv": [...], "folder": "<cwd>"}`: `["claude", "--resume", id]` or `["codex", "resume", id]` |

Sources:
- Claude: `~/.claude/projects/*/*.jsonl` (top level only; not `subagents/`). Skip transcripts with no real user
  message.
- Codex: `~/.codex/sessions/**/rollout-*.jsonl`. Skip non-interactive ones (`session_meta.payload.originator`
  other than the TUI, if present) and ones with no user message.
- Running: `hc ls --json` terminals; Claude via the foreground pid (existing `am.usage.claude_session_for_pid`),
  Codex via the session id prefix in the terminal title (existing `am.usage` logic).

Reads only; never writes. Must be fast: read each file's head and tail, not whole multi-MB transcripts (cache by
path + mtime + size in `state/sessions-cache.json`).
