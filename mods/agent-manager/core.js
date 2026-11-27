// Bridge to the Python core (amctl). Every call is a short-lived process that
// prints JSON; nothing here keeps secrets or tokens.
import { exec, appHome, writeTextFile } from "herdr";

const PYTHONS = ["/opt/homebrew/bin/python3", "/usr/local/bin/python3", "python3"];
let python = null;

async function findPython() {
  if (python) return python;
  for (const candidate of PYTHONS) {
    try {
      const r = await exec(candidate, ["-c", "import sys,tomllib;print(sys.version_info[:2]>=(3,11))"], { timeout: 5000 });
      if (r.code === 0 && r.stdout.trim() === "True") return (python = candidate);
    } catch {}
  }
  throw new Error("Agent Manager needs Python 3.11+ (tomllib); none found");
}

export async function amctl(args, timeout = 60000) {
  const py = await findPython();
  const script = `${appHome()}/mods/agent-manager/core/amctl.py`;
  const r = await exec(py, ["-I", script, ...args], { timeout });
  let data = null;
  try { data = JSON.parse(r.stdout); } catch {}
  if (r.code !== 0 || data === null) {
    throw new Error(data?.error || r.stderr.trim().split("\n").pop() || `amctl ${args[0]} failed`);
  }
  return data;
}

export async function saveComponent(component) {
  const path = `${appHome()}/data/agent-manager/draft-${Date.now()}.json`;
  await writeTextFile(path, JSON.stringify(component, null, 2), null);
  return amctl(["save", "--file", path]);
}

export function scopeArgs(scope) {
  if (scope.kind === "global") return ["--scope", "global"];
  return ["--scope", scope.kind, "--path", scope.kind === "worktree" ? scope.worktree : scope.project];
}

export const KINDS = [
  ["mcp", "MCP"], ["skills", "Skills"], ["agents", "Agents"], ["hooks", "Hooks"],
  ["rules", "Rules"], ["plugins", "Plugins"], ["permissions", "Permissions"], ["profiles", "Profiles"],
];

export const AGENTS = [["claude", "Claude Code", "CC"], ["codex", "Codex", "CX"]];

// Display names and theme colors for every state the core reports.
export const STATES = {
  connected: ["Connected", "done"],
  applied: ["Applied", "done"],
  pending: ["Pending", "working"],
  applying: ["Applying", "working"],
  connecting: ["Connecting", "working"],
  authenticating: ["Authenticating", "working"],
  auth_required: ["Auth required", "blocked"],
  restart_required: ["Restart required", "working"],
  disconnected: ["Disconnected", "blocked"],
  error: ["Error", "blocked"],
  conflict: ["Conflict", "blocked"],
  disabled: ["Disabled", "dim"],
  unsupported: ["Unsupported", "dim"],
  unknown: ["Unknown", "unknown"],
};

export function stateLabel(state) { return (STATES[state] ?? STATES.unknown)[0]; }
export function stateColor(t, state) { return t[(STATES[state] ?? STATES.unknown)[1]] ?? t.muted; }

export function tilde(path, home) {
  if (!path) return "";
  return path === home ? "~" : path.startsWith(home + "/") ? "~" + path.slice(home.length) : path;
}

export const TEMPLATES = {
  mcp: { kind: "mcp", id: "new-server", name: "New server", description: "", providers: ["claude", "codex"],
    spec: { transport: "stdio", command: "npx", args: ["-y", "package-name"], env: { API_KEY: { env: "API_KEY" } } },
    overrides: { codex: { _codex: { startup_timeout_sec: 30 } } } },
  skills: { kind: "skills", id: "new-skill", description: "What it is for", providers: ["claude", "codex"],
    body: "---\nname: new-skill\ndescription: What it is for and when to use it\n---\n\nInstructions…\n" },
  agents: { kind: "agents", id: "new-agent", description: "When to delegate to it", providers: ["claude", "codex"],
    body: "You are …", overrides: { claude: { tools: ["Read", "Grep", "Glob"], model: "sonnet" } } },
  hooks: { kind: "hooks", id: "claude-format", providers: ["claude"],
    spec: { provider: "claude", event: "PostToolUse", matcher: "Edit|Write", handler: { type: "command", command: "echo formatted" } } },
  rules: { kind: "rules", id: "team-style", providers: ["claude", "codex"], body: "- Prefer small, reviewed diffs.\n" },
  plugins: { kind: "plugins", id: "claude.name@marketplace", providers: ["claude"], spec: { plugin: "name@marketplace", provider: "claude" } },
  permissions: { kind: "permissions", id: "readonly-git", providers: ["claude"],
    spec: { provider: "claude", claude: { allow: ["Bash(git status)", "Bash(git diff:*)"] } } },
  profiles: { kind: "profiles", id: "web", name: "Web", description: "Servers and skills for web projects", components: {} },
};
