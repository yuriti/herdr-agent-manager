// Agent Manager: one place to see and change what Claude Code and Codex load
// (MCP servers, skills, agents, hooks, rules, plugins, permissions, profiles)
// at Global / Project / Worktree scope. All reads and writes go through the
// Python core (core/amctl.py): it plans changes, shows them redacted, applies
// with backups and rolls back. This view never writes agent configs itself.

import { View, div, svg } from "gpui-kit";
import { v_flex, h_flex, InputState, Input, Scrollbar, EditorState, Editor } from "gpui-base";
import { checking, closeOverlay, focused, home, notify, panes, pickFolder, props, run, settings, spaces, theme, window } from "herdr";
import { amctl, saveComponent, scopeArgs, KINDS, AGENTS, stateLabel, stateColor, tilde, TEMPLATES } from "./core.js";

const SCOPES = [["global", "Global"], ["project", "Project"], ["worktree", "Worktree"]];
const FILTERS = [["all", "All"], ["on", "On"], ["off", "Off"], ["issues", "Issues"]];
const ICON = (name) => `mods/workspace-chrome/${name}.svg`;

function remember(key, value) {
  try { if (value === undefined) return localStorage.getItem(key); localStorage.setItem(key, value); } catch {}
  return null;
}

// Synthetic records for screenshots. Demo mode never consults local configuration.
function demoData() {
  const records = [
    ["mcp", "github", "GitHub", "Repository tools", { url: "https://api.githubcopilot.com/mcp/" }],
    ["mcp", "linear", "Linear", "Issue tracking", { url: "https://mcp.linear.app/mcp" }],
    ["mcp", "sentry", "Sentry", "Error monitoring", { url: "https://mcp.sentry.dev/mcp" }, "error"],
    ["mcp", "playwright", "Playwright", "Browser automation", { command: "npx", args: ["@playwright/mcp"] }],
    ["mcp", "postgres", "Postgres", "Local database tools", { command: "npx", args: ["-y", "@modelcontextprotocol/server-postgres", "postgresql://localhost:5432/acme"] }],
    ["mcp", "filesystem", "Filesystem", "Workspace files", { command: "npx", args: ["-y", "@modelcontextprotocol/server-filesystem", "~/code/acme-api"] }, "disabled"],
    ["skills", "review", "Code review", "Review changes for bugs and regressions", { instructions: "Review the changes and report actionable findings." }],
    ["skills", "tests", "Test writer", "Add focused tests", { instructions: "Cover important behavior and edge cases." }],
    ["skills", "release", "Release notes", "Summarize changes for a release", { instructions: "Write concise release notes." }],
    ["agents", "reviewer", "Reviewer", "Reviews pull requests", { model: "default", instructions: "Review code for correctness." }],
    ["agents", "researcher", "Researcher", "Explores implementation options", { model: "default", instructions: "Research the task and report findings." }],
    ["hooks", "format", "Format on save", "Formats changed files", { event: "PostToolUse", matcher: "Edit", handler: { command: "npm run format" } }],
    ["hooks", "test", "Run tests", "Checks changes before completion", { event: "Stop", handler: { command: "npm test" } }],
    ["rules", "style", "Code style", "Keep changes focused and readable", { text: "Follow the existing project conventions." }],
    ["rules", "testing", "Testing", "Cover behavior with focused tests", { text: "Add tests for behavior changes." }],
    ["plugins", "typescript", "TypeScript tools", "Language support", { plugin: "typescript" }],
    ["plugins", "security", "Security review", "Checks common security issues", { plugin: "security" }],
    ["permissions", "tests", "Run tests", "Allow the test suite", { rule: "Bash(npm test)" }],
    ["permissions", "git", "Git status", "Allow read-only git status", { rule: "Bash(git status:*)" }],
  ];
  const components = records.map(([kind, id, name, description, entry, state]) => {
    const desired = state === "disabled" ? "disabled" : "enabled";
    const agent = () => ({ state: state ?? "applied", desired, target: { scope: "global" }, ops: [], tracked: [],
      issues: state === "error" ? [{ level: "error", message: "Connection failed; check the server configuration." }] : [],
      before: { entry, enabled: desired === "enabled" }, after: { entry } });
    return { kind, id, ref: `${kind}/${id}`, name, description, source: { type: "demo" },
      effective: { state: desired, origin: "global", trail: [{ scope: "global", state: desired, providers: {} }] },
      agents: { claude: agent(), codex: agent() } };
  });
  return { components, profiles: [
    { id: "web", name: "Web development", description: "Browser and repository tools", components: { "mcp/github": "enabled", "mcp/playwright": "enabled", "skills/review": "enabled" } },
    { id: "backend", name: "Backend", description: "API and database workflow", components: { "mcp/postgres": "enabled", "skills/tests": "enabled", "rules/testing": "enabled" } },
  ], agents: { claude: { installed: true, version: "2.1.0", path: "claude" }, codex: { installed: true, version: "0.170.0", path: "codex" } },
  project: { profiles: ["backend"], worktrees: {} }, summary: { pending: 0, error: 1 }, revision: 12 };
}

export default class AgentManager extends View {
  init(_props, cx) {
    this.demo = Boolean(props()?.demo ?? _props?.demo);
    this.userHome = this.demo ? "/home/demo" : home();
    this.tab = this.demo ? "mcp" : remember("am.tab") || "mcp";
    this.scope = this.demo ? { kind: "project", project: "/home/demo/code/acme-api", worktree: null }
      : { kind: remember("am.scope") || "global", project: null, worktree: null };
    this.filter = "all";
    this.status = null;
    this.error = null;
    this.busy = null;          // what's running now ("Loading", "Applying", ...)
    this.selected = this.demo ? null : props()?.select ?? null;   // ref, e.g. "mcp/posthog"
    if (this.selected) this.tab = this.selected.split("/")[0];
    this.transient = {};       // ref|provider -> applying/connecting/authenticating
    this.preview = null;       // plan shown before apply
    this.allowTracked = false;
    this.editing = null;       // {state: EditorState, isNew}
    this.probe = {};           // ref|provider -> probe result
    this.lastOp = null;
    this.fingerprint = null;
    this.externalChange = false;
    this.picking = false;      // the project picker is open
    this.knownProjects = [];
    const f = this.demo ? null : focused();
    this.context = this.demo ? { cwd: "/home/demo/code/acme-api", space: "acme-api" }
      : { cwd: props()?.cwd || f?.cwd || this.userHome, space: props()?.space ?? spaces().find((s) => s.id === f?.space)?.name ?? null };
    this.search = InputState.new({ placeholder: "Search…" });
    this.search.on("change", (_e, cx) => cx.notify());
    if (this.demo) { this.status = demoData(); return; }
    if (checking()) return;
    this.locate(cx);
    // External changes: agents and people edit these files too.
    cx.timer.every(5000, (cx) => this.watch(cx));
  }

  // ---- data ------------------------------------------------------------
  locate(cx) {
    const cwd = this.context.cwd;
    cx.spawn(async (cx) => {
      try {
        const where = await amctl(["where", "--cwd", cwd]);
        this.scope.project = where.project;
        this.scope.worktree = where.worktree;
        if (this.scope.kind === "worktree" && !where.worktree) this.scope.kind = where.project ? "project" : "global";
        if (this.scope.kind === "project" && !where.project) this.scope.kind = "global";
      } catch (e) { this.error = String(e.message ?? e); }
      this.refresh(cx);
    });
  }

  // Projects to pick from: each local space (where its shown tab's first terminal is now),
  // then projects the registry already knows.
  candidates() {
    if (this.demo) return [{ space: "acme-api", cwd: "/home/demo/code/acme-api", active: true }];
    const seen = new Set();
    const items = [];
    for (const s of spaces()) {
      if (s.machine) continue;
      const tab = s.tabs.find((t) => t.active) ?? s.tabs[0];
      const cwd = panes().find((p) => p.tab === tab?.id && p.cwd)?.cwd ?? s.folder;
      if (!cwd || seen.has(`${s.name}|${cwd}`)) continue;
      seen.add(`${s.name}|${cwd}`);
      items.push({ space: s.name, cwd, active: s.active });
    }
    for (const p of this.knownProjects) {
      if (items.some((i) => i.cwd === p.path)) continue;
      items.push({ space: null, cwd: p.path, known: p });
    }
    return items;
  }

  openPicker(cx) {
    this.picking = !this.picking;
    this.preview = null;
    this.editing = null;
    cx.notify();
    if (!this.picking || this.demo) return;
    cx.spawn(async (cx) => {
      try { this.knownProjects = await amctl(["projects"]); } catch {}
      cx.notify();
    });
  }

  choose(cx, cwd, space) {
    if (this.demo) { this.picking = false; cx.notify(); return; }
    this.context = { cwd, space };
    this.picking = false;
    if (this.scope.kind === "global") { this.scope.kind = "project"; remember("am.scope", "project"); }
    this.selected = null;
    this.locate(cx);
  }

  pickOther(cx) {
    if (this.demo) return this.demoNotice();
    cx.spawn(async (cx) => {
      const folder = await pickFolder({ prompt: "Use this folder" }).catch(() => null);
      if (folder) this.choose(cx, folder, null);
      cx.notify();
    });
  }

  refresh(cx, quiet = false) {
    if (this.demo) { if (!quiet) this.demoNotice(); return; }
    if (!quiet) this.busy = "Loading";
    cx.notify();
    cx.spawn(async (cx) => {
      try {
        this.status = await amctl(["status", ...scopeArgs(this.scope)], 90000);
        this.error = null;
        this.externalChange = false;
        const fp = await amctl(["fingerprint"]);
        this.fingerprint = JSON.stringify(fp.files);
      } catch (e) { this.error = String(e.message ?? e); }
      this.busy = null;
      cx.notify();
    });
  }

  watch(cx) {
    if (!window()?.visible || this.busy || !this.fingerprint) return;
    cx.spawn(async (cx) => {
      try {
        const fp = await amctl(["fingerprint"]);
        if (JSON.stringify(fp.files) !== this.fingerprint) {
          this.externalChange = true;
          this.fingerprint = JSON.stringify(fp.files);
          this.refresh(cx, true);
        }
      } catch {}
    });
  }

  demoNotice() { notify({ title: "demo", level: "info" }); }

  act(cx, label, work, after = true) {
    if (this.demo) return this.demoNotice();
    if (this.busy) return;
    this.busy = label;
    cx.notify();
    cx.spawn(async (cx) => {
      try { await work(cx); this.error = null; }
      catch (e) { this.error = String(e.message ?? e); }
      this.busy = null;
      if (after) this.refresh(cx, true); else cx.notify();
    });
  }

  components() {
    const q = this.search.value().trim().toLowerCase();
    const all = (this.status?.components ?? []).filter((c) => c.kind === this.tab);
    return all.filter((c) => {
      if (q && !`${c.id} ${c.name} ${c.description}`.toLowerCase().includes(q)) return false;
      const states = Object.values(c.agents).map((a) => a.state);
      if (this.filter === "on") return c.effective?.state === "enabled" || Object.values(c.effective?.by_provider ?? {}).some((p) => p.state === "enabled");
      if (this.filter === "off") return c.effective?.state !== "enabled";
      if (this.filter === "issues") return states.some((s) => ["error", "conflict", "pending", "auth_required", "restart_required", "disconnected"].includes(s));
      return true;
    });
  }

  // ---- actions -----------------------------------------------------------
  setState(cx, ref, state, provider) {
    const scope = this.scope.kind === "worktree" ? ["--scope", "worktree", "--path", this.scope.project, "--worktree", this.scope.worktree]
      : this.scope.kind === "project" ? ["--scope", "project", "--path", this.scope.project] : ["--scope", "global"];
    this.act(cx, "Saving", async () => {
      await amctl(["select", ...scope, "--ref", ref, "--state", state, ...(provider ? ["--provider", provider] : [])]);
    });
  }

  toggle(cx, c) {
    const on = c.effective?.state === "enabled";
    if (this.scope.kind === "global") return this.setState(cx, c.ref, on ? "disabled" : "enabled");
    // in a project: flip relative to what is inherited, and go back to inherit when that matches
    const inherited = (c.effective?.trail ?? []).filter((t) => t.scope !== this.scope.kind);
    const base = inherited.reverse().find((t) => t.state !== "inherit")?.state ?? "disabled";
    const next = on ? "disabled" : "enabled";
    this.setState(cx, c.ref, next === base ? "inherit" : next);
  }

  openPreview(cx, refs = null) {
    this.act(cx, "Planning", async () => {
      const plan = await amctl(["plan", ...scopeArgs(this.scope), ...(refs ?? []).flatMap((r) => ["--ref", r])], 90000);
      this.preview = { ...plan, items: plan.items.filter((i) => i.ops.some((o) => o.op !== "adopt")), refs };
    }, false);
  }

  apply(cx) {
    const plan = this.preview;
    if (!plan) return;
    for (const item of plan.items) this.transient[`${item.ref}|${item.provider}`] = "applying";
    this.act(cx, "Applying", async () => {
      const result = await amctl(["apply", ...scopeArgs(this.scope), "--expect-revision", String(plan.revision),
        ...(plan.refs ?? []).flatMap((r) => ["--ref", r]), ...(this.allowTracked ? ["--allow-tracked"] : [])], 180000);
      this.transient = {};
      this.preview = null;
      this.lastOp = result.op;
      const skipped = result.results.filter((r) => r.status !== "applied");
      notify({
        title: `Applied ${result.applied} change${result.applied === 1 ? "" : "s"}`,
        body: skipped.length ? skipped.map((r) => `${r.ref} (${r.provider}): ${r.reason}`).join("\n") : "Running agents pick up most changes after a restart.",
        level: result.failed ? "error" : skipped.length ? "warning" : "success",
      });
    });
  }

  rollback(cx) {
    const op = this.lastOp;
    if (!op) return;
    this.act(cx, "Rolling back", async () => {
      const result = await amctl(["rollback", op]);
      if (result.failed.length) throw new Error(result.failed.map((f) => `${f.change}: ${f.reason}`).join("\n"));
      this.lastOp = null;
      notify({ title: "Rolled back", body: `${result.undone.length} change(s) undone`, level: "success" });
    });
  }

  importAll(cx) {
    this.act(cx, "Importing", async () => {
      const r = await amctl(["import"], 120000);
      notify({ title: "Import finished", level: r.conflicts.length ? "warning" : "success",
        body: `${r.imported.length} new, ${r.unchanged.length} unchanged` + (r.conflicts.length ? `, ${r.conflicts.length} differ from the registry (kept): ${r.conflicts.join(", ")}` : "") });
    });
  }

  checkMcp(cx) {
    if (this.demo) return this.demoNotice();
    for (const c of this.status?.components ?? []) if (c.kind === "mcp") for (const p of Object.keys(c.agents)) this.transient[`${c.ref}|${p}`] = "connecting";
    this.act(cx, "Checking MCP", async () => {
      await amctl(["mcp-check", ...scopeArgs(this.scope)], 180000);
      this.transient = {};
    });
  }

  probeOne(cx, c, provider) {
    if (this.demo) return this.demoNotice();
    const key = `${c.ref}|${provider}`;
    this.transient[key] = "connecting";
    this.act(cx, "Probing", async () => {
      this.probe[key] = await amctl(["mcp-probe", ...scopeArgs(this.scope), "--ref", c.ref, "--provider", provider], 60000);
      delete this.transient[key];
    });
  }

  login(cx, c, provider, logout = false) {
    const name = c.agents[provider]?.before?.name ?? c.id;
    this.act(cx, logout ? "Signing out" : "Opening sign-in", async () => {
      const { argv } = await amctl(["login-argv", "--provider", provider, "--name", name, ...(logout ? ["--logout"] : [])]);
      // The agent's own command, in a visible terminal: its browser flow, its token store.
      run("tab.new", { name: `${logout ? "Sign out" : "Sign in"}: ${name}`, argv, folder: this.scope.project ?? this.userHome });
      if (!logout) this.transient[`${c.ref}|${provider}`] = "authenticating";
      props()?.overlay && closeOverlay(props().overlay);
    }, false);
  }

  launch(cx, provider) {
    const cwd = this.scope.worktree ?? this.scope.project ?? this.userHome;
    this.act(cx, "Launching", async () => {
      const { argv, notes } = await amctl(["launch", "--provider", provider, "--cwd", cwd]);
      run("tab.new", { argv, folder: cwd });
      if (notes?.length) notify({ title: "Session overrides", body: notes.join("\n"), level: "info" });
    }, false);
  }

  edit(cx, c) {
    this.act(cx, "Loading", async () => {
      const kind = c ? c.kind : this.tab;
      let value = c ? await amctl(["get", kind, c.id]) : structuredClone(TEMPLATES[kind]);
      for (const key of ["schema", "revision", "updated", "created"]) delete value[key];
      const t = theme();
      this.editing = {
        isNew: !c,
        state: EditorState.new({ language: "json", value: JSON.stringify(value, null, 2), font_family: settings().font_family,
          syntax: { string: t.ansi2, number: t.ansi3, keyword: t.ansi5, comment: t.dim } }),
      };
    }, false);
  }

  saveEdit(cx) {
    let value;
    try { value = JSON.parse(this.editing.state.value()); }
    catch (e) { this.error = `JSON: ${e.message}`; cx.notify(); return; }
    this.act(cx, "Saving", async () => {
      await saveComponent(value);
      this.selected = `${value.kind}/${value.id}`;
      this.editing = null;
    });
  }

  remove(cx, c) {
    this.act(cx, "Deleting", async () => {
      await amctl(["delete", c.kind, c.id]);
      this.selected = null;
      notify({ title: `${c.id} removed from the registry`, body: "Apply to take it out of the agents' configs too.", level: "info" });
    });
  }

  attachProfile(cx, id, attach) {
    if (this.demo) return this.demoNotice();
    if (this.scope.kind === "global") {
      this.error = "Attach profiles to a project or worktree";
      return cx.notify();
    }
    const scope = this.scope.kind === "worktree" ? ["--scope", "worktree", "--path", this.scope.project, "--worktree", this.scope.worktree] : ["--scope", "project", "--path", this.scope.project];
    this.act(cx, "Saving", () => amctl(["profile", ...scope, attach ? "--attach" : "--detach", id]));
  }

  // ---- small pieces ------------------------------------------------------
  button(t, id, label, onClick, { primary = false, disabled = false, tooltip = null } = {}) {
    return div().id(id).h(26).px(10).flex().items_center().rounded(6).text_size(12).flex_none()
      .when(primary, (el) => el.bg(disabled ? t.raised : t.solid).text_color(disabled ? t.dim : t.solid_foreground))
      .when(!primary, (el) => el.border(1).border_color(t.border).text_color(disabled ? t.dim : t.foreground))
      .when(!disabled, (el) => el.cursor_pointer().hover((s) => s.bg(primary ? t.accent : t.hover)).on_click((_e, cx) => { cx.stop_propagation(); onClick(cx); }))
      .when(Boolean(tooltip), (el) => el.tooltip(tooltip))
      .child(label);
  }

  segmented(t, id, options, value, onPick) {
    return h_flex().id(id).p(2).gap(2).rounded(7).bg(t.raised).flex_none().children(options.map(([key, label, disabled]) =>
      div().id(`${id}-${key}`).h(22).px(9).flex().items_center().rounded(5).text_size(12)
        .when(key === value, (el) => el.bg(t.background).text_color(t.foreground).shadow_sm())
        .when(key !== value && !disabled, (el) => el.text_color(t.muted).cursor_pointer().hover((s) => s.text_color(t.foreground)).on_click((_e, cx) => onPick(cx, key)))
        .when(Boolean(disabled), (el) => el.text_color(t.dim))
        .child(label)));
  }

  pill(t, state) {
    const color = stateColor(t, state);
    return h_flex().flex_none().gap(5).items_center().h(20).px(7).rounded(10).bg(color + "1f").text_size(11).text_color(color)
      .when(["applying", "connecting", "authenticating"].includes(state), (el) => el.child(svg(ICON("spinner")).size(10).spin(900)))
      .child(stateLabel(state));
  }

  agentState(c, provider) {
    return this.transient[`${c.ref}|${provider}`] ?? c.agents[provider]?.state ?? "unknown";
  }

  chip(t, c, provider, short) {
    const state = this.agentState(c, provider);
    const color = stateColor(t, state);
    const off = state === "unsupported" || state === "disabled";
    return div().id(`chip-${c.ref}-${provider}`).flex_none().h(18).px(5).flex().items_center().rounded(4).text_size(10.5).font_semibold()
      .border(1).border_color(off ? t.border : color + "66").text_color(off ? t.dim : color)
      .tooltip(`${AGENTS.find((a) => a[0] === provider)[1]}: ${stateLabel(state)}`)
      .child(short);
  }

  switchControl(t, id, on, onClick, disabled = false) {
    return div().id(id).w(30).h(18).flex_none().rounded(9).p(2).flex().items_center()
      .bg(on ? (disabled ? t.dim : t.accent) : t.raised).border(1).border_color(on ? "#00000000" : t.border)
      .when(!disabled, (el) => el.cursor_pointer().on_click((_e, cx) => { cx.stop_propagation(); onClick(cx); }))
      .when(on, (el) => el.justify_end())
      .child(div().size(12).rounded(6).bg(on ? t.accent_foreground : t.muted));
  }

  // ---- render --------------------------------------------------------------
  header(t) {
    const agents = this.status?.agents ?? {};
    const scopeOptions = SCOPES.map(([k, l]) => [k, l, k === "project" ? !this.scope.project : k === "worktree" ? !this.scope.worktree : false]);
    const where = this.scope.kind === "worktree" ? this.scope.worktree : this.scope.kind === "project" ? this.scope.project : null;
    return v_flex().flex_none().gap(10).px(16).pt(14).pb(10).border_b(1).border_color(t.border)
      .child(h_flex().gap(10).items_center()
        .child(div().text_size(15).font_semibold().text_color(t.foreground).child("Agent Manager"))
        .children(AGENTS.map(([id, name]) => {
          const a = agents[id];
          return h_flex().id(`agent-${id}`).gap(5).items_center().h(22).px(8).rounded(11).bg(t.raised).text_size(11.5)
            .text_color(a?.installed ? t.muted : t.dim)
            .tooltip(a?.installed ? `${a.path}` : `${name} is not installed`)
            .child(div().size(6).rounded(3).bg(a?.installed ? t.done : t.dim))
            .child(`${name}${a?.version ? " " + a.version : ""}`);
        }))
        .child(div().flex_1())
        .when(Boolean(this.busy), (el) => el.child(h_flex().gap(6).items_center().text_size(12).text_color(t.muted)
          .child(svg(ICON("spinner")).size(12).spin(900)).child(this.busy)))
        .child(this.button(t, "am-import", "Import", (cx) => this.importAll(cx), { tooltip: "Read existing Claude Code and Codex configs into the registry (no secrets copied)" }))
        .child(this.button(t, "am-check", "Check MCP", (cx) => this.checkMcp(cx), { tooltip: "Ask each agent for its MCP health and auth state" }))
        .when(Boolean(props()?.overlay), (el) => el.child(div().id("am-close").p(4).rounded(5).cursor_pointer().text_color(t.dim)
          .hover((s) => s.bg(t.hover).text_color(t.foreground)).on_click(() => closeOverlay(props().overlay)).child(svg(ICON("x")).size(14)))))
      .child(h_flex().gap(10).items_center()
        .child(this.segmented(t, "am-scope", scopeOptions, this.scope.kind, (cx, k) => { this.scope.kind = k; if (!this.demo) remember("am.scope", k); this.preview = null; if (!this.demo) this.refresh(cx); else cx.notify(); }))
        .child(h_flex().id("am-picker").min_w(0).h(26).px(8).gap(6).items_center().rounded(6).cursor_pointer()
          .border(1).border_color(this.picking ? t.accent : t.border).hover((s) => s.bg(t.hover))
          .tooltip("Choose the space / project to configure")
          .on_click((_e, cx) => this.openPicker(cx))
          .child(div().flex_none().text_size(11).text_color(t.dim).child("Space"))
          .child(div().flex_none().max_w(160).truncate().text_size(12).font_medium().text_color(t.foreground).child(this.context.space ?? "—"))
          .child(div().flex_none().text_size(11).text_color(t.dim).child("·"))
          .child(div().min_w(0).truncate().text_size(12).text_color(t.muted)
            .child(tilde(this.scope.worktree ?? this.scope.project ?? this.context.cwd, this.userHome)))
          .child(svg(ICON("chevron-down")).size(11).flex_none().text_color(t.dim)))
        .child(div().flex_1().min_w(0).truncate().text_size(11.5).text_color(t.dim)
          .child(this.scope.kind === "global" ? "Global: every project, unless a project or worktree says otherwise"
            : `${SCOPES.find((x) => x[0] === this.scope.kind)[1]} settings for ${tilde(where ?? "", this.userHome)}`))
        .when(this.scope.kind !== "global", (el) => el.children(AGENTS.map(([id, name]) =>
          this.button(t, `launch-${id}`, `Start ${name}`, (cx) => this.launch(cx, id), { tooltip: "New tab with this folder's effective configuration (session overrides included)" })))));
  }

  tabs(t) {
    const counts = {};
    for (const c of this.status?.components ?? []) counts[c.kind] = (counts[c.kind] ?? 0) + 1;
    counts.profiles = this.status?.profiles?.length ?? 0;
    return h_flex().flex_none().gap(2).px(12).h(38).items_center().border_b(1).border_color(t.border)
      .children(KINDS.map(([k, label]) => h_flex().id(`tab-${k}`).h(28).px(10).gap(6).items_center().rounded(6).text_size(12.5)
        .when(this.tab === k, (el) => el.bg(t.selected).text_color(t.foreground))
        .when(this.tab !== k, (el) => el.text_color(t.muted).cursor_pointer().hover((s) => s.bg(t.hover)).on_click((_e, cx) => {
          this.tab = k; if (!this.demo) remember("am.tab", k); this.selected = null; this.editing = null; cx.notify(); }))
        .child(label).child(div().text_size(10.5).text_color(t.dim).child(String(counts[k] ?? 0)))))
      .child(div().flex_1())
      .child(div().w(180).h(26).px(8).flex().items_center().rounded(6).border(1).border_color(t.input).bg(t.background)
        .child(Input.new(this.search).flex_1().text_size(12).text_color(t.foreground)))
      .child(this.segmented(t, "am-filter", FILTERS, this.filter, (cx, k) => { this.filter = k; cx.notify(); }))
      .child(this.button(t, "am-new", "New", (cx) => this.edit(cx, null)));
  }

  row(t, c) {
    const on = c.effective?.state === "enabled";
    const selected = this.selected === c.ref;
    const overridden = (c.effective?.trail ?? []).some((x) => x.scope === this.scope.kind && x.state !== "inherit") || c.effective?.overridden;
    const origin = c.effective?.origin ?? "default";
    return h_flex().id(`row-${c.ref}`).flex_none().h(48).px(12).gap(10).items_center().rounded(7).cursor_pointer()
      .when(selected, (el) => el.bg(t.selected))
      .when(!selected, (el) => el.hover((s) => s.bg(t.hover)))
      .on_click((_e, cx) => { this.selected = c.ref; this.editing = null; cx.notify(); })
      .child(v_flex().flex_1().min_w(0).gap(2)
        .child(h_flex().gap(6).items_center().min_w(0)
          .child(div().truncate().text_size(13).text_color(t.foreground).child(c.name || c.id))
          .when(this.scope.kind !== "global", (el) => el.child(div().flex_none().text_size(10.5).text_color(overridden ? t.accent : t.dim)
            .child(overridden ? "overridden" : origin === "default" ? "" : `from ${origin}`))))
        .child(div().truncate().text_size(11.5).text_color(t.dim).child(c.description || this.summary(c))))
      .children(AGENTS.map(([id, , short]) => this.chip(t, c, id, short)))
      .child(this.switchControl(t, `sw-${c.ref}`, on, (cx) => this.toggle(cx, c)));
  }

  summary(c) {
    const a = Object.values(c.agents).find((x) => x.after || x.before);
    const entry = a?.after?.entry ?? a?.before?.entry ?? {};
    if (c.kind === "mcp") return entry.url ?? [entry.command, ...(entry.args ?? [])].filter(Boolean).join(" ");
    if (c.kind === "hooks") return `${entry.event ?? ""} ${entry.matcher ?? ""} · ${entry.handler?.command ?? ""}`;
    if (c.kind === "plugins") return entry.plugin ?? c.id;
    return c.source?.type === "imported" ? `imported from ${(c.source.from ?? []).join(", ")}` : "";
  }

  detail(t, c) {
    const scopeState = (c.effective?.trail ?? []).find((x) => x.scope === this.scope.kind);
    const here = scopeState?.state ?? "inherit";
    const options = this.scope.kind === "global"
      ? [["enabled", "On"], ["disabled", "Off"]]
      : [["inherit", "Inherit"], ["enabled", "On"], ["disabled", "Off"]];
    return v_flex().id("am-detail").size_full().overflow_y_scroll().p(16).gap(14)
      .child(v_flex().gap(4)
        .child(h_flex().gap(8).items_center()
          .child(div().flex_1().min_w(0).truncate().text_size(14).font_semibold().text_color(t.foreground).child(c.name || c.id))
          .child(this.button(t, "am-edit", "Edit", (cx) => this.edit(cx, c)))
          .child(this.button(t, "am-preview-one", "Preview", (cx) => this.openPreview(cx, [c.ref]))))
        .child(div().text_size(11.5).text_color(t.dim).child(`${c.ref}${c.source?.type ? " · " + c.source.type : ""}`))
        .when(Boolean(c.description), (el) => el.child(div().text_size(12).text_color(t.muted).child(c.description))))
      .child(v_flex().gap(6)
        .child(this.label(t, `${SCOPES.find((s) => s[0] === this.scope.kind)[1]} scope`))
        .child(h_flex().gap(8).items_center()
          .child(this.segmented(t, "am-here", options, this.scope.kind === "global" && here === "inherit" ? "disabled" : here, (cx, k) => this.setState(cx, c.ref, k)))
          .child(div().text_size(11.5).text_color(t.dim).child(`effective: ${c.effective?.state ?? "disabled"} (${c.effective?.origin ?? "default"})`)))
        .when((c.effective?.trail ?? []).length > 0, (el) => el.child(div().text_size(11).text_color(t.dim)
          .child("Inheritance: " + c.effective.trail.map((x) => `${x.scope}=${x.state}${Object.keys(x.providers ?? {}).length ? " [" + Object.entries(x.providers).map(([p, s]) => `${p}:${s}`).join(", ") + "]" : ""}${x.overrides ? "+overrides" : ""}`).join(" → ")))))
      .children(AGENTS.map(([id, name]) => this.agentPanel(t, c, id, name, scopeState)));
  }

  label(t, text) {
    return div().text_size(11).font_semibold().text_color(t.dim).child(text.toUpperCase());
  }

  agentPanel(t, c, provider, name, scopeState) {
    const a = c.agents[provider];
    if (!a) return div();
    const state = this.agentState(c, provider);
    const per = scopeState?.providers?.[provider] ?? "inherit";
    const probe = this.probe[`${c.ref}|${provider}`] ?? a.runtime?.probe;
    const supported = state !== "unsupported";
    return v_flex().gap(8).p(12).rounded(8).border(1).border_color(t.border).bg(t.background)
      .child(h_flex().gap(8).items_center()
        .child(div().flex_1().text_size(12.5).font_medium().text_color(supported ? t.foreground : t.dim).child(name))
        .when(supported, (el) => el.child(this.segmented(t, `per-${provider}`, [["inherit", "Same"], ["enabled", "On"], ["disabled", "Off"]], per,
          (cx, k) => this.setState(cx, c.ref, k, provider))))
        .child(this.pill(t, state)))
      .when(supported, (el) => el.child(div().text_size(11.5).text_color(t.dim)
        .child(`${a.target.scope} scope${a.target.path ? " · " + tilde(a.target.path, this.userHome) : ""} · wants ${a.desired}${a.ops.length ? " · next: " + a.ops.join(", ") : ""}`)))
      .children(a.issues.map((i, n) => div().id(`issue-${provider}-${n}`).text_size(11.5)
        .text_color(i.level === "error" ? t.blocked : i.level === "warning" ? t.working : t.dim).child(i.message)))
      .when(Boolean(a.conflict), (el) => el.child(div().text_size(11.5).text_color(t.blocked).child(`Conflict: ${a.conflict}`)))
      .when(a.tracked.length > 0, (el) => el.child(div().text_size(11.5).text_color(t.working).child(`Git-tracked, needs consent: ${a.tracked.map((p) => tilde(p, this.userHome)).join(", ")}`)))
      .when(Boolean(a.runtime?.detail) && c.kind === "mcp", (el) => el.child(div().text_size(11.5).text_color(t.muted).child(`${a.runtime.source}: ${a.runtime.detail}`)))
      .when(Boolean(probe), (el) => el.child(div().text_size(11.5).text_color(probe.state === "connected" ? t.done : t.blocked)
        .child(probe.state === "connected" ? `Reachable in ${probe.ms} ms · ${probe.tools_known ? probe.tools.length + " tools: " + probe.tools.slice(0, 12).join(", ") + (probe.tools.length > 12 ? "…" : "") : "tools not listed"}` : `${stateLabel(probe.state)}: ${probe.error ?? ""}`)))
      .when(Boolean(a.before) || Boolean(a.after), (el) => el.child(this.diff(t, a)))
      .when(supported && c.kind === "mcp", (el) => el.child(h_flex().gap(6)
        .child(this.button(t, `probe-${provider}`, "Check", (cx) => this.probeOne(cx, c, provider), { tooltip: "Start/contact the server and list its tools (tokens are never read)" }))
        .when((a.before?.entry?.url || a.after?.entry?.url) != null, (el) => el
          .child(this.button(t, `login-${provider}`, "Sign in", (cx) => this.login(cx, c, provider), { tooltip: `${provider} mcp login ${c.id}` }))
          .child(this.button(t, `logout-${provider}`, "Sign out", (cx) => this.login(cx, c, provider, true))))));
  }

  diff(t, a) {
    const show = (value) => JSON.stringify(value, null, 1).replace(/\n\s*/g, " ");
    const before = a.before ? show(a.before.entry) + (a.before.enabled === false ? "  (off)" : "") : "—";
    const after = a.after ? show(a.after.entry ?? a.after.files) : "—";
    return v_flex().gap(3).text_size(11).font_family(settings().font_family ?? "JetBrains Mono")
      .child(h_flex().gap(6).child(div().w(46).flex_none().text_color(t.dim).child("now")).child(div().flex_1().min_w(0).text_color(t.muted).child(before)))
      .when(a.ops.length > 0, (el) => el.child(h_flex().gap(6).child(div().w(46).flex_none().text_color(t.dim).child("desired")).child(div().flex_1().min_w(0).text_color(t.foreground).child(after))));
  }

  editor(t) {
    return v_flex().size_full().p(16).gap(10)
      .child(h_flex().gap(8).items_center()
        .child(div().flex_1().text_size(14).font_semibold().text_color(t.foreground).child(this.editing.isNew ? `New ${this.tab}` : "Edit component"))
        .child(this.button(t, "am-cancel", "Cancel", (cx) => { this.editing = null; cx.notify(); }))
        .child(this.button(t, "am-save", "Save to registry", (cx) => this.saveEdit(cx), { primary: true })))
      .child(div().text_size(11.5).text_color(t.dim).child(
        "Shared spec + overrides.<claude|codex>. Env/headers: {\"env\": \"NAME\"} reference, {\"value\": \"…\"} for non-secrets, {\"native\": true} keeps an agent's own value. Saving doesn't touch agents until you apply."))
      .child(div().flex_1().min_h(0).rounded(8).border(1).border_color(t.border).bg(t.background).p(6)
        .child(Editor.new(this.editing.state).size_full().text_size(12)));
  }

  profiles(t) {
    const list = this.status?.profiles ?? [];
    const attached = this.scope.kind === "global" ? [] : (this.scope.kind === "worktree"
      ? this.status?.project?.worktrees?.[this.scope.worktree]?.profiles : this.status?.project?.profiles) ?? [];
    return v_flex().id("am-profiles").size_full().overflow_y_scroll().p(8).gap(2)
      .when(list.length === 0, (el) => el.child(div().p(12).text_size(12).text_color(t.dim)
        .child("Profiles bundle component choices (e.g. \"web\", \"data\") and apply between Global and Project. Create one with New.")))
      .children(list.map((p) => {
        const on = attached.includes(p.id);
        const count = Object.keys(p.components ?? {}).length;
        return h_flex().id(`profile-${p.id}`).h(48).px(12).gap(10).items_center().rounded(7).cursor_pointer().hover((s) => s.bg(t.hover))
          .on_click((_e, cx) => { if (this.demo) { this.selected = `profiles/${p.id}`; cx.notify(); } })
          .child(v_flex().flex_1().min_w(0)
            .child(div().text_size(13).text_color(t.foreground).child(p.name || p.id))
            .child(div().truncate().text_size(11.5).text_color(t.dim).child(`${count} component${count === 1 ? "" : "s"}${p.description ? " · " + p.description : ""}`)))
          .child(this.button(t, `profile-edit-${p.id}`, "Edit", (cx) => this.edit(cx, { kind: "profiles", id: p.id })))
          .child(this.switchControl(t, `profile-sw-${p.id}`, on, (cx) => this.attachProfile(cx, p.id, !on), this.scope.kind === "global"));
      }));
  }

  previewPanel(t) {
    const p = this.preview;
    const tracked = p.items.some((i) => i.tracked.length);
    return v_flex().size_full().p(16).gap(10)
      .child(h_flex().gap(8).items_center()
        .child(div().flex_1().text_size(14).font_semibold().text_color(t.foreground).child(p.items.length ? `${p.items.length} change${p.items.length === 1 ? "" : "s"} to apply` : "Nothing to apply"))
        .child(this.button(t, "am-preview-close", "Close", (cx) => { this.preview = null; cx.notify(); }))
        .child(this.button(t, "am-apply", "Apply", (cx) => this.apply(cx), { primary: true, disabled: !p.items.length })))
      .when(tracked, (el) => el.child(h_flex().id("am-tracked").gap(8).items_center().cursor_pointer().on_click((_e, cx) => { this.allowTracked = !this.allowTracked; cx.notify(); })
        .child(div().size(14).rounded(3).border(1).border_color(this.allowTracked ? t.accent : t.input).bg(this.allowTracked ? t.accent : "#00000000"))
        .child(div().text_size(12).text_color(t.working).child("Allow changes to git-tracked files (they will show up in the repository's diff)"))))
      .child(div().text_size(11.5).text_color(t.dim).child("Every change is backed up first. Entries you didn't create are never removed; values of env and headers are hidden."))
      .child(v_flex().id("am-plan").flex_1().min_h(0).overflow_y_scroll().gap(6).children(p.items.map((i, n) => v_flex().id(`plan-${n}`).p(10).gap(4).rounded(8).border(1).border_color(i.conflict || i.status === "error" ? t.blocked + "88" : t.border).bg(t.background)
          .child(h_flex().gap(8).items_center()
            .child(div().flex_1().min_w(0).truncate().text_size(12.5).text_color(t.foreground).child(`${i.ref} → ${AGENTS.find((a) => a[0] === i.provider)[1]}`))
            .child(div().text_size(11).text_color(t.accent).child(i.ops.map((o) => o.op).join(" + ")))
            .child(this.pill(t, i.status)))
          .child(div().text_size(11).text_color(t.dim).child(`${i.target.scope}${i.target.path ? " · " + tilde(i.target.path, this.userHome) : ""}${i.tracked.length ? " · git-tracked" : ""}`))
          .children(i.issues.filter((x) => x.level !== "info").map((x, m) => div().id(`plan-${n}-${m}`).text_size(11).text_color(x.level === "error" ? t.blocked : t.working).child(x.message)))
          .when(Boolean(i.conflict), (el) => el.child(div().text_size(11).text_color(t.blocked).child(`Conflict: ${i.conflict} (skipped)`)))
          .child(this.diff(t, i)))));
  }

  pickerPanel(t) {
    const items = this.candidates();
    const current = this.scope.project;
    return v_flex().size_full().p(16).gap(10)
      .child(h_flex().gap(8).items_center()
        .child(div().flex_1().text_size(14).font_semibold().text_color(t.foreground).child("Choose a project"))
        .child(this.button(t, "am-pick-folder", "Other folder…", (cx) => this.pickOther(cx)))
        .child(this.button(t, "am-pick-close", "Close", (cx) => { this.picking = false; cx.notify(); })))
      .child(div().text_size(11.5).text_color(t.dim).child("Settings belong to a folder (its git repository, or the worktree inside it). A space is listed by where its shown tab's terminal is now."))
      .child(v_flex().id("am-pick-list").flex_1().min_h(0).overflow_y_scroll().gap(2).children(items.map((i, n) => {
        const on = current && (i.cwd === current || i.cwd.startsWith(current + "/"));
        return h_flex().id(`pick-${n}`).flex_none().h(44).px(10).gap(10).items_center().rounded(7).cursor_pointer()
          .when(Boolean(on), (el) => el.bg(t.selected))
          .when(!on, (el) => el.hover((s) => s.bg(t.hover)))
          .on_click((_e, cx) => this.choose(cx, i.cwd, i.space))
          .child(v_flex().flex_1().min_w(0)
            .child(h_flex().gap(6).items_center()
              .child(div().truncate().text_size(13).text_color(t.foreground).child(i.space ?? i.known?.name ?? i.cwd.split("/").pop()))
              .when(Boolean(i.active), (el) => el.child(div().flex_none().text_size(10.5).text_color(t.accent).child("shown")))
              .when(!i.space, (el) => el.child(div().flex_none().text_size(10.5).text_color(t.dim).child("registry"))))
            .child(div().truncate().text_size(11.5).text_color(t.dim).child(tilde(i.cwd, this.userHome))))
          .when(Boolean(i.known?.components), (el) => el.child(div().flex_none().text_size(11).text_color(t.dim).child(`${i.known.components} choices`)));
      })));
  }

  footer(t) {
    const summary = this.status?.summary ?? {};
    const pending = summary.pending ?? 0;
    const problems = (summary.conflict ?? 0) + (summary.error ?? 0);
    return h_flex().flex_none().h(44).px(16).gap(10).items_center().border_t(1).border_color(t.border)
      .child(div().flex_1().min_w(0).truncate().text_size(12).text_color(this.error ? t.blocked : t.muted)
        .child(this.error ?? (this.externalChange ? "Agent configs changed outside Agent Manager; refreshed." :
          `${pending} pending · ${problems} need attention · registry rev ${this.status?.revision ?? "–"}`)))
      .when(Boolean(this.lastOp), (el) => el.child(this.button(t, "am-rollback", "Roll back last apply", (cx) => this.rollback(cx))))
      .child(this.button(t, "am-refresh", "Refresh", (cx) => this.refresh(cx)))
      .child(this.button(t, "am-preview", "Preview changes", (cx) => this.openPreview(cx), { primary: pending > 0 }));
  }

  render(cx) {
    const t = theme();
    const list = this.tab === "profiles" ? [] : this.components();
    const current = list.find((c) => c.ref === this.selected) ?? (this.status?.components ?? []).find((c) => c.ref === this.selected);
    const profile = this.demo && this.tab === "profiles" ? (this.status?.profiles ?? []).find((p) => `profiles/${p.id}` === this.selected) : null;
    const right = this.picking ? this.pickerPanel(t) : this.editing ? this.editor(t) : this.preview ? this.previewPanel(t) : current ? this.detail(t, current) : profile ? v_flex().size_full().p(16).gap(10)
        .child(div().text_size(14).font_semibold().text_color(t.foreground).child(profile.name))
        .child(div().text_size(12).text_color(t.muted).child(profile.description))
        .children(Object.entries(profile.components).map(([ref, state]) => div().text_size(12).text_color(t.foreground).child(`${ref} · ${state}`)))
      : v_flex().size_full().items_center().justify_center().gap(6).text_size(12).text_color(t.dim)
        .child(this.status && !(this.status.components ?? []).length ? "The registry is empty. Import reads your current Claude Code and Codex setup." : "Select a component");
    return v_flex().id("agent-manager").size_full().bg(t.popover).text_color(t.foreground)
      .child(this.header(t))
      .child(this.tabs(t))
      .child(h_flex().flex_1().min_h(0)
        .child(div().w(440).flex_none().h_full().border_r(1).border_color(t.border).relative()
          .child(this.tab === "profiles" ? this.profiles(t) : v_flex().id("am-list").size_full().overflow_y_scroll().p(8).gap(2)
            .children(list.map((c) => this.row(t, c)))
            .when(this.status && list.length === 0, (el) => el.child(div().p(12).text_size(12).text_color(t.dim).child("Nothing here yet."))))
          .child(Scrollbar.vertical(this.tab === "profiles" ? "am-profiles" : "am-list").absolute().inset_0()))
        .child(div().flex_1().min_w(0).h_full().child(right)))
      .child(this.footer(t));
  }
}
