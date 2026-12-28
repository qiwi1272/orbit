function shortId(value) {
  return typeof value === "string" && /^[\w-]+$/.test(value) ? value.slice(0, 8) : "";
}

export function formatHostBadge({name, role, reachable, daemonId} = {}) {
  const status = reachable === true ? "online" : reachable === false ? "offline" : "";
  return [name, role, status, shortId(daemonId)]
    .map(part => typeof part === "string" ? part.trim() : "").filter(Boolean).join(" · ");
}

export function createHostSwitcher({request, node, icon, button, onSelectHost} = {}) {
  const element = node("div", "host-switcher");
  const select = node("select", "host-select");
  select.setAttribute("aria-label", "Workspace host");
  const banner = node("div", "host-alert");
  banner.setAttribute("role", "alert");
  const message = node("span");
  const retry = button("Reconnect", reconnect, "", "refresh");
  banner.append(message, retry);
  element.append(icon("network"), select, banner);
  element.hidden = banner.hidden = true;

  let hosts = [], selected = "", mismatch = null, revision = 0;
  const isActive = () => !element.hidden;
  const prefix = () => isActive() && selected ? "/d/" + encodeURIComponent(selected) : "";
  const find = name => hosts.find(host => host.name === name && host.proxied);
  const expectedDaemonId = () => isActive() ? mismatch?.expected ?? find(selected)?.daemon_id ?? "" : "";

  function clearMismatch() {
    mismatch = null;
    banner.hidden = true;
    message.textContent = "";
  }

  function setMismatch(info) {
    const {code, actual, expected: prior} = info?.error || info || {};
    if (code !== "daemon_mismatch" && code !== "host_offline") return;
    mismatch = {expected: prior || expectedDaemonId()};
    const from = shortId(mismatch.expected), to = shortId(actual);
    const ids = from && to ? ` (${from} → ${to})` : "";
    message.textContent = code === "daemon_mismatch"
      ? `${selected} · Daemon mismatch${ids}. Verify the destination.`
      : `${selected} · Host offline. Check the connection.`;
    banner.hidden = false;
  }

  select.onchange = () => {
    const host = find(select.value);
    if (!host || !isActive()) {
      select.value = selected;
      return;
    }
    revision++;
    selected = host.name;
    clearMismatch();
    return onSelectHost?.(host);
  };

  function option(host) {
    let label = host.name;
    if (host.reachable === false) label += " (offline)";
    if (!host.proxied) label += " (tunnel required)";
    const item = node("option", "", label);
    item.value = host.name;
    item.disabled = !host.proxied;
    return item;
  }

  async function refresh() {
    const version = ++revision;
    let data;
    try {
      data = await request("/workspace/hosts");
    } catch {
      // A standalone daemon has no workspace discovery route.
    }
    if (version !== revision) return false;
    if (data?.mode !== "workspace" || !Array.isArray(data.hosts)) {
      if (!mismatch) element.hidden = true;
      return false;
    }

    const next = data.hosts.filter(host => typeof host?.name === "string" && host.name);
    const current = next.find(host => host.name === selected);
    if (!mismatch && current && !current.proxied) setMismatch({code: "host_offline"});
    hosts = next;
    element.hidden = false;
    select.replaceChildren(...hosts.map(option));
    if (!current && !mismatch) {
      const host = find(data.default_host) || find("local") || hosts.find(item => item.proxied);
      selected = host?.name || "";
    } else if (!current) {
      // Keep a removed profile visible until the operator explicitly switches hosts.
      const missing = node("option", "", selected + " (offline)");
      missing.value = selected;
      missing.disabled = true;
      select.append(missing);
    }
    select.value = selected;
    select.disabled = !hosts.some(item => item.proxied);
    return true;
  }

  async function reconnect() {
    if (retry.disabled || !mismatch) return;
    const pending = mismatch;
    retry.disabled = true;
    try {
      const updated = await refresh();
      if (!updated || pending !== mismatch) return;
      const host = find(selected);
      if (!host?.reachable) {
        setMismatch({code: "host_offline"});
        return;
      }
      clearMismatch();
      await onSelectHost?.(host);
    } finally {
      retry.disabled = false;
    }
  }

  return {element, refresh, isActive, currentHost: () => selected,
    apiPrefix: prefix, wsPrefix: prefix, expectedDaemonId, setMismatch, clearMismatch};
}
