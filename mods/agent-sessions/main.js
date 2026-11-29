// Recent sessions: bring back a Claude Code or Codex session whose terminal was closed, with the
// helper sessions that died with it. Transcripts stay on disk; `claude --resume <id>` /
// `codex resume <id>` in the same folder continue with the full context.
// Data: amctl sessions (Agent Manager core, docs/sessions-contract.md). Helpers come back through
// `hc-delegate revive` (herdr-delegate), each in its own tab like before.
import { View, div, image, svg } from "gpui-kit";
import { v_flex, h_flex } from "gpui-base";
import { appHome, checking, closeOverlay, exec, home, layout, notify, openOverlay, panes, props, run, terminals, theme, window } from "herdr";

const PYTHONS = ["/opt/homebrew/bin/python3", "/usr/local/bin/python3", "python3"];
const AGENT = { claude: "Claude Code", codex: "Codex" };
let python = null;

async function amctl(args, timeout = 30000) {
  if (!python) {
    for (const p of PYTHONS) {
      try { if ((await exec(p, ["-c", "import tomllib"], { timeout: 4000 })).code === 0) { python = p; break; } } catch {}
    }
    if (!python) throw new Error("Python 3.11+ is required");
  }
  const r = await exec(python, ["-I", `${appHome()}/mods/agent-manager/core/amctl.py`, ...args], { timeout });
  let data = null;
  try { data = JSON.parse(r.stdout); } catch {}
  if (r.code !== 0 || !data) throw new Error(data?.error || r.stderr.trim().split("\n").pop() || "amctl sessions failed");
  return data;
}

// A program from ~/.local/bin (Herdr's own PATH may not have it).
async function tool(name, args, timeout) {
  for (const p of [`${home()}/.local/bin/${name}`, name]) {
    try { return await exec(p, args, { timeout }); } catch {}
  }
  throw new Error(`${name} not found`);
}

const tilde = (p) => (p && p.startsWith(home()) ? "~" + p.slice(home().length) : p ?? "");
function ago(ts) {
  const m = Math.max(0, Math.round((Date.now() / 1000 - ts) / 60));
  if (m < 1) return "just now";
  if (m < 60) return `${m} min ago`;
  const h = Math.round(m / 60);
  return h < 48 ? `${h} h ago` : `${Math.round(h / 24)} d ago`;
}
// Short age for the sidebar: "5m", "3h", "2d".
function agoShort(ts) {
  const m = Math.max(0, Math.round((Date.now() / 1000 - ts) / 60));
  if (m < 60) return `${Math.max(1, m)}m`;
  const h = Math.round(m / 60);
  return h < 48 ? `${h}h` : `${Math.round(h / 24)}d`;
}
function find(node, id) {
  if (!node) return null;
  if (node.id === id) return node;
  for (const child of node.children ?? []) { const f = find(child, id); if (f) return f; }
  return null;
}
// The sidebar's rail goes by its width (as in the built-in Agents block).
const narrow = () => (find(layout(), "sidebar")?.size?.px ?? Infinity) < 160;
const SIDEBAR_LIMIT = 15;
const SIDEBAR_HOURS = 24;   // older closed sessions stay in the full list (clock icon)
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function demoSessions() {
  const now = Date.now() / 1000;
  const s = (agent, id, title, cwd, min, messages, helpers = [], running = false) => ({
    agent, id, title, cwd: `/home/demo/${cwd}`, cwd_exists: true, last_ts: now - min * 60, messages, running,
    helpers: helpers.map(([name, a]) => ({ name, agent: a, id: `${name}-id`, cwd_exists: true, task: "" })) });
  return [
    s("claude", "a1", "Release checklist for billing-api", "code/billing-api", 3, 42, [["tests", "codex"], ["docs", "claude"]]),
    s("codex", "b2", "Fix flaky webhook retry test", "code/billing-api", 26, 9),
    s("claude", "c3", "Dark mode for the dashboard", "code/dashboard", 95, 17, [["tokens", "codex"]]),
    s("claude", "d4", "Weekly dependency updates", "code/dashboard", 15, 6, [], true),
    s("codex", "e5", "Migrate charts to the new API", "code/dashboard", 60 * 26, 23),
  ];
}

export default class AgentSessions extends View {
  init(_props, cx) {
    this.demo = Boolean(props()?.demo ?? _props?.demo);
    this.sessions = null;
    this.error = null;
    this.showRunning = false;
    this.showHelpers = false;   // helper sessions on their own (accepted and removed ones)
    this.busy = {};            // id -> "Resuming…"
    // Sidebar block (`"props": {"sidebar": true}` in a layout): closed sessions under Agents, click to resume.
    this.sidebar = Boolean(props()?.sidebar ?? _props?.sidebar);
    this.hidden = new Set();   // sidebar: ids the person dismissed
    try { this.hidden = new Set(JSON.parse(localStorage.getItem("hidden") || "[]")); } catch {}
    this.hovered = null;       // sidebar: row under the pointer
    this.terms = null;         // sidebar: live terminal addresses, to reload when one closes
    this.loading = false;
    if (checking()) return;
    this.load(cx);
    if (this.sidebar) cx.timer.every(20000, (cx) => { if (window()?.visible) this.load(cx); });
  }

  hide(id) {
    this.hidden.add(id);
    // Keep only ids still listed, so the stored set does not grow forever.
    const listed = new Set((this.sessions ?? []).map((s) => s.id));
    try { localStorage.setItem("hidden", JSON.stringify([...this.hidden].filter((x) => listed.has(x)))); } catch {}
  }

  load(cx) {
    if (this.demo) { this.sessions = demoSessions(); cx.notify(); return; }
    if (this.loading) return;
    this.loading = true;
    cx.spawn(async (cx) => {
      try {
        this.sessions = (await amctl(["sessions", "--hours", "168", "--limit", "60"])).sessions ?? [];
        this.error = null;
      } catch (e) {
        this.error = String(e?.message ?? e);
      }
      this.loading = false;
      cx.notify();
    });
  }

  // The new tab's terminal address, for attaching revived helpers to it.
  async terminalOf(pane) {
    for (let i = 0; i < 50; i++) {
      const p = panes().find((x) => x.pane === pane);
      if (p?.terminal) return p.terminal;
      await sleep(100);
    }
    return null;
  }

  resume(cx, s) {
    if (this.demo) { notify({ title: "Sessions", body: "demo", level: "info", timeout: 2000 }); return; }
    this.busy[s.id] = "Resuming…";
    cx.notify();
    cx.spawn(async (cx) => {
      const problems = [];
      try {
        const opened = await tool("herdr-app", ["do", "tab.new", JSON.stringify({ argv: s.resume.argv, folder: s.cwd, name: (s.title || AGENT[s.agent]).slice(0, 40) })], 15000);
        let tab = null;
        try { tab = JSON.parse(opened.stdout); } catch {}
        // `herdr-app do tab.new` prints {space, tab, terminal} (older builds: pane), or {error} and exits 1.
        if (opened.code !== 0 || tab?.error || !(tab?.terminal || tab?.pane)) throw new Error(tab?.error || opened.stderr.trim() || "Could not open a tab");
        const helpers = (s.helpers ?? []).filter((h) => h.cwd_exists !== false);
        if (helpers.length) {
          this.busy[s.id] = `Bringing back ${helpers.length} helper${helpers.length > 1 ? "s" : ""}…`;
          cx.notify();
          const parent = tab.terminal ?? await this.terminalOf(tab.pane);
          if (!parent) throw new Error("The resumed session has no terminal yet; helpers were not brought back");
          for (const h of helpers) {
            const r = await tool("hc-delegate", ["revive", h.name, "--session", h.id, "--parent", parent], 30000);
            const address = /\((t[0-9a-z]+)\)/.exec(r.stdout)?.[1];
            if (r.code !== 0 || !address) { problems.push(`${h.name}: ${(r.stderr || r.stdout).trim().split("\n").pop() || "revive failed"}`); continue; }
            run("terminal.keep", { terminal: address, place: "tab" });   // its own tab, as before
          }
          for (const h of s.helpers ?? []) if (h.cwd_exists === false) problems.push(`${h.name}: its folder is gone`);
        }
        notify({ title: "Session resumed", body: problems.length ? `With problems:\n${problems.join("\n")}` : (s.title || s.id), level: problems.length ? "error" : "info" });
        this.close();
      } catch (e) {
        notify({ title: "Could not resume", body: String(e?.message ?? e), level: "error" });
      } finally {
        delete this.busy[s.id];
        cx.notify();
      }
    });
  }

  close() { if (props()?.overlay) closeOverlay(props().overlay); }

  button(t, id, label, onClick, { primary = false, disabled = false, tooltip = null } = {}) {
    return div().id(id).h(26).px(10).flex().items_center().rounded(6).text_size(12).flex_none()
      .when(primary, (el) => el.bg(disabled ? t.raised : t.solid).text_color(disabled ? t.dim : t.solid_foreground))
      .when(!primary, (el) => el.border(1).border_color(t.border).text_color(disabled ? t.dim : t.foreground))
      .when(!disabled, (el) => el.cursor_pointer().hover((st) => st.bg(primary ? t.accent : t.hover)).on_click((_e, cx) => { cx.stop_propagation(); onClick(cx); }))
      .when(Boolean(tooltip), (el) => el.tooltip(tooltip))
      .child(label);
  }

  row(t, s) {
    const helpers = s.helpers ?? [];
    const busy = this.busy[s.id];
    const gone = s.cwd_exists === false;
    const meta = [AGENT[s.agent] ?? s.agent, tilde(s.cwd), ago(s.last_ts), `${s.messages ?? 0} messages`];
    return h_flex().id(`s-${s.id}`).px(12).py(9).gap(12).items_center().rounded(8).hover((st) => st.bg(t.hover))
      .child(div().size(8).rounded(4).flex_none().bg(s.running ? t.working : s.agent === "codex" ? t.ansi4 : t.accent))
      .child(v_flex().flex_1().min_w(0).gap(3)
        .child(div().truncate().text_color(t.foreground).child(`${s.helper ? `helper ${s.helper.name} · ` : ""}${s.title || s.first_prompt || s.id}`))
        .child(div().truncate().text_size(12).text_color(t.dim).child(meta.join(" · ")))
        .when(helpers.length > 0, (el) => el.child(div().truncate().text_size(12).text_color(t.muted)
          .child(`with ${helpers.length} helper${helpers.length > 1 ? "s" : ""}: ${helpers.map((h) => `${h.name} (${AGENT[h.agent] ?? h.agent})`).join(", ")}`))))
      .when(Boolean(busy), (el) => el.child(div().text_size(12).text_color(t.accent).child(busy)))
      .when(!busy && s.running, (el) => el.child(this.button(t, `show-${s.id}`, "Show", () => { run("agent.focus", { terminal: s.terminal }); this.close(); }, { tooltip: "Running now: go to its terminal" })))
      .when(!busy && !s.running, (el) => el.child(this.button(t, `resume-${s.id}`, "Resume", (cx) => this.resume(cx, s), {
        primary: true, disabled: gone,
        tooltip: gone ? `Its folder is gone: ${tilde(s.cwd)}` : `New tab: ${s.resume?.argv?.join(" ") ?? ""}${helpers.length ? `\nThen its helpers, each in its own tab` : ""}`,
      })));
  }

  // Sidebar block: closed sessions (no helpers, folder still there), newest first; click resumes.
  renderSidebar(cx) {
    const t = theme();
    if (narrow()) return div().size_full().bg(t.chrome).border_t(1).border_color(t.border);
    // A terminal closed or opened: reload now, so a just-closed session shows up at once.
    const terms = terminals().map((x) => x.address).sort().join(" ");
    if (this.terms !== null && terms !== this.terms && !this.demo) this.load(cx);
    this.terms = terms;
    const since = Date.now() / 1000 - SIDEBAR_HOURS * 3600;
    const shown = (this.sessions ?? []).filter((s) => !s.running && !s.helper && s.cwd_exists !== false && !this.hidden.has(s.id) && s.last_ts >= since).slice(0, SIDEBAR_LIMIT);
    const row = (s) => {
      const busy = this.busy[s.id];
      const helpers = s.helpers ?? [];
      const tip = [s.title || s.first_prompt || s.id, `${AGENT[s.agent] ?? s.agent} · ${tilde(s.cwd)}`, `${ago(s.last_ts)} · ${s.messages ?? 0} messages`,
        ...(helpers.length ? [`With ${helpers.length} helper${helpers.length > 1 ? "s" : ""}: ${helpers.map((h) => h.name).join(", ")}`] : []),
        "Click to resume in a new tab"].join("\n");
      const over = this.hovered === s.id;
      return h_flex().id(`rs-${s.id}`).px(8).h(30).flex_none().rounded(8).items_center().gap(8)
        .when(!busy, (el) => el.cursor_pointer().hover((st) => st.bg(t.hover)).on_click((_e, cx) => this.resume(cx, s)))
        .on_hover((on, cx) => {
          if (on) this.hovered = s.id;
          else if (this.hovered === s.id) this.hovered = null;
          cx.notify();
        })
        .tooltip(tip)
        // The agent's icon from Herdr's program table (~/.config/herdr-app/icons), like the Agents block.
        .child(image(`icons/${s.agent}.svg`).w(14).h(14).flex_none())
        .child(div().flex_1().min_w(0).truncate().text_color(over && !busy ? t.foreground : t.muted).child(s.title || s.first_prompt || s.id))
        .when(helpers.length > 0, (el) => el.child(div().flex_none().text_size(11).text_color(t.dim).child(`+${helpers.length}`)))
        .when(Boolean(busy), (el) => el.child(svg("mods/workspace-chrome/spinner.svg").size(11).flex_none().text_color(t.dim).spin(900)))
        .when(!busy && !over, (el) => el.child(div().flex_none().text_size(11).text_color(t.dim).child(agoShort(s.last_ts))))
        .when(!busy && over, (el) => el.child(div().id(`rs-x-${s.id}`).flex_none().text_color(t.dim).hover((st) => st.text_color(t.foreground))
          .tooltip("Hide from this list").on_click((_e, cx) => { cx.stop_propagation(); this.hide(s.id); cx.notify(); })
          .child(svg("mods/workspace-chrome/x.svg").size(11))));
    };
    return v_flex().size_full().min_h(0).bg(t.chrome).border_t(1).border_color(t.border).text_size(13)
      .child(h_flex().px(16).h(41).pt(14).pb(5).flex_none().items_center().gap(6)
        .child(div().flex_none().text_size(11.5).font_medium().text_color(t.dim).child("Recently closed"))
        .child(div().flex_1())
        .when(this.loading, (el) => el.child(svg("mods/workspace-chrome/spinner.svg").size(11).flex_none().text_color(t.dim).spin(900)))
        .child(div().id("rs-all").flex_none().text_color(t.dim).hover((st) => st.text_color(t.foreground)).tooltip("All recent sessions (7 days)")
          .on_click(() => openOverlay({ mod: "agent-sessions", kind: "dialog", width: 0.7, height: 0.75 })).child(svg("mods/workspace-chrome/clock.svg").size(13))))
      .when(this.error != null, (el) => el.child(div().px(16).text_size(11.5).text_color(t.blocked).child(this.error)))
      .when(this.sessions != null && shown.length === 0 && this.error == null, (el) => el.child(div().px(16).text_size(12).text_color(t.dim).child("No closed sessions in the last 24 hours.")))
      .child(v_flex().id("rs-list").flex_1().min_h(0).px(8).overflow_y_scrollbar().mode("always").children(shown.map(row)));
  }

  render(cx) {
    if (this.sidebar) return this.renderSidebar(cx);
    const t = theme();
    const all = this.sessions ?? [];
    const shown = all.filter((s) => (this.showRunning || !s.running) && (this.showHelpers || !s.helper));
    return v_flex().size_full().bg(t.background).text_color(t.foreground).text_size(13)
      .child(h_flex().px(16).py(12).gap(10).items_center().border_b(1).border_color(t.border)
        .child(div().text_size(15).child("Recent sessions"))
        .child(div().flex_1().text_size(12).text_color(t.dim).child("Closed Claude Code and Codex sessions from the last 7 days. Resume continues with the full context."))
        .child(this.button(t, "sessions-helpers", this.showHelpers ? "Hide helpers" : "Show helpers", (cx) => { this.showHelpers = !this.showHelpers; cx.notify(); }, { tooltip: "Helper sessions started with hc-delegate, listed on their own" }))
        .child(this.button(t, "sessions-running", this.showRunning ? "Hide running" : "Show running", (cx) => { this.showRunning = !this.showRunning; cx.notify(); }))
        .child(this.button(t, "sessions-refresh", "Refresh", (cx) => this.load(cx))))
      .child(v_flex().id("sessions-list").flex_1().min_h(0).overflow_y_scroll().p(8).gap(2)
        .when(this.error != null, (el) => el.child(div().p(12).text_color(t.blocked).child(this.error)))
        .when(this.sessions == null && this.error == null, (el) => el.child(div().p(12).text_color(t.dim).child("Reading transcripts…")))
        .when(this.sessions != null && shown.length === 0, (el) => el.child(div().p(12).text_color(t.dim).child("No closed sessions in the last 7 days.")))
        .children(shown.map((s) => this.row(t, s))));
  }
}
