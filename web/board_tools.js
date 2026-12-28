// Instantiate these controls per board. No event or prompt data is persisted.
export function createBoardFilter({node, onChange}) {
  const element = node("div", "board-filter");
  const kind = node("select");
  kind.setAttribute("aria-label", "Board event kind");
  for (const value of ["all", "handoff", "summary", "dispatch", "board", "state", "error"]) {
    const option = node("option", "", value === "all" ? "All kinds" : value);
    option.value = value;
    kind.append(option);
  }
  kind.value = "all";
  const search = node("input");
  search.type = "search";
  search.placeholder = "Search board";
  search.autocomplete = "off";
  search.setAttribute("aria-label", "Search board events");
  element.append(kind, search);

  function state() {
    return {kind: kind.value, query: search.value};
  }
  function matches(event) {
    const eventKind = event.kind.toLowerCase();
    if (kind.value !== "all" && kind.value !== eventKind) return false;
    const query = search.value.trim().toLowerCase();
    return !query || eventKind.includes(query) || event.summary.toLowerCase().includes(query);
  }
  function reset() {
    kind.value = "all";
    search.value = "";
    onChange?.(state());
  }
  kind.onchange = search.oninput = () => onChange?.(state());
  return {element, matches, state, reset};
}

export function createPromptHistory({maxItems = 50} = {}) {
  const prompts = [];
  let cursor = 0, draft = "";

  // End navigation when the composer is edited, retaining the sent prompts.
  function reset() {
    cursor = prompts.length;
    draft = "";
  }
  function push(text) {
    if (text.trim() && text !== prompts[prompts.length - 1]) {
      prompts.push(text);
      if (prompts.length > maxItems) prompts.shift();
    }
    reset();
  }
  function up(currentDraft = "") {
    if (!prompts.length) return currentDraft;
    if (cursor === prompts.length) draft = currentDraft;
    if (cursor > 0) cursor--;
    return prompts[cursor];
  }
  function down() {
    // An idle Down key must leave a newly typed draft alone.
    if (cursor === prompts.length) return null;
    cursor++;
    return cursor === prompts.length ? draft : prompts[cursor];
  }
  return {push, up, down, reset, items: () => prompts.slice()};
}

function statusBadge(node, state) {
  const key = state.toLowerCase();
  let tone = "muted";
  if (["reachable", "online", "up", "ok", "healthy", "running", "active", "fresh"].includes(key)) tone = "ok";
  if (["stale", "warning", "warn", "degraded", "starting"].includes(key)) tone = "warn";
  if (["unreachable", "offline", "down", "error", "failed", "unhealthy"].includes(key)) tone = "bad";
  return node("span", "lan-badge lan-" + tone, state);
}

function timestamp(value) {
  if (typeof value !== "number") return value || "Unknown";
  const date = new Date(value * 1000);
  return Number.isNaN(date.getTime()) ? "Unknown" : date.toLocaleString();
}

function statusList(node, title, entries) {
  const section = node("section", "lan-list");
  section.append(node("h3", "", title + " · " + entries.length));
  if (!entries.length) section.append(node("p", "", "No " + title.toLowerCase() + " reported."));
  for (const entry of entries) {
    const card = node("article", "lan-card");
    const heading = node("div", "lan-row");
    heading.append(node("h4", "", entry.name), statusBadge(node, entry.state || "Unknown"));
    card.append(heading);
    if ("updated_at" in entry) {
      card.append(node("small", "", "Last update · " + timestamp(entry.updated_at)));
    }
    const fields = Object.entries(entry.details);
    if (fields.length) {
      const details = node("dl");
      for (const [key, value] of fields) {
        const text = typeof value === "string" ? value : JSON.stringify(value);
        details.append(node("dt", "", key), node("dd", "", text));
      }
      card.append(details);
    }
    section.append(card);
  }
  return section;
}

export function createLanStatusPanel({request, node, icon, button}) {
  const element = node("section", "lan-status");
  const toolbar = node("div", "lan-row lan-toolbar");
  const info = node("div", "lan-row lan-info");
  info.setAttribute("role", "status");
  const reload = button("Refresh", () => refresh(true), "", "refresh");
  const body = node("div", "lan-body");
  toolbar.append(icon("network"), info, reload);
  element.append(toolbar, body);

  async function refresh(force = false) {
    if (reload.disabled) return;
    reload.disabled = true;
    info.replaceChildren(node("span", "", "Checking LAN viewer…"));
    body.replaceChildren();
    try {
      const data = await request(force ? "/api/lan-viewer/summary?refresh=1" : "/api/lan-viewer/summary");
      const state = !data.configured ? "Not configured" : data.reachable ? "Reachable" : "Unreachable";
      info.replaceChildren(node("code", "", data.base_url), statusBadge(node, state));
      if (data.fetched_at) info.append(node("small", "", "Fetched " + timestamp(data.fetched_at)));
      if (data.error) body.append(node("p", "error", data.error));
      if (!data.configured) {
        if (!data.error) body.append(node("p", "", "The LAN viewer is not configured."));
        return;
      }
      if (!data.reachable) {
        const isLoopback = /^https?:\/\/(127\.0\.0\.1|localhost|\[::1\])(?::\d+)?(\/|$)/i.test(data.base_url || "");
        const hint = isLoopback
          ? node("p", "lan-hint", "LAN viewer unreachable. Check the local tunnel or viewer service at ")
          : node("p", "lan-hint", "LAN viewer unreachable. Check the viewer service and UFW rule ");
        hint.append(node("code", "", isLoopback ? data.base_url : "10.0.0.0/24 -> 8080/tcp"), ".");
        body.append(hint);
      }
      if (data.reachable || data.hosts.length || data.venues.length) {
        const lists = node("div", "lan-lists");
        lists.append(statusList(node, "Hosts", data.hosts), statusList(node, "Venues", data.venues));
        body.append(lists);
      }
    } catch {
      info.replaceChildren(statusBadge(node, "Error"));
      body.replaceChildren(node("p", "error", "Could not load LAN status from Orbit. Refresh to retry."));
    } finally {
      reload.disabled = false;
    }
  }
  return {element, refresh};
}
