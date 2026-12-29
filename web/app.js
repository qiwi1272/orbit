// Orbit workspace · same-origin daemon client
import {createBoardFilter, createPromptHistory, createLanStatusPanel} from "/static/board_tools.js";
import {createActivityPulse, createShortcutManager, createSnapshotDialog} from "/static/deck_ux.js";
import {createHealthBar, createBatchModal, createDoctorModal, createWorktreePruneBar} from "/static/workspace_ops.js";
import {createCodexProfileSelect} from "/static/fleet_ui.js";
import {createHostSwitcher, formatHostBadge} from "/static/host_switcher.js";
import {createTabbedPanel, createOpsHub} from "/static/ops_hub.js";
import {createTerminalLinkProvider} from "/static/term_links.js";

const $ = (selector, root = document) => root.querySelector(selector);
const loadedCss = new Set();
function ensureCss(href) {
  if (!href || loadedCss.has(href)) return;
  loadedCss.add(href);
  if (typeof document.head?.append !== "function") return;
  if (document.querySelector(`link[href="${href}"]`)) return;
  const link = document.createElement("link");
  link.rel = "stylesheet";
  link.href = href;
  document.head.append(link);
}
const lazyMods = new Map();
function loadFeature(name, jsHref, cssHref) {
  ensureCss(cssHref);
  if (!lazyMods.has(name)) {
    const p = import(jsHref).catch(err => {
      lazyMods.delete(name);
      throw err;
    });
    lazyMods.set(name, p);
  }
  return lazyMods.get(name);
}
const template = id => $(id).content.firstElementChild.cloneNode(true);
const find = (items, id) => items.find(item => item.id === id);
const terminalState = state => ["exited", "error"].includes(state);
const deletableState = state => ["exited", "error", "idle"].includes(state);
const label = s => s.title || `${s.harness} #${s.id}`;
const time = seconds => new Date(seconds * 1000).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"});
const harnesses = ["agy", "codex", "shell"];
const modal = $("#modal"), pair = $("#pair"), finder = $("#finder");
const stage = $("#stage"), context = $("#context");
const streams = new Map();
let projects = [], sessions = [], groups = [], accounts = [], codexProfiles = [];
let effectiveSettings = {};
let project, session, group, view = "one", board;
let health, me, generation = 0, refreshingGeneration = null, socketReadOnly = false;
let layoutKey, catalogKey, activeDeck = null, activeGridProject = null, showArchived = false;
let pollTick = 0, lastOpsTab = "fleet", lastRepoTab = "worktrees";
const activityPulse = createActivityPulse();
const hostSwitcher = createHostSwitcher({
  request, node, icon, button,
  onSelectHost: () => {
    generation++;
    pollTick = 0;
    socketReadOnly = false;
    me = project = session = group = board = layoutKey = catalogKey = null;
    projects = sessions = groups = accounts = codexProfiles = [];
    effectiveSettings = {};
    closeStreams();
    modal.close();
    finder.close();
    notice("");
    refresh();
  },
});
$("#toolbar").insertBefore(hostSwitcher.element, $("#search-all"));
const writable = () => me?.role === "controller";

function node(tag, cls, text) {
  const el = document.createElement(tag);
  if (cls) el.className = cls;
  if (text != null) el.textContent = text;
  return el;
}

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS(svg.namespaceURI, "use");
  use.setAttribute("href", "#" + name);
  svg.setAttribute("aria-hidden", true);
  svg.append(use);
  return svg;
}

function button(text, action, cls, symbol, write = false) {
  const el = node("button", cls, text);
  el.type = "button";
  if (symbol) el.prepend(icon(symbol));
  if (write) {
    el.dataset.write = "";
    el.disabled = !writable();
  }
  el.onclick = action;
  return el;
}

function notice(message) {
  $("#notice span").textContent = message;
  $("#notice").hidden = !message;
}
$("#notice button").onclick = () => notice("");

function applyRole(role) {
  me.role = role;
  $("#observer").hidden = role !== "observer";
  document.querySelectorAll("[data-write]").forEach(el => el.disabled = !writable());
  if (!writable() && modal.querySelector("form")) modal.close();
  for (const stream of streams.values()) stream.permissions();
  board?.permissions();
  const lan = health.bind_mode === "lan" || !me.loopback;
  const host = lan ? "LAN" : "Local";
  const text = hostSwitcher.isActive()
    ? formatHostBadge({name: hostSwitcher.currentHost(), role, reachable: true, daemonId: hostSwitcher.expectedDaemonId()})
    : (writable() ? host : host + " · Observer");
  $("#host").replaceChildren(icon(lan ? "network" : "monitor"), node("span", "", text));
  $("#host").title = (hostSwitcher.isActive() ? hostSwitcher.currentHost() : host) + " · " + role;
}

function lock() {
  generation++;
  socketReadOnly = false;
  showArchived = false;
  me = project = session = group = board = layoutKey = catalogKey = null;
  projects = sessions = groups = accounts = codexProfiles = [];
  effectiveSettings = {};
  closeStreams();
  modal.close();
  finder.close();
  for (const id of ["#projects", "#results", "#content", "#context", "#stage"]) $(id).replaceChildren();
  $("#observer").hidden = true;
  $("#connection").className = "";
  $("#connection").textContent = "Pairing required";
  $("input", finder).value = "";
  $(".error", pair).textContent = "";
  $("#account span").textContent = "Accounts";
  $("#account b").textContent = $("#account").title = "";
  $("#host").replaceChildren(icon("network"), node("span", "", "Pair"));
  $("#switch").disabled = $("#search-all").disabled = $("#ops-hub").disabled = $("#account").disabled = $("#host").disabled = $("#new-project").disabled = true;
  document.title = "Orbit";
  notice("");
  if (!pair.open) pair.showModal();
}

async function request(path, data, method = data ? "POST" : "GET") {
  const epoch = generation;
  const isWorkspaceRoute = path.startsWith("/workspace/");
  const target = isWorkspaceRoute ? path : hostSwitcher.apiPrefix() + path;
  const auth = path === "/api/auth/pair" || path === "/api/auth/logout";
  if (method !== "GET" && !auth && !isWorkspaceRoute && !writable()) throw Error("Read-only access");
  const options = {method, credentials: "same-origin", cache: "no-store", redirect: "error"};
  const headers = {};
  if (data) headers["Content-Type"] = "application/json; charset=utf-8";
  const expected = !isWorkspaceRoute && hostSwitcher.expectedDaemonId();
  if (expected) headers["X-Orbit-Expected-Daemon-Id"] = expected;
  if (Object.keys(headers).length) options.headers = headers;
  if (data) options.body = JSON.stringify(data);
  const response = await fetch(target, options);
  const result = response.status === 204 ? null : await response.json().catch(() => null);
  if (epoch !== generation) throw Error("Session changed");
  if (!isWorkspaceRoute && (
    (response.status === 409 && result?.error?.code === "daemon_mismatch") ||
    (response.status === 502 && result?.error?.code === "host_offline")
  )) {
    hostSwitcher.setMismatch(result);
    throw Error(result?.error?.message || `Orbit returned HTTP ${response.status}`);
  }
  if (response.status === 401 && path !== "/api/auth/pair") lock();
  if (!response.ok) {
    if (response.status === 403 && !auth && !isWorkspaceRoute) refresh();
    throw Error(response.status === 429 ? "Too many attempts. Try again in a minute." :
      result?.error?.message || `Orbit returned HTTP ${response.status}`);
  }
  return result;
}

pair.oncancel = event => event.preventDefault();
$("form", pair).onsubmit = async event => {
  event.preventDefault();
  const input = $("input", pair), submit = $("button", pair);
  const token = input.value.trim();
  input.value = "";
  $(".error", pair).textContent = "";
  submit.disabled = true;
  try {
    await request("/api/auth/pair", {token});
    pair.close();
    await refresh();
  } catch (error) {
    $(".error", pair).textContent = error.message;
    input.focus();
  } finally {
    submit.disabled = false;
  }
};

async function refresh({forceAccounts = false} = {}) {
  const epoch = generation;
  if (refreshingGeneration === epoch || pair.open) return;
  refreshingGeneration = epoch;
  try {
    health = await request("/api/health");
    const identity = await request("/api/auth/me");
    if (!identity.authenticated) return lock();
    // A catalog poll must never undo a read-only socket's permission downgrade.
    if (socketReadOnly) identity.role = "observer";
    if (!me || $("#connection").className === "error") {
      loadEffectiveSettings();
      loadCodexProfiles();
    }
    const roleChanged = me?.role !== identity.role;
    me = identity;
    if (roleChanged) applyRole(me.role);
    const fetchAccounts = forceAccounts || pollTick === 0 || pollTick % 5 === 0;
    const [p, s, g, a] = await Promise.all([
      request("/api/projects?include_archived=1"),
      request("/api/sessions"),
      request("/api/groups"),
      fetchAccounts ? request("/api/accounts") : Promise.resolve(null),
    ]);
    if (epoch !== generation) return;
    pollTick++;
    $("#connection").textContent = `Connected · v${health.version}`;
    $("#connection").className = "online";
    $("#switch").disabled = $("#search-all").disabled = $("#ops-hub").disabled = $("#account").disabled = $("#host").disabled = false;
    if (a) accounts = a.accounts;
    const key = JSON.stringify([p.projects, s.sessions, g.groups, me.role]);
    if (key !== catalogKey) {
      const initial = !catalogKey;
      catalogKey = key;
      projects = p.projects;
      sessions = s.sessions;
      groups = g.groups;
      project = find(projects, project?.id) || projects.find(item => !item.archived) || projects[0];
      session = find(sessions, session?.id);
      group = find(groups, group?.id);
      if (initial) view = !chats().length && projectGroups().length ? "split" : "one";
      render();
    } else {
      renderAccount();
      board?.update();
    }
  } catch (error) {
    if (epoch !== generation) return;
    $("#connection").className = "error";
    $("#connection").textContent = "Disconnected · Retrying";
    if (!catalogKey) stage.replaceChildren(node("div", "empty", "Waiting for orbitd… " + error.message));
  } finally {
    if (refreshingGeneration === epoch) refreshingGeneration = null;
  }
}
$("#refresh-button").onclick = () => refresh({forceAccounts: true});
window.addEventListener("online", refresh);
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
setInterval(() => { if (!document.hidden) refresh(); }, 6000);

// Account data is read-only. A recent report is not proof of an active login.
function quotas(account) {
  try {
    const rows = JSON.parse(account.quota_json || "[]");
    return rows.filter(row => Array.isArray(row) && typeof row[0] === "string" && typeof row[1] === "string" && row[1]);
  } catch {
    return [];
  }
}
function remaining([, left, reset]) {
  return reset && reset * 1000 <= Date.now() ? "Stale" : left;
}
function renderAccount() {
  const linked = find(accounts, session?.account_id);
  const account = linked || accounts.filter(a => a.last_seen).sort((a, b) => b.last_seen - a.last_seen)[0];
  const rows = account ? quotas(account) : [];
  const title = account?.label || account?.email;
  $("#account span").textContent = title ? (linked ? title : "Last seen · " + title) : "Accounts";
  const bucket = rows.find(([name]) => name.endsWith("-5h")) || rows[0];
  $("#account b").textContent = bucket ? remaining(bucket) + (bucket[0].endsWith("-5h") ? " · 5h" : "") :
    account ? "No quota" : accounts.length;
  $("#account").title = [title, ...rows.map(row => row[0] + " · " + remaining(row))].filter(Boolean).join("\n") || "Accounts and quota";
}

// Forgejo, Git remotes and LAN share the same modal. A save can finish after it changes.
let activeServicePanel = null;
function show(title, ...children) {
  activeServicePanel = null;
  modal.classList.remove("wide");
  $("#modal-title").textContent = title;
  $("#content").replaceChildren(...children);
  modal.showModal();
}
function showPanel(title, element) {
  activeServicePanel = null;
  modal.classList.add("wide");
  $("#modal-title").textContent = title;
  $("#content").replaceChildren(element);
  modal.showModal();
}
function showServicePanel(title, panel) {
  showPanel(title, panel.element);
  activeServicePanel = {panel, ready: panel.refresh()};
}
function trackServicePanel(panel) {
  const tracked = {
    panel,
    ready: Promise.resolve(),
  };
  const origRefresh = panel.refresh?.bind(panel);
  if (origRefresh) {
    panel.refresh = (...args) => {
      const p = Promise.resolve(origRefresh(...args));
      tracked.ready = p;
      return p;
    };
  }
  activeServicePanel = tracked;
  return panel;
}
async function openFiles(p, worktree = "", relPath = "", options = {}) {
  if (!p) return;
  showPanel("Files · " + p.name, node("p", "tabbed-panel-loading", "Loading…"));
  try {
    const mod = await loadFeature("files_ui", "/static/files_ui.js", "/static/files_ui.css");
    const panel = mod.createFilesPanel({
      request, node, icon, button, project: p, initialWorktree: worktree,
      apiPrefix: () => hostSwitcher.apiPrefix(),
    });
    showPanel("Files · " + p.name, panel.element);
    if (relPath) await panel.openPath(relPath, worktree, options);
    else await panel.refresh();
  } catch (err) {
    showPanel("Files · " + p.name, node("p", "error", err.message || "Could not load Files."));
  }
}
function openRepo(p, initialTab = lastRepoTab) {
  if (!p) return;
  showPanel("Repository · " + p.name, node("div"));
  const hub = createTabbedPanel({
    node, icon, ariaLabel: "Repository", initialTab,
    onTabChange: id => {
      lastRepoTab = id;
      if (id !== "git") activeServicePanel = null;
    },
    tabs: [
      {
        id: "worktrees", label: "Worktrees", icon: "folder",
        load: async () => {
          const mod = await loadFeature("panels", "/static/panels.js", "/static/panels.css");
          const panel = mod.createWorktreesPanel({
            request, node, icon, button, project: p, writable, onNotice: notice,
            onOpenFiles: (proj, wtName) => openFiles(proj, wtName),
          });
          const pruneBar = createWorktreePruneBar({
            request, node, icon, button, projectId: p.id, writable, onPruned: () => panel.refresh(),
          });
          const wrap = node("div", "worktrees-wrap");
          wrap.append(pruneBar.element, panel.element);
          return {element: wrap, refresh: () => panel.refresh()};
        },
      },
      {
        id: "git", label: "Git remotes", icon: "network",
        load: async () => {
          const mod = await loadFeature("panels", "/static/panels.js", "/static/panels.css");
          return trackServicePanel(mod.createGitRemotesPanel({request, node, icon, button, project: p}));
        },
      },
    ],
  });
  $("#content").replaceChildren(hub.element);
  return hub;
}
function openGitRemotes(p) {
  return openRepo(p, "git");
}
function openWorktrees(p) {
  return openRepo(p, "worktrees");
}
function openBatch(g) {
  if (!g) return;
  const dialog = createBatchModal({
    request, node, icon, button, group: g, writable, onComplete: () => { board?.update(); refresh(); },
  });
  showPanel("Batch · " + g.name, dialog.element);
}
async function openTimeline(g) {
  if (!g) return;
  showPanel("Timeline · " + g.name, node("p", "tabbed-panel-loading", "Loading…"));
  try {
    const mod = await loadFeature("search_ui", "/static/search_ui.js", "/static/search_ui.css");
    const panel = mod.createTimelineView({request, node, icon, button});
    showPanel("Timeline · " + g.name, panel.element);
    panel.load(g.id);
  } catch (err) {
    showPanel("Timeline · " + g.name, node("p", "error", err.message || "Could not load Timeline."));
  }
}
async function openLog(s) {
  if (!s) return;
  showPanel("Log · " + label(s), node("p", "tabbed-panel-loading", "Loading…"));
  try {
    const mod = await loadFeature("search_ui", "/static/search_ui.js", "/static/search_ui.css");
    const dialog = mod.createLogExportDialog({request, node, icon, button});
    showPanel("Log · " + label(s), dialog.element);
    dialog.load(s.id, label(s));
  } catch (err) {
    showPanel("Log · " + label(s), node("p", "error", err.message || "Could not load Log."));
  }
}
function openSnapshot(g) {
  if (!g) return;
  const dialog = createSnapshotDialog({request, node, icon, button});
  showPanel("Snapshot · " + g.name, dialog.element);
  dialog.load(g.id);
}
function openOpsHub(initialTab = lastOpsTab) {
  showPanel("Operations", node("div"));
  const hub = createOpsHub({
    node, icon, initialTab,
    onTabChange: id => {
      lastOpsTab = id;
      if (id !== "lan" && id !== "forge") activeServicePanel = null;
    },
    tabs: [
      {
        id: "fleet", label: "Fleet", icon: "network",
        load: async () => {
          const mod = await loadFeature("fleet_ui", "/static/fleet_ui.js", "/static/fleet_ui.css");
          const fleet = mod.createFleetPanel({request, node, icon, button});
          const shared = mod.createSharedServerPanel({request, node, icon, button, writable, onNotice: notice});
          const stack = node("div", "fleet-modal-stack");
          stack.append(fleet.element, shared.element);
          return {
            element: stack,
            refresh: () => Promise.all([fleet.refresh(), shared.refresh(), loadCodexProfiles()]),
          };
        },
      },
      {
        id: "lan", label: "LAN", icon: "monitor",
        load: async () => trackServicePanel(createLanStatusPanel({request, node, icon, button})),
      },
      {
        id: "forge", label: "Forge", icon: "network",
        load: async () => {
          const mod = await loadFeature("panels", "/static/panels.js", "/static/panels.css");
          return trackServicePanel(mod.createForgejoPanel({request, node, icon, button}));
        },
      },
      {
        id: "doctor", label: "Doctor", icon: "board",
        load: async () => createDoctorModal({request, node, icon, button}),
      },
      {
        id: "backup", label: "Backup", icon: "collect",
        load: async () => {
          const mod = await loadFeature("portable_ui", "/static/portable_ui.js", "/static/portable_ui.css");
          return mod.createPortableModal({
            request, node, icon, button, writable,
            onImported: () => { catalogKey = null; refresh({forceAccounts: true}); },
          });
        },
      },
    ],
  });
  $("#content").replaceChildren(hub.element);
  return hub;
}
$("#modal button").onclick = () => modal.close();
$("#ops-hub").onclick = () => openOpsHub();
$("#search-all").onclick = async () => {
  showPanel("Search workspace", node("p", "tabbed-panel-loading", "Loading…"));
  try {
    const mod = await loadFeature("search_ui", "/static/search_ui.js", "/static/search_ui.css");
    const panel = mod.createSearchModal({
      request, node, icon, button,
      onSelectProject: item => {
        const target = find(projects, item.id);
        if (target) { modal.close(); selectProject(target); }
      },
      onSelectGroup: item => {
        const target = find(groups, item.id);
        if (target) { modal.close(); selectGroup(target); }
      },
      onSelectSession: item => {
        const target = find(sessions, item.id);
        if (target) { modal.close(); selectChat(target); }
      },
    });
    showPanel("Search workspace", panel.element);
    panel.focus();
  } catch (err) {
    showPanel("Search workspace", node("p", "error", err.message || "Could not load Search."));
  }
};
$("#account").onclick = () => {
  const list = node("div", "accounts");
  if (!accounts.length) list.append(node("p", "", "No accounts reported by orbitd."));
  for (const a of accounts) {
    const item = node("section");
    item.append(node("strong", "", a.label || a.email),
      node("span", "accent", a.id === session?.account_id ? "Selected session" : a.tier));
    const rows = quotas(a);
    for (const row of rows) item.append(node("span", "", row[0]), node("b", "", remaining(row)));
    item.append(node("small", "", a.quota_at ? "Reported " + new Date(a.quota_at * 1000).toLocaleString() : "No quota report"));
    list.append(item);
  }
  show("Accounts & quota remaining", list);
  refresh({forceAccounts: true});
};
async function loadEffectiveSettings() {
  const previous = effectiveSettings;
  try {
    const result = await request("/api/settings");
    // A late initial read must not undo a save or a host switch.
    if (effectiveSettings === previous) effectiveSettings = result?.effective ?? previous;
  } catch {
    // Older daemons do not expose settings.
  }
}
async function loadCodexProfiles() {
  try {
    const summary = await request("/api/shared-servers");
    if (Array.isArray(summary?.profiles)) codexProfiles = summary.profiles;
  } catch {
    // Profiles stay optional when the endpoint is unavailable.
  }
}
async function openSettingsRemotes() {
  showPanel("Settings & Remotes", node("p", "tabbed-panel-loading", "Loading…"));
  try {
    const [settingsMod, portableMod] = await Promise.all([
      loadFeature("settings_ui", "/static/settings_ui.js", "/static/settings_ui.css"),
      loadFeature("portable_ui", "/static/portable_ui.js", "/static/portable_ui.css"),
    ]);
    const settingsPanel = settingsMod.createSettingsPanel({
      request, node, icon, button, writable,
      onSaved: async result => {
        effectiveSettings = result?.effective ?? effectiveSettings;
        loadCodexProfiles();
        const active = activeServicePanel;
        if (!active || !modal.open) return;
        // These panels ignore refresh requests while their initial read is pending.
        await active.ready;
        if (modal.open && active === activeServicePanel) active.panel?.refresh?.();
      },
    });
    const remotesPanel = portableMod.createRemotesPanel({request, node, icon, button, writable});
    const stack = node("div", "fleet-modal-stack");
    stack.append(settingsPanel.element, remotesPanel.element);
    showPanel("Settings & Remotes", stack);
    settingsPanel.refresh();
    remotesPanel.refresh();
  } catch (err) {
    showPanel("Settings & Remotes", node("p", "error", err.message || "Could not load Settings."));
  }
}
$("#host").onclick = () => {
  const info = node("p", "", `${location.host} · ${health.bind_mode} · ${me.role}`);
  const feedback = node("p", "muted", "");
  const settingsBtn = button("Settings & Remotes", openSettingsRemotes, "", "network");
  const actions = [settingsBtn];
  if (writable() && me.loopback && health.auth_required) {
    const revoke = button("Revoke all browser sessions", async () => {
      revoke.disabled = true;
      feedback.className = "muted";
      feedback.textContent = "Revoking browser sessions…";
      try {
        const res = await request("/api/auth/revoke-all", {});
        feedback.textContent = `Revoked ${res.revoked_sessions} browser session(s), closed ${res.closed_websockets} WebSocket(s).`;
      } catch (error) {
        feedback.className = "error";
        feedback.textContent = error.message;
      } finally {
        revoke.disabled = !writable();
      }
    }, "stop", "stop", true);
    actions.push(revoke);
  }
  if (health.auth_required || !me.loopback) {
    actions.push(button("Sign out", async () => {
      try {
        await request("/api/auth/logout", {});
        lock();
      } catch (error) {
        feedback.className = "error";
        feedback.textContent = error.message;
      }
    }));
  }
  const row = node("div", "host-actions");
  row.append(...actions);
  show("Orbit " + health.version, info, row, feedback);
};

// Project, chat and group creation
function field(title, control) {
  const el = node("label", "", title);
  el.append(control);
  return el;
}
function input(placeholder, limit = 120) {
  const el = node("input");
  Object.assign(el, {placeholder, maxLength: limit, required: true, autocomplete: "off"});
  return el;
}
function actionDialog(title, fields, action, handler) {
  if (!writable()) return;
  const form = node("form"), error = node("p", "error");
  const submit = node("button", "primary", action);
  submit.dataset.write = "";
  form.append(...fields, error, submit);
  let pending = false;
  form.onsubmit = async event => {
    event.preventDefault();
    if (pending || !writable()) return;
    pending = submit.disabled = true;
    error.textContent = "";
    try {
      await handler();
      if (form.isConnected) modal.close();
    } catch (err) {
      if (form.isConnected && modal.open) error.textContent = err.message;
      else if (me) notice(err.message);
    } finally {
      pending = submit.disabled = false;
    }
  };
  show(title, form);
  ($("input, select", form) || submit).focus();
}

function chooseHarness(defaultHarness, choices) {
  const select = node("select");
  for (const h of choices) select.add(new Option(h, h));
  select.value = choices.includes(defaultHarness) ? defaultHarness : choices[0];
  return select;
}

// A poll may have already included this row before the mutation reply arrived.
function remember(list, row) {
  const existing = find(list, row.id);
  if (existing) return Object.assign(existing, row);
  list.unshift(row);
  return row;
}

function newProject() {
  const name = input("Project name"), path = input("/absolute/path/on/host", 1024);
  const harness = chooseHarness(effectiveSettings.default_harness, harnesses);
  actionDialog("New project", [field("Name", name), field("Root directory", path), field("Default harness", harness)],
    "Create project", async () => {
      const result = await request("/api/projects", {name: name.value.trim(), root_path: path.value.trim(),
        default_harness: harness.value, notes: ""});
      selectProject(remember(projects, result.project));
      closeRail();
      refresh();
    });
}
$("#new-project").onclick = newProject;

function chooseEffort(harnessSelect) {
  const select = node("select");
  select.title = "Default keeps Codex's shared background server (~3x lower RAM).";
  for (const e of ["", "low", "medium", "high", "xhigh", "max", "ultra"]) {
    select.add(new Option(e || "Default", e));
  }
  const sync = () => {
    const ultra = select.options[select.options.length - 1];
    ultra.disabled = harnessSelect.value === "agy";
    if (ultra.disabled && select.value === "ultra") select.value = "";
  };
  harnessSelect.addEventListener("change", sync);
  sync();
  return select;
}

function chooseCodexProfile(harnessSelect) {
  const select = createCodexProfileSelect({node, profiles: codexProfiles});
  const sync = () => {
    select.disabled = harnessSelect.value !== "codex";
    const profile = effectiveSettings.default_codex_profile;
    if (select.disabled) select.value = "";
    else if (profile && [...select.options].some(option => option.value === profile)) select.value = profile;
  };
  harnessSelect.addEventListener("change", sync);
  sync();
  return select;
}

async function spawn(p, harness, role = "standalone", g = null, title = "", effort = "", profile = "") {
  const body = {
    project_id: p.id, group_id: g?.id ?? null, role, harness, mode: "pty", title
  };
  if (effort) body.effort = effort;
  if (profile && harness === "codex") body.profile = profile;
  const result = await request("/api/sessions", body);
  return remember(sessions, result.session);
}
function launchButtons(p) {
  return harnesses.map(h => button(h, async event => {
    const el = event.currentTarget;
    el.disabled = true;
    try {
      selectChat(await spawn(p, h));
      refresh();
    } catch (error) {
      el.disabled = !writable();
      if (me) notice(error.message);
    }
  }, "", "plus", true));
}

async function linkCoordinator(g, s) {
  const {group: updated} = await request(`/api/groups/${g.id}`, {coordinator_session_id: s.id}, "PATCH");
  selectGroup(remember(groups, updated));
  refresh();
}
function newGroup(p) {
  const name = input("Group name"), harness = chooseHarness(p.default_harness, ["agy", "codex"]);
  const effort = chooseEffort(harness), profile = chooseCodexProfile(harness);
  const wt = node("input");
  wt.type = "checkbox";
  actionDialog("New group", [
    field("Name", name),
    field("Coordinator", harness),
    field("Effort", effort),
    field("Codex profile", profile),
    field("Isolate workers in Git worktrees", wt)
  ], "Create group", async () => {
    const {group: created} = await request("/api/groups", {project_id: p.id, name: name.value.trim(),
      coordinator_session_id: null, use_worktrees: wt.checked, status: "active"});
    remember(groups, created);
    try {
      const s = await spawn(p, harness.value, "coordinator", created, "Coordinator", effort.value, profile.value);
      await linkCoordinator(created, s);
    } catch (error) {
      // The group already exists. Leave it accessible so retry never creates a duplicate.
      if (!me) return;
      modal.close();
      selectGroup(created);
      notice("Group created. Coordinator setup failed. " + error.message);
      refresh();
    }
  });
}

function addMember(g, role) {
  const p = find(projects, g.project_id);
  const harness = chooseHarness(p.default_harness, ["agy", "codex"]);
  const effort = chooseEffort(harness), profile = chooseCodexProfile(harness);
  const name = input("Optional title", 160);
  name.required = false;
  const title = role === "worker" ? "Add worker" : "Add coordinator";
  actionDialog(title, [field("Harness", harness), field("Effort", effort), field("Codex profile", profile), field("Title", name)], title, async () => {
    const s = await spawn(p, harness.value, role, g, name.value.trim(), effort.value, profile.value);
    if (role === "coordinator") {
      modal.close();
      selectGroup(g);
      await linkCoordinator(g, s);
    } else selectGroup(g);
    refresh();
  });
}

function stopSession(s) {
  actionDialog("Stop session?", [node("p", "", `Send SIGTERM to ${label(s)} (#${s.id}) on the host?`)],
    "Stop session", async () => {
      await request(`/api/sessions/${s.id}/kill`, {signal: "SIGTERM"});
      refresh();
    });
}

function restartSession(s) {
  actionDialog("Restart session?", [
    node("p", "", `Launch a fresh replacement for ${label(s)} (#${s.id}) using its saved directory/worktree?`)
  ], "Restart session", async () => {
    const result = await request(`/api/sessions/${s.id}/restart`, {resume: true});
    const next = remember(sessions, result.session);
    catalogKey = null;
    if (view !== "split") session = next;
    render();
    refresh();
  });
}

function deleteSession(s) {
  actionDialog("Delete session?", [node("p", "", `Remove ${label(s)} (#${s.id}) from Orbit?`)],
    "Delete session", async () => {
      await request(`/api/sessions/${s.id}`, null, "DELETE");
      sessions = sessions.filter(item => item.id !== s.id);
      if (session?.id === s.id) session = null;
      catalogKey = null;
      render();
      refresh();
    });
}

function deleteGroup(g) {
  if (g.status !== "archived") return notice("Archive this group first before deleting.");
  actionDialog("Delete group?", [
    node("p", "", `Permanently remove archived group "${g.name}" (#${g.id}) and its board events? Existing sessions will be detached, not stopped.`)
  ], "Delete group", async () => {
    await request(`/api/groups/${g.id}`, null, "DELETE");
    groups = groups.filter(item => item.id !== g.id);
    for (const s of sessions) {
      if (s.group_id === g.id) {
        s.group_id = null;
        s.role = "standalone";
      }
    }
    if (group?.id === g.id) group = null;
    catalogKey = null;
    render();
    refresh();
  });
}

async function archiveGroup(g, archived, parentProject) {
  try {
    const {group: updated} = await request(`/api/groups/${g.id}`,
      {status: archived ? "archived" : "active"}, "PATCH");
    remember(groups, updated);
    if (archived && group?.id === g.id && !showArchived) group = null;
    catalogKey = null;
    render();
    refresh();
    if (parentProject && modal.open) manageProject(find(projects, parentProject.id) || parentProject);
  } catch (error) {
    if (me) notice(error.message);
  }
}

async function archiveProject(p, archived) {
  try {
    const {project: updated} = await request(`/api/projects/${p.id}`, {archived}, "PATCH");
    remember(projects, updated);
    catalogKey = null;
    render();
    refresh();
    if (modal.open) manageProject(updated);
  } catch (error) {
    if (me) notice(error.message);
  }
}

function deleteProject(p) {
  if (!p.archived) return notice("Archive this project first to enable permanent deletion.");
  actionDialog("Delete project permanently?", [
    node("p", "", `Permanently delete archived project "${p.name}" (#${p.id})? Any remaining sessions, groups, and board events in this project will be removed.`)
  ], "Delete project", async () => {
    await request(`/api/projects/${p.id}`, null, "DELETE");
    projects = projects.filter(item => item.id !== p.id);
    groups = groups.filter(item => item.project_id !== p.id);
    sessions = sessions.filter(item => item.project_id !== p.id);
    if (project?.id === p.id) {
      project = projects.find(item => !item.archived) || projects[0] || null;
      group = null;
      session = null;
    }
    catalogKey = null;
    render();
    refresh();
  });
}

function manageProject(p) {
  const panel = node("div", "manage-panel");

  // Project section
  const projSection = node("section", "manage-section");
  projSection.append(node("h3", "", "Project"));
  const runningCount = sessions.filter(s => s.project_id === p.id && !deletableState(s.state)).length;
  const projRow = node("div", "manage-row");
  const projInfo = node("div", "manage-meta");
  const projTitle = node("div", "manage-title");
  projTitle.append(
    node("strong", "", p.name),
    node("span", p.archived ? "badge-archived" : "badge-active", p.archived ? "Archived" : "Active")
  );
  projInfo.append(
    projTitle,
    node("small", "", `${p.root_path} · ${runningCount} active session${runningCount === 1 ? "" : "s"}`)
  );
  const projActions = node("div", "manage-actions");
  projActions.append(button(
    p.archived ? "Restore project" : "Archive project",
    () => archiveProject(p, !p.archived), "", null, true
  ));
  const delProj = button("Delete permanently", () => deleteProject(p), "danger", "close", true);
  if (!p.archived) {
    delete delProj.dataset.write;
    delProj.disabled = true;
    delProj.title = "Archive this project first to enable permanent deletion.";
  }
  projActions.append(delProj);
  projRow.append(projInfo, projActions);
  projSection.append(projRow);
  panel.append(projSection);

  // Groups section
  const grpSection = node("section", "manage-section");
  const pGroups = groups.filter(g => g.project_id === p.id);
  grpSection.append(node("h3", "", `Groups (${pGroups.length})`));
  if (!pGroups.length) {
    grpSection.append(node("p", "muted", "No groups in this project."));
  } else {
    for (const g of pGroups) {
      const isArchived = g.status === "archived";
      const row = node("div", "manage-row");
      const info = node("div", "manage-meta");
      const heading = node("div", "manage-title");
      heading.append(
        node("strong", "", g.name),
        node("span", isArchived ? "badge-archived" : "badge-active", g.status)
      );
      const count = members(g).length;
      info.append(heading, node("small", "", `#${g.id} · ${count} member${count === 1 ? "" : "s"}`));
      const actions = node("div", "manage-actions");
      actions.append(button(
        isArchived ? "Restore" : "Archive",
        () => archiveGroup(g, !isArchived, p), "", null, true
      ));
      const delGrp = button("Delete", () => deleteGroup(g), "danger", null, true);
      if (!isArchived) {
        delete delGrp.dataset.write;
        delGrp.disabled = true;
        delGrp.title = "Archive this group first before deleting.";
      }
      actions.append(delGrp);
      row.append(info, actions);
      grpSection.append(row);
    }
  }
  panel.append(grpSection);

  // Stopped chats section
  const chatSection = node("section", "manage-section");
  const stopped = sessions.filter(s => s.project_id === p.id && deletableState(s.state));
  chatSection.append(node("h3", "", `Stopped chats (${stopped.length})`));
  if (!stopped.length) {
    chatSection.append(node("p", "muted", "No stopped chats to clean up."));
  } else {
    for (const s of stopped) {
      const row = node("div", "manage-row");
      const info = node("div", "manage-meta");
      info.append(
        node("strong", "", label(s)),
        node("small", "", `${s.harness} · #${s.id} · ${s.state}`)
      );
      const actions = node("div", "manage-actions");
      actions.append(button("Delete", () => deleteSession(s), "danger", null, true));
      row.append(info, actions);
      chatSection.append(row);
    }
  }
  panel.append(chatSection);

  showPanel("Manage · " + p.name, panel);
}

// Navigation and view selection
const MAX_GRID_PANES = 16;
const narrow = matchMedia("(max-width: 820px)");
const projectGroups = () => groups.filter(g => g.project_id === project?.id);
const chats = () => sessions.filter(s => s.project_id === project?.id && !s.group_id);
const members = g => sessions.filter(s => s.group_id === g.id || s.id === g.coordinator_session_id);
const coordinator = g => find(sessions, g.coordinator_session_id) || members(g).find(s => s.role === "coordinator");
const workers = g => members(g).filter(s => s.role === "worker" && s.id !== g.coordinator_session_id)
  .sort((a, b) => a.id - b.id);
const closeRail = () => document.body.classList.remove("show-rail");
document.querySelectorAll(".toggle-rail").forEach(el => {
  el.onclick = () => document.body.classList.toggle(narrow.matches ? "show-rail" : "hide-rail");
});
$("#shade").onclick = closeRail;
narrow.onchange = closeRail;

function selectProject(p) {
  project = p;
  session = group = null;
  view = !chats().length && projectGroups().length ? "split" : "one";
  render();
}
function selectChat(s, nextView = "one") {
  s = find(sessions, s.id);
  if (!s) return notice("This chat is no longer available.");
  project = find(projects, s.project_id);
  group = find(groups, s.group_id);
  session = s;
  view = nextView;
  closeRail();
  render();
  streams.get(s.id)?.focus();
}
function selectGroup(g) {
  g = find(groups, g.id);
  if (!g) return notice("This group is no longer available.");
  project = find(projects, g.project_id);
  group = g;
  view = "split";
  closeRail();
  render();
}
$("#views").onclick = event => {
  const selected = event.target.closest("button");
  if (!selected || !me) return;
  view = selected.dataset.view;
  render();
};

function chatRow(s) {
  const row = button("", () => selectChat(s, view === "grid" ? "grid" : "one"), "chat nav-row");
  const dot = node("i", "dot");
  dot.dataset.session = s.id;
  dot.dataset.state = dot.title = s.state;
  row.title = `${label(s)} · ${s.role} · #${s.id}`;
  row.append(dot, node("span", "truncate", label(s)));
  if (s.title) row.append(node("small", "", s.harness));
  if (view !== "split" && s.id === session?.id) row.setAttribute("aria-current", "true");
  return row;
}

function renderRail() {
  const nav = $("#projects");
  const scroll = nav.scrollTop;
  nav.replaceChildren();
  const visibleProjects = projects.filter(p => showArchived || !p.archived);
  if (!visibleProjects.length) nav.append(node("p", "muted", projects.length ? "All projects are archived" : "No projects yet"));
  for (const p of visibleProjects) {
    const current = p.id === project?.id;
    const row = button("", () => selectProject(p), "project nav-row", "folder");
    row.title = p.root_path;
    row.setAttribute("aria-expanded", String(current));
    row.append(node("span", "truncate", p.name));
    if (p.archived) row.append(node("small", "badge-archived", "archived"));
    row.append(icon("chevron"));
    nav.append(row);
    if (!current) continue;
    const area = node("div", "branch");
    const launch = node("div", "launch");
    launch.append(...launchButtons(p));
    area.append(node("div", "section-title", "Chats"), launch, ...chats().map(chatRow));
    const title = node("div", "section-title", "Groups");
    title.append(button("Group", () => newGroup(p), "", "plus", true));
    area.append(title);
    for (const g of projectGroups().filter(item => showArchived || item.status !== "archived")) {
      const item = button("", () => selectGroup(g), "nav-row group", "group");
      item.title = g.name;
      if (view === "split" && group?.id === g.id) item.setAttribute("aria-current", "true");
      const attached = members(g);
      const lead = coordinator(g);
      item.append(node("span", "truncate", g.name));
      if (g.status === "archived") item.append(node("small", "badge-archived", "archived"));
      else item.append(node("small", "", attached.length));
      const children = node("div", "children");
      if (lead) children.append(chatRow(lead));
      children.append(...attached.filter(s => s !== lead).map(chatRow));
      area.append(item, children);
    }
    nav.append(area);
  }
  const archivedCount = projects.filter(p => p.archived).length +
    groups.filter(g => g.status === "archived").length;
  if (archivedCount > 0) {
    nav.append(button(
      `${showArchived ? "Hide" : "Show"} archived (${archivedCount})`,
      () => { showArchived = !showArchived; render(); },
      "archived-toggle"
    ));
  }
  nav.scrollTop = scroll;
}

function welcome(title, subtitle, ...actions) {
  const el = template("#welcome");
  $("h1", el).textContent = title;
  $("p", el).textContent = subtitle;
  $(".actions", el).append(...actions);
  return el;
}

function gridSessions(all, active) {
  if (!active) return [];
  const priority = s => s.state === "running" ? 0 : terminalState(s.state) ? 2 : 1;
  const others = all.filter(s => s.id !== active.id);
  others.sort((a, b) => priority(a) - priority(b));
  return [active, ...others].slice(0, MAX_GRID_PANES);
}

function render() {
  const all = sessions.filter(s => s.project_id === project?.id);
  if (group?.project_id !== project?.id) group = null;
  if (view === "split") {
    group ||= projectGroups()[0];
    session = group && coordinator(group);
  } else {
    if (session?.project_id !== project?.id) session = null;
    session ||= chats()[0] || all[0];
    group = find(groups, session?.group_id);
  }
  const split = view === "split" && group;
  let visible, title;
  if (view === "grid") {
    visible = gridSessions(all, session);
    const cols = Math.ceil(Math.sqrt(visible.length || 1));
    stage.style.setProperty("--grid-cols", String(cols));
    stage.dataset.panes = String(visible.length);
    title = visible.length ? `Grid (${visible.length})` : "Grid";
  } else {
    visible = split ? [session, ...workers(group)].filter(Boolean) : session ? [session] : [];
    title = split ? group.name : session && label(session);
    stage.style.removeProperty("--grid-cols");
    delete stage.dataset.panes;
  }
  document.title = (title || project?.name) ? `${title || project.name} · Orbit` : "Orbit";
  renderRail();
  renderAccount();
  document.querySelectorAll("[data-view]").forEach(el => el.setAttribute("aria-pressed", String(el.dataset.view === view)));
  context.replaceChildren();
  context.hidden = !project;
  if (project) {
    const path = node("div", "path");
    path.title = project.root_path;
    path.append(icon("folder"), node("span", "truncate", project.name));
    if (title) path.append(node("span", "slash", "/"), node("strong", "truncate", title));
    context.append(path);
    const actions = node("div", "context-actions");
    actions.append(
      button("Files", () => openFiles(project), "", "folder"),
      button("Repo", () => openRepo(project), "", "folder"),
      button("Manage", () => manageProject(project), "", "board")
    );
    if (split) {
      actions.append(button("Worker", () => addMember(group, "worker"), "primary", "plus", true));
    } else if (group) {
      actions.append(button(group.name, () => selectGroup(group), "deck-link", "split"));
    } else if (view !== "split") {
      actions.append(button("Group", () => newGroup(project), "", "plus", true));
    }
    context.append(actions);
  }

  // Keep live panes (including scroll position and draft input) across catalog polls.
  const key = JSON.stringify([view, project?.id, group?.id, group?.coordinator_session_id,
    visible.map(s => [s.id, s.title, s.role, s.harness])]);
  if (layoutKey === key) {
    for (const s of visible) {
      streams.get(s.id)?.update(s, split ? (s === session ? "Coordinator" : "Worker") : undefined);
    }
    board?.update();
    return;
  }
  if (split && activeDeck && activeDeck.deck.isConnected &&
      activeDeck.projectId === project.id && activeDeck.groupId === group.id &&
      activeDeck.coordinatorId === (group.coordinator_session_id ?? null)) {
    const team = workers(group);
    const teamIds = new Set(team.map(w => w.id));
    if (activeDeck.leadId != null && activeDeck.leadId !== session?.id && !teamIds.has(activeDeck.leadId)) {
      const old = streams.get(activeDeck.leadId);
      if (old) {
        old.dispose();
        old.pane.remove();
        streams.delete(activeDeck.leadId);
      }
    }
    if (session) {
      const existing = streams.get(session.id);
      if (existing && activeDeck.primary.contains(existing.pane)) {
        existing.update(session, "Coordinator");
      } else {
        for (const el of [...activeDeck.primary.querySelectorAll(".pane")]) el.remove();
        if (existing) {
          existing.dispose();
          streams.delete(session.id);
        }
        mount(session, activeDeck.primary, "Coordinator");
      }
    } else {
      for (const el of [...activeDeck.primary.querySelectorAll(".pane")]) el.remove();
    }
    activeDeck.leadId = session?.id ?? null;
    for (const id of activeDeck.workerIds) {
      if (!teamIds.has(id)) {
        const old = streams.get(id);
        if (old) {
          old.dispose();
          old.pane.remove();
          streams.delete(id);
        }
      }
    }
    if (team.length) {
      activeDeck.tiles.querySelector(".empty")?.remove();
      for (const w of team) {
        const existing = streams.get(w.id);
        if (existing) {
          existing.update(w, "Worker");
          if (existing.pane.parentNode !== activeDeck.tiles) activeDeck.tiles.append(existing.pane);
        } else {
          mount(w, activeDeck.tiles, "Worker");
        }
      }
      let cursor = activeDeck.tiles.firstElementChild;
      for (const w of team) {
        const pane = streams.get(w.id)?.pane;
        if (pane && pane !== cursor) activeDeck.tiles.insertBefore(pane, cursor);
        else cursor = cursor?.nextElementSibling ?? null;
      }
    } else if (!$(".empty", activeDeck.tiles)) {
      activeDeck.tiles.append(welcome("No workers yet", "Attach an agy or codex chat to this group.",
        button("Add worker", () => addMember(group, "worker"), "", "plus", true)));
    }
    activeDeck.workerIds = team.map(w => w.id);
    board?.setTeam(team);
    board?.update();
    layoutKey = key;
    return;
  }
  if (view === "grid" && project && activeGridProject === project.id &&
      stage.className === "grid" && visible.length > 0 && streams.size > 0) {
    const visibleIds = new Set(visible.map(s => s.id));
    for (const [id, st] of [...streams.entries()]) {
      if (!visibleIds.has(id)) {
        st.dispose();
        st.pane.remove();
        streams.delete(id);
      }
    }
    for (const s of visible) {
      const existing = streams.get(s.id);
      if (existing) existing.update(s);
      else mount(s, stage);
    }
    let cursor = stage.firstElementChild;
    for (const s of visible) {
      const pane = streams.get(s.id)?.pane;
      if (pane && pane !== cursor) stage.insertBefore(pane, cursor);
      else cursor = cursor?.nextElementSibling ?? null;
    }
    layoutKey = key;
    return;
  }
  layoutKey = key;
  board = null;
  closeStreams();
  stage.className = view;
  stage.replaceChildren();
  if (!project) {
    stage.append(welcome("Add your first project", "Choose a directory on the Orbit host to start a chat.",
      button("New project", newProject, "primary", "plus", true)));
  } else if (split) {
    const deck = template("#deck");
    stage.append(deck);
    const primary = $(".primary-pane", deck);
    if (session) mount(session, primary, "Coordinator");
    if (!group.coordinator_session_id) {
      const lead = session, g = group;
      primary.prepend(lead ? button("Link coordinator", () => linkCoordinator(g, lead).catch(e => notice(e.message)), "", "plus", true) :
        button("Add coordinator", () => addMember(g, "coordinator"), "", "plus", true));
    }
    const tiles = $(".workers", deck);
    const team = workers(group);
    for (const s of team) mount(s, tiles, "Worker");
    if (!team.length) tiles.append(welcome("No workers yet", "Attach an agy or codex chat to this group.",
      button("Add worker", () => addMember(group, "worker"), "", "plus", true)));
    activeDeck = {
      projectId: project.id, groupId: group.id,
      coordinatorId: group.coordinator_session_id ?? null, leadId: session?.id ?? null,
      deck, primary, tiles, workerIds: team.map(w => w.id)
    };
    board = createBoard(deck, group, team);
    board.update();
  } else if (view === "split") {
    stage.append(welcome("Create a group", "Connect a coordinator with workers in this project.",
      button("New group", () => newGroup(project), "primary", "plus", true)));
  } else if (session) {
    for (const s of visible) mount(s, stage);
    if (view === "grid") activeGridProject = project.id;
  } else {
    stage.append(welcome("Start a chat", project.root_path, ...launchButtons(project),
      button("Group", () => newGroup(project), "", "plus", true)));
  }
}

function score(query, name) {
  let offset = 0, cost = 0;
  for (const c of query) {
    const next = name.indexOf(c, offset);
    if (next < 0) return Infinity;
    cost += (next - offset) * (offset ? 2 : 1);
    offset = next + 1;
  }
  return cost;
}
const search = $("input", finder);
function results() {
  const query = search.value.toLowerCase().trim();
  const entries = [];
  for (const p of projects) {
    for (const g of groups.filter(g => g.project_id === p.id)) {
      entries.push([g.name, p.name + " · Group", () => selectGroup(g), "group"]);
    }
    for (const s of sessions.filter(s => s.project_id === p.id)) {
      const path = [p.name, find(groups, s.group_id)?.name, s.harness, "#" + s.id].filter(Boolean).join(" · ");
      entries.push([label(s), path, () => selectChat(s), "terminal"]);
    }
  }
  const rows = entries.map(([name, path, action, symbol]) => {
    const rank = score(query, (name + " " + path).toLowerCase());
    return {rank, name, path, action, symbol};
  }).filter(item => Number.isFinite(item.rank)).sort((a, b) => a.rank - b.rank);
  const list = $("#results");
  list.replaceChildren();
  let selected = 0;
  for (const {name, path, action, symbol} of rows) {
    const row = button("", () => { finder.close(); action(); }, "", symbol);
    row.append(node("span", "truncate", name), node("small", "truncate", path));
    list.append(row);
  }
  if (!rows.length) list.append(node("p", "", "No matching chats or groups"));
  else list.firstChild.classList.add("selected");
  search.onkeydown = event => {
    if (event.isComposing || !rows.length) return;
    if (event.key === "Enter") list.children[selected].click();
    if (["ArrowUp", "ArrowDown"].includes(event.key)) {
      event.preventDefault();
      list.children[selected].classList.remove("selected");
      selected = (selected + (event.key === "ArrowUp" ? -1 : 1) + rows.length) % rows.length;
      list.children[selected].classList.add("selected");
      list.children[selected].scrollIntoView({block: "nearest"});
    }
  };
}
search.oninput = results;
$("#switch").onclick = () => {
  search.value = "";
  results();
  finder.showModal();
  search.focus();
};
document.addEventListener("keydown", event => {
  if (event.key === "Escape") closeRail();
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
    event.preventDefault();
    event.stopPropagation();
    if (me && !modal.open && !finder.open) $("#switch").click();
  }
}, true);
const deckShortcuts = createShortcutManager({
  isModalOpen: () => modal.open || finder.open || pair.open,
  isEditable: target => Boolean(target && (target.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(target.tagName))),
  onSelectIndex: index => {
    if (!me || !project) return;
    const pool = view === "split" && group ? [coordinator(group), ...workers(group)].filter(Boolean) :
      sessions.filter(s => s.project_id === project.id);
    const chosen = pool[index];
    if (chosen) selectChat(chosen);
  },
  onFocusComposer: () => {
    const composer = $(".composer textarea");
    if (composer && !composer.disabled) composer.focus();
  },
  onOpenSnapshot: () => {
    if (me && group) openSnapshot(group);
  }
});
deckShortcuts.attach();

// A group has a shared event stream. Keep a bounded visual log and the latest
// handoff per author even when a busy group has more than one page of events.
function createBoard(deck, g, team) {
  const log = $("ol", deck), compose = $(".composer", deck);
  const target = $("select", compose), prompt = $("textarea", compose);
  const feedback = $(".feedback", compose), send = $("button", compose);
  const collect = $(".collect", deck), latest = new Map();
  const snapshotBtn = button("Snapshot", () => openSnapshot(g), "", "board");
  snapshotBtn.title = "Export group handoff snapshot (Alt+S)";
  const batchBtn = button("Batch", () => openBatch(g), "", "send", true);
  batchBtn.title = "Run bounded structured worker batch";
  const timelineBtn = button("Timeline", () => openTimeline(g), "", "group");
  timelineBtn.title = "View chronological group timeline";
  const healthBar = createHealthBar({request, node, icon, button});
  $(".board", deck).insertBefore(healthBar.element, log);
  collect.before(batchBtn, timelineBtn, snapshotBtn);
  let cursor = 0, pending, sending = false;
  function applyFilter() {
    for (const row of log.children) {
      if (row._event) row.hidden = !filter.matches(row._event);
    }
  }
  const filter = createBoardFilter({node, onChange: applyFilter});
  $(".board", deck).insertBefore(filter.element, log);
  const history = createPromptHistory();
  const lead = coordinator(g);
  target.onchange = () => {
    send.textContent = target.value === "board" ? "Post note" : "Send";
    prompt.placeholder = target.value === "board" ? "Post a note to the board…" :
      target.selectedOptions[0] ? "Message " + target.selectedOptions[0].text + "…" : "Message…";
  };
  function setTeam(nextTeam) {
    const previous = target.value;
    target.replaceChildren();
    if (nextTeam.length) target.add(new Option("All workers", "all_workers"));
    for (const s of nextTeam) target.add(new Option(`${label(s)} · #${s.id}`, String(s.id)));
    if (g.coordinator_session_id) target.add(new Option("Coordinator", "coordinator"));
    target.add(new Option("Shared board", "board"));
    if (previous && [...target.options].some(opt => opt.value === previous)) {
      target.value = previous;
    }
    target.onchange();
  }
  setTeam(team);
  function permissions() {
    for (const el of [target, prompt, send]) el.disabled = !writable() || sending;
    collect.disabled = !writable() || !g.coordinator_session_id || lead?.harness === "shell" || sending;
    collect.title = lead?.harness === "shell" ? "Cannot forward board text to a shell" :
      "Review the latest handoffs and summaries before sending";
  }
  function report(message, error = false) {
    feedback.textContent = message;
    feedback.classList.toggle("error", error);
  }

  async function readEvents() {
    while (deck.isConnected) {
      const {events} = await request(`/api/groups/${g.id}/events?after_id=${cursor}&limit=100`);
      if (!deck.isConnected) return;
      const follow = log.scrollHeight - log.scrollTop - log.clientHeight < 30;
      if (events.length && !cursor) log.replaceChildren();
      for (const e of events) {
        cursor = e.id;
        if (["handoff", "summary"].includes(e.kind)) latest.set(e.session_id || e.id + "-group", e);
        const row = node("li");
        row._event = e;
        const author = find(sessions, e.session_id);
        const from = author ? label(author) : e.session_id ? "#" + e.session_id : "";
        row.append(node("time", "", time(e.created_at)), node("b", "", e.kind),
          node("span", "", (from ? from + " · " : "") + e.summary));
        row.hidden = !filter.matches(e);
        log.append(row);
        if (log.childElementCount > 200) log.firstChild.remove();
      }
      if (!cursor) log.replaceChildren(node("li", "muted", "No events yet"));
      if (follow) log.scrollTop = log.scrollHeight;
      if (events.length < 100) return;
    }
  }
  function update() {
    pending ||= readEvents().then(() => {
      healthBar.refresh(g.id);
      return true;
    }).catch(error => {
      report(error.message, true);
      return false;
    }).finally(() => pending = null);
    return pending;
  }

  async function dispatch(destination, text) {
    const {results} = await request(`/api/groups/${g.id}/dispatch`, {
      target: destination, prompt: text, submit: true, kind: "dispatch", sender_session_id: null
    });
    const errors = results.filter(r => r.status !== "delivered");
    const summary = `Delivered to ${results.length - errors.length} of ${results.length}`;
    const detail = errors.map(r => "#" + r.session_id + " " + r.error).join(" · ");
    report(detail ? summary + " · " + detail : summary, errors.length || !results.length);
    update();
    return results.length > errors.length;
  }

  compose.onsubmit = async event => {
    event.preventDefault();
    if (!writable() || sending || !prompt.value.trim()) return;
    sending = true;
    permissions();
    try {
      const sentText = prompt.value;
      if (target.value === "board") {
        await request(`/api/groups/${g.id}/events`, {kind: "board", summary: sentText, session_id: null});
        history.push(sentText);
        report("Posted to board");
        prompt.value = "";
        update();
      } else {
        const destination = /^\d+$/.test(target.value) ? [Number(target.value)] : target.value;
        if (await dispatch(destination, sentText)) {
          history.push(sentText);
          prompt.value = "";
        }
      }
    } catch (error) {
      report(error.message, true);
    } finally {
      sending = false;
      permissions();
      prompt.focus();
    }
  };
  prompt.oninput = () => history.reset();
  prompt.onkeydown = event => {
    if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
      compose.requestSubmit();
      return;
    }
    if (event.isComposing) return;
    if (event.key === "ArrowUp" && prompt.selectionStart === 0 && prompt.selectionEnd === 0) {
      event.preventDefault();
      prompt.value = history.up(prompt.value);
    } else if (event.key === "ArrowDown" &&
        prompt.selectionStart === prompt.value.length && prompt.selectionEnd === prompt.value.length) {
      const next = history.down();
      if (next !== null) {
        event.preventDefault();
        prompt.value = next;
      }
    }
  };
  collect.onclick = async () => {
    if (!await update() || !deck.isConnected || !writable()) return;
    if (!latest.size) return report("No handoffs or summaries on the board yet.");
    const preview = node("textarea");
    preview.rows = 9;
    preview.required = true;
    preview.value = [...latest.values()].sort((a, b) => a.id - b.id).map(e =>
      `[${e.session_id ? "#" + e.session_id : "Group"} · ${e.kind}] ${e.summary}`).join("\n\n");
    actionDialog("Collect handoffs", [field("Review before sending to the coordinator", preview)],
      "Send to coordinator", async () => {
        if (!deck.isConnected) throw Error("Group changed. Reopen the group to review handoffs.");
        if (!await dispatch("coordinator", preview.value)) throw Error(feedback.textContent);
      });
  };
  permissions();
  return {permissions, update, setTeam};
}

// Optional browser bundles. No package manager or external URLs are required.
function loadAsset(url, css = false) {
  return new Promise((resolve, reject) => {
    const el = node(css ? "link" : "script");
    if (css) Object.assign(el, {rel: "stylesheet", href: url});
    else el.src = url;
    el.onload = resolve;
    el.onerror = reject;
    document.head.append(el);
  });
}
async function loadTerminal() {
  try {
    await loadAsset("/vendor/xterm.js");
    await loadAsset("/vendor/xterm.css", true);
    if (!window.FitAddon) {
      await loadAsset("/vendor/addon-fit.js")
        .catch(() => loadAsset("/vendor/xterm-addon-fit.js"))
        .catch(() => loadAsset("/vendor/@xterm/addon-fit/lib/addon-fit.js"));
    }
    return Boolean(window.Terminal && window.FitAddon?.FitAddon);
  } catch {
    return false;
  }
}
const vendor = loadTerminal();
const encoder = new TextEncoder();

function fallback(screen) {
  const pre = node("pre");
  pre.tabIndex = 0;
  const probe = node("span", "probe", "M");
  screen.replaceChildren(pre, probe);
  const decoder = new TextDecoder();
  let escape = "", output = "", cr = false, frame;
  function paint() {
    frame = null;
    const follow = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 28;
    pre.textContent = output;
    if (follow) pre.scrollTop = pre.scrollHeight;
  }
  // Plain text only. Preserve split UTF-8, CRLF and escape sequences across frames.
  function write(bytes) {
    for (const char of decoder.decode(bytes, {stream: true})) {
      if (escape) {
        if (escape === "\x1b") escape = ["[", "]", "P", "_", "^"].includes(char) ? char : "";
        else if (escape === "[") { if (/[@-~]/.test(char)) escape = ""; }
        else if (char === "\x07" || escape === "end" && char === "\\") escape = "";
        else if (char === "\x1b") escape = "end";
      } else if (char === "\x1b") escape = char;
      else if (char === "\r") cr = true;
      else {
        if (cr && char !== "\n") output = output.slice(0, output.lastIndexOf("\n") + 1);
        cr = false;
        if (char === "\b") output = output.slice(0, -1);
        else if (char === "\n" || char === "\t" || char >= " ") output += char;
      }
    }
    output = output.slice(-262144);
    frame ||= requestAnimationFrame(paint);
  }
  return {
    write,
    fit() {
      const char = probe.getBoundingClientRect();
      return [Math.floor(pre.clientWidth / char.width), Math.floor(pre.clientHeight / char.height)];
    },
    dispose() { cancelAnimationFrame(frame); }
  };
}

function xterm(screen, send, targetSession = null) {
  const host = node("div", "term-host");
  screen.replaceChildren(host);
  const term = new window.Terminal({
    disableStdin: true, cursorBlink: true,
    fontFamily: '"JetBrains Mono", "DejaVu Sans Mono", "Liberation Mono", Consolas, monospace',
    fontSize: 14, lineHeight: 1.15, scrollback: 20000,
    scrollSensitivity: 3, fastScrollSensitivity: 8, altClickMovesCursor: false,
    // Suppress xterm's built-in OSC-8 hyperlink opener; only scoped Ctrl/Cmd+Click paths open in Files.
    linkHandler: {activate() {}},
    theme: {background: "#101822", foreground: "#eff5fa", cursor: "#74e3c0", selectionBackground: "#345569"}
  });
  const fit = new window.FitAddon.FitAddon();
  term.loadAddon(fit);
  if (targetSession && typeof term.registerLinkProvider === "function") {
    term.loadAddon(createTerminalLinkProvider({
      getProject: () => find(projects, targetSession.project_id) || null,
      getWorktreePath: () => targetSession.worktree_path || null,
      getWorktreeName: () => targetSession.worktree_path
        ? targetSession.worktree_path.replace(/\/+$/, "").split("/").pop()
        : "",
      onOpenFile: ({path, worktree, line}) => {
        const proj = find(projects, targetSession.project_id) || null;
        if (proj) openFiles(proj, worktree || "", path, {line});
      },
    }));
  }
  term.open(host);
  term.onData(send);
  term.attachCustomKeyEventHandler(e => {
    const key = e.key.toLowerCase();
    if ((e.ctrlKey || e.metaKey) && key === "k") return false;
    if (e.type === "keydown" && e.ctrlKey && e.shiftKey && key === "c" && term.hasSelection()) {
      navigator.clipboard?.writeText(term.getSelection()).catch(() => {});
      return false;
    }
    if (e.type === "keydown" && e.ctrlKey && e.shiftKey && key === "v") return false;
    return true;
  });
  return {
    write: bytes => term.write(bytes),
    focus: () => term.focus(),
    enable: enabled => { term.options.disableStdin = !enabled; },
    fit() {
      fit.fit();
      return [term.cols, term.rows];
    },
    dispose: () => term.dispose()
  };
}

function closeStreams() {
  activeDeck = null;
  activeGridProject = null;
  for (const stream of streams.values()) stream.dispose();
  streams.clear();
}

const ALT_ENTERS = ["\x1b[?1049h", "\x1b[?1047h", "\x1b[?47h"].map(s => encoder.encode(s));

function findBytes(haystack, needle) {
  const nLen = needle.length;
  if (!nLen || nLen > haystack.length) return -1;
  for (let i = 0; i <= haystack.length - nLen; i++) {
    let ok = true;
    for (let j = 0; j < nLen; j++) {
      if (haystack[i + j] !== needle[j]) { ok = false; break; }
    }
    if (ok) return i;
  }
  return -1;
}

function stripLeadingUtf8Continuation(bytes) {
  let start = 0;
  while (start < bytes.length && start < 3 && bytes[start] >= 0x80 && bytes[start] <= 0xbf) start++;
  return start ? bytes.subarray(start) : bytes;
}

function prepareInitialReplay(bytes, harness) {
  const hasAlt = ALT_ENTERS.some(seq => findBytes(bytes, seq) >= 0);
  return {
    chunks: [stripLeadingUtf8Continuation(bytes)],
    autoRepaint: hasAlt && (harness === "agy" || harness === "codex")
  };
}

function mount(s, container, role) {
  const pane = template("#pane");
  const screen = $(".screen", pane), line = $(".line", pane), input = $("input", pane);
  const status = $(".state", pane), repaintBtn = $(".repaint", pane), stop = $(".stop", pane), expand = $(".expand", pane);
  const logBtn = button("", () => openLog(s), "icon log-export", "board");
  logBtn.setAttribute("aria-label", "Export log");
  logBtn.title = "Export redacted session log";
  const restartBtn = button("", () => restartSession(s), "icon restart", "refresh", true);
  restartBtn.setAttribute("aria-label", "Restart session");
  restartBtn.title = "Restart session";
  const del = button("×", () => deleteSession(s), "icon delete-session", null, true);
  del.setAttribute("aria-label", "Delete session");
  del.title = "Delete session";
  const tag = $(".pane-role", pane);
  const pulseDot = node("span", "activity-dot");
  activityPulse.applyBadge(pulseDot, activityPulse.status(s.id));
  $("header", pane).insertBefore(pulseDot, status);
  let pulseSeq = 0;
  function applyHeader() {
    tag.textContent = role || s.harness;
    tag.hidden = !role && !s.title;
    $("strong", pane).textContent = (role && s.title ? s.harness + " · " : "") + label(s);
    $("header", pane).title = `${label(s)} · ${s.harness} #${s.id}`;
    input.setAttribute("aria-label", "Input for " + label(s));
  }
  applyHeader();
  stop.onclick = () => stopSession(s);
  expand.onclick = () => selectChat(s);
  $("header", pane).insertBefore(logBtn, repaintBtn);
  $("header", pane).insertBefore(restartBtn, stop);
  $("header", pane).insertBefore(del, expand);
  container.append(pane);

  let socket, terminal, timer, repaintTimer, frame, lastSize, socketRole;
  let disposed = false, retry = 1000, focusRequested = false;
  let firstBinary = true, autoRepaintPending = false;
  const canSend = () => writable() && socketRole === "controller" &&
    socket?.readyState === WebSocket.OPEN && !terminalState(s.state);
  function permissions() {
    repaintBtn.disabled = !canSend();
    restartBtn.hidden = !terminalState(s.state);
    restartBtn.disabled = !writable() || !terminalState(s.state);
    stop.disabled = !writable() || terminalState(s.state);
    del.hidden = !deletableState(s.state);
    del.disabled = !writable() || !deletableState(s.state);
    terminal?.enable?.(canSend());
    for (const el of line.elements) el.disabled = !canSend();
    input.placeholder = !writable() ? "Read-only" : terminalState(s.state) ? "Session ended" :
      canSend() ? "Send input…" : "Connecting…";
    if (focusRequested && canSend()) {
      focusRequested = false;
      if (line.hidden) terminal.focus();
      else input.focus();
    }
  }
  function state(value) {
    const wasDeletable = deletableState(s.state);
    s.state = value;
    const current = find(sessions, s.id);
    if (current) current.state = value;
    const dot = $(`[data-session="${s.id}"]`);
    if (dot) dot.dataset.state = dot.title = value;
    status.dataset.state = value;
    status.textContent = value === "exited" ? "done" : value;
    permissions();
    if (deletableState(value) !== wasDeletable) renderRail();
  }
  function send(text) {
    if (!canSend()) return false;
    socket.send(encoder.encode(text));
    return true;
  }
  line.onsubmit = event => {
    event.preventDefault();
    if (send(input.value + "\r")) input.value = "";
  };
  $("button", line).onclick = () => send("\x03");
  function resize() {
    cancelAnimationFrame(frame);
    frame = requestAnimationFrame(() => {
      if (!terminal || !screen.clientWidth || !screen.clientHeight) return;
      let width, height;
      try {
        [width, height] = terminal.fit();
      } catch {
        return;
      }
      if (!Number.isFinite(width) || !Number.isFinite(height) || width <= 0 || height <= 0) return;
      const cols = Math.max(20, Math.min(500, width)), rows = Math.max(5, Math.min(200, height));
      const size = JSON.stringify({type: "resize", cols, rows});
      if (canSend() && size !== lastSize) {
        socket.send(size);
        lastSize = size;
      }
    });
  }
  function forceRepaint() {
    if (!canSend() || !terminal || !screen.clientWidth || !screen.clientHeight) return;
    let width, height;
    try {
      [width, height] = terminal.fit();
    } catch {
      return;
    }
    if (!Number.isFinite(width) || !Number.isFinite(height) || width <= 0 || height <= 0) return;
    const cols = Math.max(20, Math.min(500, width)), rows = Math.max(5, Math.min(200, height));
    const nudge = cols > 20 ? cols - 1 : cols + 1;
    const finalSize = JSON.stringify({type: "resize", cols, rows});
    clearTimeout(repaintTimer);
    socket.send(JSON.stringify({type: "resize", cols: nudge, rows}));
    lastSize = finalSize;
    repaintTimer = setTimeout(() => {
      if (!disposed && canSend()) socket.send(finalSize);
    }, 80);
  }
  repaintBtn.onclick = forceRepaint;
  const observer = new ResizeObserver(resize);
  observer.observe(screen);
  document.fonts?.ready?.then(() => { if (!disposed) resize(); });
  function receive(event) {
    if (typeof event.data !== "string") {
      const bytes = new Uint8Array(event.data);
      pulseSeq += 1;
      activityPulse.noteSeq(s.id, pulseSeq);
      activityPulse.applyBadge(pulseDot, activityPulse.status(s.id));
      if (firstBinary) {
        firstBinary = false;
        const replay = prepareInitialReplay(bytes, s.harness);
        for (const chunk of replay.chunks) {
          if (chunk.length) terminal.write(chunk);
        }
        if (replay.autoRepaint) autoRepaintPending = true;
        return;
      }
      return terminal.write(bytes);
    }
    let msg;
    try { msg = JSON.parse(event.data); } catch { return; }
    if (msg.type === "state" && msg.role === "observer" || msg.type === "error" && msg.code === "read_only") {
      socketReadOnly = true;
      if (writable()) applyRole("observer");
    }
    if (msg.type === "state") {
      socketRole = msg.role;
      if (Number.isFinite(msg.seq) && msg.seq > pulseSeq) pulseSeq = msg.seq;
      if (Number.isFinite(msg.seq)) activityPulse.noteSeq(s.id, msg.seq);
      activityPulse.applyBadge(pulseDot, activityPulse.status(s.id));
      state(msg.state);
      if (autoRepaintPending && canSend()) {
        autoRepaintPending = false;
        forceRepaint();
      } else {
        resize();
      }
    } else if (msg.type === "exit") {
      state(msg.signal || s.state === "error" ? "error" : "exited");
      status.title = msg.signal ? "Signal " + msg.signal : "Exit code " + msg.exit_code;
    } else if (msg.type === "error") {
      notice(msg.message);
    }
  }
  async function reconnect() {
    socketRole = null;
    permissions();
    if (disposed) return;
    if (terminalState(s.state)) {
      if (!terminal) screen.append(node("p", "", "No terminal replay available for this session."));
      return;
    }
    status.textContent = "reconnecting";
    try {
      // Browsers hide the HTTP status of rejected WS upgrades. Probe via REST.
      const {runtime} = await request(`/api/sessions/${s.id}`);
      if (!runtime && s.state !== "starting") {
        status.textContent = "offline";
        status.dataset.state = "offline";
        stop.disabled = true;
        input.placeholder = "No active terminal";
        if (!terminal) screen.append(node("p", "", "This session has no active terminal on the host."));
        return;
      }
    } catch {
      if (!me) return;
    }
    if (!disposed) timer = setTimeout(connect, retry);
    retry = Math.min(retry * 2, 15000);
  }
  async function connect() {
    const vendored = await vendor;
    if (disposed) return;
    const scheme = location.protocol === "https:" ? "wss:" : "ws:";
    socket = new WebSocket(`${scheme}//${location.host}${hostSwitcher.wsPrefix()}/ws/sessions/${s.id}`);
    socket.binaryType = "arraybuffer";
    socket.onopen = () => {
      // Each new socket starts with a complete bounded ring replay.
      terminal?.dispose();
      screen.replaceChildren();
      if (vendored) {
        try { terminal = xterm(screen, send, s); } catch { terminal = null; }
      }
      if (!vendored || !terminal) terminal = fallback(screen);
      line.hidden = Boolean(terminal.enable);
      firstBinary = true;
      autoRepaintPending = false;
      lastSize = null;
      retry = 1000;
      try { terminal.fit(); } catch {}
      resize();
    };
    socket.onmessage = receive;
    socket.onclose = reconnect;
  }
  streams.set(s.id, {
    pane, permissions, state,
    update(next, nextRole) {
      if (nextRole !== undefined) role = nextRole;
      Object.assign(s, next);
      applyHeader();
      activityPulse.applyBadge(pulseDot, activityPulse.status(s.id));
      state(next.state);
    },
    focus() { focusRequested = true; permissions(); },
    dispose() {
      disposed = true;
      clearTimeout(timer);
      clearTimeout(repaintTimer);
      observer.disconnect();
      cancelAnimationFrame(frame);
      if (socket) {
        socket.onopen = socket.onmessage = socket.onclose = null;
        socket.close();
      }
      terminal?.dispose();
    }
  });
  state(s.state);
  connect();
}

(async () => {
  try { await hostSwitcher.refresh(); } catch {}
  refresh();
})();
