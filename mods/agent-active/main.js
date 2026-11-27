// Sidebar block under Agents: which MCP servers, skills, agents, hooks, rules,
// plugins and permissions the focused agent loads in its folder (Claude Code or
// Codex only; a plain shell shows both), and where each comes from (global,
// project, a profile). A dot marks problems. Read-only; a click opens Agent
// Manager on that component. Data: amctl active (Agent Manager core).
import { View, div, svg } from "gpui-kit";
import { v_flex, h_flex } from "gpui-base";
import { appHome, checking, exec, focused, home, layout, openOverlay, panes, spaces, terminals, theme, window } from "herdr";

const KINDS = [["mcp", "MCP"], ["skills", "Skills"], ["agents", "Agents"], ["hooks", "Hooks"], ["rules", "Rules"], ["plugins", "Plugins"], ["permissions", "Permissions"]];
const AGENTS = { claude: "Claude Code", codex: "Codex" };
// Origins as people say them: the agent's global config, this project, a profile, this worktree.
const ORIGIN = (o) => (o?.startsWith("profile:") ? o.slice(8) : { global: "global", project: "project", worktree: "worktree", session: "session" }[o] ?? o);
const OK = new Set(["applied", "connected", "unknown"]);
const COLOR = { applied: "done", connected: "done", pending: "working", restart_required: "working", auth_required: "blocked",
  error: "blocked", conflict: "blocked", disconnected: "blocked", unknown: "unknown" };
const LABEL = { applied: "Applied", connected: "Connected", pending: "Pending", restart_required: "Restart required",
  auth_required: "Auth required", error: "Error", conflict: "Conflict", disconnected: "Disconnected", unknown: "Unknown" };
const PYTHONS = ["/opt/homebrew/bin/python3", "/usr/local/bin/python3", "python3"];
let python = null;

function find(node, id) {
  if (!node) return null;
  if (node.id === id) return node;
  for (const child of node.children ?? []) { const f = find(child, id); if (f) return f; }
  return null;
}
const narrow = () => (find(layout(), "sidebar")?.size?.px ?? Infinity) < 160;

async function amctl(args) {
  if (!python) {
    for (const p of PYTHONS) {
      try { if ((await exec(p, ["-c", "import tomllib"], { timeout: 4000 })).code === 0) { python = p; break; } } catch {}
    }
    if (!python) throw new Error("Python 3.11+ not found");
  }
  const r = await exec(python, ["-I", `${appHome()}/mods/agent-manager/core/amctl.py`, ...args], { timeout: 30000 });
  const data = JSON.parse(r.stdout || "null");
  if (!data || data.error) throw new Error(data?.error || r.stderr.trim() || "Agent Manager core failed");
  return data;
}

// The folder that decides: the focused terminal's, else the shown space's first pane.
function context() {
  const f = focused();
  const space = spaces().find((s) => s.id === f?.space) ?? spaces().find((s) => s.active);
  let cwd = f?.cwd ?? null;
  if (!cwd && space) {
    const tab = space.tabs.find((t) => t.active) ?? space.tabs[0];
    cwd = panes().find((p) => p.tab === tab?.id && p.cwd)?.cwd ?? space.folder ?? null;
  }
  if (space?.machine) cwd = null; // remote spaces: their configs live on that machine
  // Which agent the block describes: the focused terminal's, else every agent.
  const address = f?.terminal ?? panes().find((p) => p.pane === f?.pane)?.terminal;
  const term = terminals().find((t) => t.address === address);
  const pane = panes().find((p) => p.terminal === address);
  const said = [term?.agent, term?.report?.app, term?.status?.app, term?.program?.key, term?.program?.name,
    pane?.app, pane?.program?.key, pane?.program?.name].filter(Boolean).join(" ").toLowerCase();
  const agent = /claude/.test(said) ? "claude" : /codex/.test(said) ? "codex" : null;
  return { space, cwd: cwd || home(), agent };
}

export default class AgentActive extends View {
  init(_props, cx) {
    this.data = null;
    this.error = null;
    this.cwd = null;
    this.loading = false;
    let saved = null;
    try { saved = JSON.parse(localStorage.getItem("folded") || "null"); } catch {}
    this.folded = new Set(saved ?? ["plugins", "permissions"]);
    if (checking()) return;
    cx.timer.every(10000, (cx) => { if (window()?.visible) this.load(cx, this.cwd); });
  }

  load(cx, cwd) {
    if (!cwd || this.loading) return;
    this.loading = true;
    cx.spawn(async (cx) => {
      try {
        const data = await amctl(["active", "--cwd", cwd]);
        if (cwd === this.cwd) { this.data = data; this.error = null; }
      } catch (e) { if (cwd === this.cwd) this.error = String(e.message ?? e); }
      this.loading = false;
      cx.notify();
    });
  }

  fold(id) {
    this.folded.has(id) ? this.folded.delete(id) : this.folded.add(id);
    try { localStorage.setItem("folded", JSON.stringify([...this.folded])); } catch {}
  }

  open(select) {
    const space = context().space?.name ?? null;
    openOverlay({ mod: "agent-manager", kind: "dialog", width: 0.86, height: 0.86, props: { cwd: this.cwd, space, ...(select ? { select } : {}) } });
  }

  render(cx) {
    const t = theme();
    if (narrow()) return div().size_full().bg(t.chrome).border_t(1).border_color(t.border);
    const { space, cwd, agent } = context();
    if (cwd !== this.cwd && !checking()) {
      this.cwd = cwd;
      this.data = null;
      this.load(cx, cwd);
    }
    const d = this.data;
    const where = d?.where?.worktree ?? d?.where?.project ?? null;
    const place = where ? where.split("/").pop() : "Global";
    const scopeNote = d ? (d.scope === "global" ? "global settings" : `${d.scope}${d.known ? "" : " · global only"}`) : "";
    // The focused agent sees only what it loads; a plain shell shows what any agent loads.
    const visible = (r) => (agent ? Boolean(r.agents[agent]) : Object.keys(r.agents).length > 0);
    const stateOf = (r) => (agent ? r.agents[agent] : Object.values(r.agents).find((x) => !OK.has(x)) ?? "applied");
    const originOf = (r) => (agent ? r.origins?.[agent] : r.origin) ?? r.origin;

    const header = (kind, label, rows) => {
      const open = !this.folded.has(kind);
      const bad = rows.some((r) => COLOR[stateOf(r)] === "blocked");
      return h_flex().id(`aa-${kind}`).px(8).pt(8).h(30).flex_none().gap(6).items_center().text_size(11).font_medium()
        .cursor_pointer().hover((s) => s.text_color(t.foreground))
        .on_click((_e, cx) => { this.fold(kind); cx.notify(); })
        .child(div().text_color(t.dim).child(label))
        .child(div().text_color(t.dim).child(String(rows.length)))
        .when(bad && !open, (el) => el.child(div().size(6).rounded(3).bg(t.blocked)))
        .child(div().flex_1())
        .when(!open, (el) => el.child(svg("mods/workspace-chrome/chevron-right.svg").size(11).flex_none().text_color(t.dim)));
    };
    const row = (r) => {
      const st = stateOf(r);
      const problem = !OK.has(st);
      const origin = originOf(r);
      return h_flex().id(`aa-${r.ref}`).px(8).h(30).flex_none().rounded(8).items_center().gap(8).cursor_pointer()
        .hover((s) => s.bg(t.hover))
        .on_click(() => this.open(r.ref))
        .tooltip(`${r.ref}\nOn from: ${ORIGIN(origin)}` + (agent ? `\n${AGENTS[agent]}: ${LABEL[st] ?? st}`
          : "\n" + Object.entries(r.agents).map(([id, x]) => `${AGENTS[id]}: ${LABEL[x] ?? x}`).join("\n")))
        .child(div().flex_1().min_w(0).truncate().text_color(t.foreground).child(r.name))
        .when(problem, (el) => el.child(div().flex_none().size(6).rounded(3).bg(t[COLOR[st]] ?? t.unknown)))
        .child(div().flex_none().max_w(90).truncate().text_size(11).text_color(origin === "global" ? t.dim : t.accent).child(ORIGIN(origin)));
    };
    const groups = KINDS.map(([kind, label]) => [kind, label, (d?.groups?.[kind] ?? []).filter(visible)]).filter(([, , rows]) => rows.length);
    const rows = groups.flatMap(([kind, label, list]) => [header(kind, label, list), ...(this.folded.has(kind) ? [] : list.map(row))]);

    return v_flex().size_full().min_h(0).bg(t.chrome).border_t(1).border_color(t.border).text_size(13)
      .child(h_flex().px(16).h(41).pt(14).pb(5).flex_none().items_center().gap(6)
        .child(div().flex_none().text_size(11.5).font_medium().text_color(t.dim).child(agent ? AGENTS[agent] : "Active config"))
        .child(div().flex_1().min_w(0).truncate().text_size(11).text_color(t.dim)
          .tooltip(`${space ? "Space: " + space.name + "\n" : ""}${where ?? "No project: global settings"}${scopeNote ? "\n" + scopeNote : ""}`)
          .child(`· ${place}`))
        .when(this.loading, (el) => el.child(svg("mods/workspace-chrome/spinner.svg").size(11).flex_none().text_color(t.dim).spin(900)))
        .child(div().id("aa-open").flex_none().text_color(t.dim).hover((s) => s.text_color(t.foreground)).tooltip("Open Agent Manager")
          .on_click(() => this.open(null)).child(svg("mods/workspace-chrome/settings.svg").size(13))))
      .when(Boolean(this.error), (el) => el.child(div().px(16).text_size(11.5).text_color(t.blocked).child(this.error)))
      .when(Boolean(d?.empty_registry), (el) => el.child(div().px(16).text_size(12).text_color(t.dim)
        .child("Nothing imported yet. Open Agent Manager and click Import.")))
      .when(Boolean(d) && !d.empty_registry && rows.length === 0, (el) => el.child(div().px(16).text_size(12).text_color(t.dim).child(agent ? `${AGENTS[agent]} loads nothing managed here.` : "Nothing is on for this project.")))
      .child(v_flex().id("aa-list").flex_1().min_h(0).px(8).overflow_y_scrollbar().mode("always").children(rows));
  }
}
