function configLabel(config) {
  const effort = config?.model_reasoning_effort;
  return [config?.model, effort && effort + " effort"].filter(Boolean).join(" · ");
}

export function createCodexProfileSelect({node, profiles = []}) {
  const select = node("select", "codex-profile-select");
  select.name = "profile";
  select.title = "Use -p profiles to keep Codex's shared background server (~3x lower RAM than -c).";
  select.append(Object.assign(node("option", "", "Default (config.toml)"), {value: ""}));
  for (const profile of profiles) {
    const label = [profile.name, configLabel(profile)].filter(Boolean).join(" · ");
    select.append(Object.assign(node("option", "", label), {value: profile.name}));
  }
  return select;
}

function panel(node, icon, button, cls, symbol, refresh) {
  const element = node("section", cls);
  const bar = node("div", "fleet-row fleet-toolbar");
  const heading = node("div", "fleet-row");
  const reload = button("Refresh", refresh, "", "refresh");
  const status = node("p", "fleet-status");
  status.setAttribute("role", "status");
  bar.append(icon(symbol), heading, reload);
  element.append(bar, status);
  return {element, heading, reload, status};
}

function capacityCard(node, capacity) {
  const {active_workers: active, recommended_max_workers: max, per_worker_mb, mem_available_mb, mode} = capacity;
  const card = node("section", "shared-capacity");
  const row = node("div", "fleet-row");
  row.append(node("h3", "", "Worker capacity"), node("span", "fleet-badge", mode),
    node("strong", "", `${active} / ${max} active`));
  const meter = node("meter", "shared-meter");
  meter.max = Math.max(1, max);
  meter.value = Math.min(active, meter.max);
  meter.setAttribute("aria-label", "Worker capacity");
  meter.setAttribute("aria-valuetext", `${active} active workers, ${max} recommended maximum`);
  const ram = mem_available_mb == null ? "Available RAM unknown" : mem_available_mb + " MiB available";
  card.append(row, meter, node("small", "", `${per_worker_mb} MiB per worker · ${ram}`));
  return card;
}

function profileList(node, {default_config, profiles = []}) {
  const section = node("section", "shared-profiles");
  const list = node("dl");
  list.append(node("dt", "", "Default (config.toml)"), node("dd", "", configLabel(default_config) || "CLI defaults"));
  for (const profile of profiles) {
    list.append(node("dt", "", "-p " + profile.name), node("dd", "", configLabel(profile) || "—"));
  }
  section.append(node("h3", "", "Codex profiles"), list);
  return section;
}

function serverState(server) {
  if (server?.running || server?.status === "running") return "running";
  if (!server || server.available === false || server.status === "unavailable") return "unavailable";
  return server.status === "unknown" ? "unknown" : "inactive";
}

export function createSharedServerPanel({request, node, icon, button, writable, onNotice}) {
  const {element, heading, reload, status} = panel(node, icon, button, "shared-server-panel", "monitor", refresh);
  heading.append(node("strong", "", "Local servers"));
  const servers = node("div", "fleet-grid");
  const details = node("div", "shared-details");
  const labels = {codex: "Codex", agy: "AGY"};
  const controls = [];
  for (const [harness, name] of Object.entries(labels)) {
    const row = node("article", "fleet-row shared-server");
    const pill = node("span", "fleet-badge", "unknown");
    const start = button("Start", () => update(harness), "", null, true);
    start.setAttribute("aria-label", "Start " + name + " server");
    row.append(node("strong", "", name), pill, start);
    controls.push({harness, pill, start});
    servers.append(row);
  }
  element.append(servers, details);
  let summary;

  function syncControls() {
    for (const {harness, pill, start} of controls) {
      const state = summary ? serverState(summary[harness]) : "unknown";
      pill.textContent = state;
      pill.className = "fleet-badge shared-" + state;
      const allowed = !reload.disabled && state === "inactive";
      // Orbit's role updates re-enable every marked write control for controllers.
      if (allowed) start.dataset.write = "";
      else delete start.dataset.write;
      start.disabled = !allowed || !writable();
    }
  }

  async function update(harness) {
    if (reload.disabled || (harness && (!writable() || serverState(summary?.[harness]) !== "inactive"))) return;
    reload.disabled = true;
    syncControls();
    status.textContent = harness ? `Starting ${labels[harness]}…` : "Checking shared servers…";
    try {
      const data = harness ? await request("/api/shared-servers/start", {harness}) : await request("/api/shared-servers");
      const next = harness ? data.summary : data;
      const warnings = node("ul", "shared-warnings");
      for (const warning of next.warnings || []) warnings.append(node("li", "", warning));
      details.replaceChildren(capacityCard(node, next.capacity), warnings, profileList(node, next));
      summary = next;
      if (harness && !data.result?.running) throw Error();
      status.textContent = harness ? `${labels[harness]} server started.` : "";
    } catch {
      status.textContent = harness ? `Could not start ${labels[harness]}. Refresh to check its status.`
        : "Could not load shared servers. Refresh to retry.";
    } finally {
      reload.disabled = false;
      syncControls();
    }
    if (harness && onNotice) {
      try {
        await onNotice(status.textContent);
      } catch {
        // The result is still visible in the panel.
      }
    }
  }

  function refresh() {
    return update();
  }
  syncControls();
  return {element, refresh};
}

function daemonLink(node, raw, name) {
  if (typeof raw !== "string") return null;
  try {
    const url = new URL(raw);
    const protocol = url.protocol;
    if ((protocol === "http:" || protocol === "https:") && !url.username && !url.password) {
      const link = node("a", "fleet-open", "Open");
      link.href = url.href;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.setAttribute("aria-label", "Open " + name + " in a new tab");
      return link;
    }
  } catch {
    // An invalid profile URL should not hide the rest of the fleet.
  }
  return null;
}

function sessionCount(count) {
  return count + (count === 1 ? " active session" : " active sessions");
}

function daemonCard(node, daemon) {
  const card = node("article", "fleet-daemon");
  const row = node("div", "fleet-row");
  const state = daemon.reachable ? "online" : "offline";
  row.append(node("strong", "", daemon.name), node("span", "fleet-reach fleet-" + state, state));
  const link = daemonLink(node, daemon.url, daemon.name);
  if (link) row.append(link);
  const info = [daemon.version && "v" + daemon.version, daemon.bind_mode, sessionCount(daemon.active_sessions)];
  card.append(row, node("p", "", info.filter(Boolean).join(" · ")));
  const badges = node("div", "fleet-row fleet-harnesses");
  for (const [name, available] of Object.entries(daemon.harnesses || {})) {
    if (available) badges.append(node("span", "fleet-badge", name));
  }
  card.append(badges);
  if (daemon.ssh_host) card.append(node("code", "", "SSH · " + daemon.ssh_host));
  return card;
}

function lanSources(node, lan) {
  const section = node("section", "fleet-lan");
  const list = node("div", "fleet-row");
  // Snapshots key sources by name. The LAN viewer normalizes them into named rows.
  const entries = Object.entries(lan.sources || {});
  for (const item of [...(lan.hosts || []), ...(lan.venues || [])]) entries.push([item.name, item]);
  for (const [name, item] of entries) {
    const state = item?.state || item?.status;
    const text = typeof state === "string" ? name + " · " + state : name;
    list.append(node("span", "fleet-badge", text));
  }
  if (!entries.length) list.append(node("p", "", lan.reachable === false ? "LAN viewer unreachable." : "No sources reported."));
  section.append(node("h3", "", "LAN sources · " + entries.length), list);
  return section;
}

export function createFleetPanel({request, node, icon, button}) {
  const {element, heading, reload, status} = panel(node, icon, button, "fleet-panel", "network", () => refresh(true));
  const body = node("div", "fleet-body");
  element.append(body);

  async function refresh(force = false) {
    if (reload.disabled) return;
    reload.disabled = true;
    status.textContent = "Checking fleet…";
    try {
      const {totals, daemons, lan_status} = await request(force ? "/api/fleet?refresh=1" : "/api/fleet");
      const grid = node("div", "fleet-grid");
      for (const daemon of daemons) grid.append(daemonCard(node, daemon));
      if (!daemons.length) grid.append(node("p", "", "No daemons configured."));
      const online = `${totals.daemons_online} / ${totals.daemons_total} daemons online`;
      heading.replaceChildren(node("strong", "", online), node("span", "", sessionCount(totals.active_sessions)));
      body.replaceChildren(grid);
      if (lan_status) body.append(lanSources(node, lan_status));
      status.textContent = "";
    } catch {
      status.textContent = "Could not load fleet status. Refresh to retry.";
    } finally {
      reload.disabled = false;
    }
  }
  return {element, refresh};
}
