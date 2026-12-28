function searchField(node, label) {
  const input = node("input");
  Object.assign(input, {type: "search", placeholder: label, autocomplete: "off", spellcheck: false});
  input.setAttribute("aria-label", label);
  return input;
}

function statusLine(node) {
  const status = node("p", "search-status");
  status.setAttribute("role", "status");
  return status;
}

function count(n, noun) {
  return `${n} ${noun}${n === 1 ? "" : "s"}`;
}

export function createSearchModal({request, node, icon, button, onSelectProject, onSelectGroup, onSelectSession} = {}) {
  const element = node("form", "search-modal");
  const controls = node("div", "search-controls");
  const query = searchField(node, "Search workspace");
  const kind = node("select");
  kind.setAttribute("aria-label", "Result type");
  for (const value of ["all", "events", "sessions", "groups", "projects"]) {
    const option = node("option", "", value === "all" ? "All types" : value);
    option.value = value;
    kind.append(option);
  }
  kind.value = "all";
  const submit = button("Search", null, "primary", "search");
  submit.type = "submit";
  const status = statusLine(node);
  const results = node("div", "search-results");
  controls.append(query, kind, submit);
  element.append(controls, status, results);
  let generation = 0;

  function result(item, title, details, select) {
    const row = button("", () => select?.(item), "search-result");
    row.append(node("strong", "", title), node("small", "", details.filter(Boolean).join(" · ")));
    return row;
  }

  function eventResult(event) {
    // The host resolves session and group references by ID. An event has its own unrelated ID.
    const session = event.session_id != null;
    const id = session ? event.session_id : event.group_id;
    return result({id}, event.summary, [event.kind, (session ? "Session #" : "Group #") + id],
      session ? onSelectSession : onSelectGroup);
  }

  function render(data) {
    function category(title, symbol, items, makeRow) {
      if (!items?.length) return;
      const section = node("section");
      const heading = node("h3");
      heading.append(icon(symbol), node("span", "", title), node("small", "", items.length));
      section.append(heading, ...items.map(makeRow));
      results.append(section);
    }
    category("Projects", "folder", data.projects, p =>
      result(p, p.name, [p.root_path, p.archived && "Archived"], onSelectProject));
    category("Groups", "group", data.groups, g =>
      result(g, g.name, ["Group #" + g.id, g.status], onSelectGroup));
    category("Sessions", "terminal", data.sessions, s =>
      result(s, s.title || "Session #" + s.id, [s.title && "#" + s.id, s.harness, s.role, s.state], onSelectSession));
    category("Events", "board", data.events, eventResult);
    status.textContent = data.total ? count(data.total, "result") : "No matches.";
  }

  function reset() {
    generation++;
    results.replaceChildren();
    status.textContent = "";
    submit.disabled = false;
  }
  query.oninput = kind.onchange = reset;
  element.onsubmit = async event => {
    event.preventDefault();
    reset();
    const text = query.value.trim();
    if (!text) {
      status.textContent = "Enter a search term.";
      query.focus();
      return;
    }
    const version = generation;
    status.textContent = "Searching…";
    submit.disabled = true;
    try {
      const filter = kind.value === "all" ? "" : "&kinds=" + encodeURIComponent(kind.value);
      const data = await request(`/api/search?q=${encodeURIComponent(text)}&limit=40${filter}`);
      if (version === generation) render(data);
    } catch {
      if (version === generation) {
        results.replaceChildren();
        status.textContent = "Search failed. Try again.";
      }
    } finally {
      if (version === generation) submit.disabled = false;
    }
  };
  return {element, focus: () => query.focus()};
}

function panel(node, icon, button, className, symbol, reload) {
  const element = node("section", className);
  const bar = node("div", "search-bar");
  const heading = node("h3");
  const badges = node("div", "search-badges");
  const refresh = button("Refresh", reload, "", "refresh");
  refresh.disabled = true;
  bar.append(icon(symbol), heading, refresh);
  element.append(bar, badges);
  return {element, heading, badges, refresh, status: statusLine(node)};
}

export function createLogExportDialog({request, node, icon, button, copyText} = {}) {
  let currentSession, currentTitle, generation = 0, log = "";
  const {element, heading, badges, refresh, status} = panel(node, icon, button, "log-export-panel",
    "terminal", () => load(currentSession, currentTitle));
  const filter = searchField(node, "Filter log lines");
  const pre = node("pre", "log-export-pre");
  pre.tabIndex = 0;
  pre.setAttribute("aria-label", "Session log");
  const actions = node("div", "log-export-actions");
  const copy = button("Copy Log", copyLog, "primary");
  const download = button("Download .txt", downloadLog);
  filter.disabled = copy.disabled = download.disabled = true;
  actions.append(filter, copy, download);
  element.append(actions, status, pre);

  function showLines() {
    const term = filter.value.trim().toLowerCase();
    pre.textContent = term
      ? log.split(/\r?\n/).filter(line => line.toLowerCase().includes(term)).join("\n")
      : log;
    copy.disabled = download.disabled = !pre.textContent;
    if (!log) status.textContent = "No log lines available.";
    else if (!pre.textContent) status.textContent = "No matching lines.";
    else status.textContent = term ? "Copy and download include only matching lines." : "";
  }
  filter.oninput = () => {
    if (filter.disabled) return;
    // Discard pending clipboard feedback even if the user clears the filter again.
    generation++;
    showLines();
  };

  async function copyLog() {
    if (copy.disabled) return;
    const version = generation, text = pre.textContent;
    copy.disabled = true;
    status.textContent = "Copying log…";
    let copied;
    try {
      const result = copyText ? await copyText(text) : await navigator.clipboard.writeText(text);
      copied = result !== false;
    } catch {
      copied = false;
    }
    if (version !== generation) return;
    copy.disabled = false;
    status.textContent = copied ? "Log copied." : "Copy failed. Select and copy the log below.";
  }

  function downloadLog() {
    if (download.disabled || typeof Blob !== "function" || typeof globalThis.URL?.createObjectURL !== "function" ||
        typeof URL.revokeObjectURL !== "function") return;
    try {
      const link = node("a");
      link.download = `orbit-session-${currentSession}.txt`;
      const url = URL.createObjectURL(new Blob([pre.textContent], {type: "text/plain;charset=utf-8"}));
      try {
        link.href = url;
        link.click();
      } finally {
        URL.revokeObjectURL(url);
      }
    } catch {
      status.textContent = "Download unavailable. Try Copy Log.";
    }
  }

  async function load(sessionId, title = "") {
    const version = ++generation;
    if (sessionId !== currentSession) filter.value = "";
    currentSession = sessionId;
    currentTitle = title;
    heading.textContent = title || `Session #${sessionId}`;
    badges.replaceChildren();
    log = pre.textContent = "";
    refresh.disabled = filter.disabled = copy.disabled = download.disabled = true;
    status.textContent = "Loading log…";
    try {
      const data = await request(`/api/sessions/${sessionId}/log?lines=300`);
      if (version !== generation) return;
      badges.append(node("span", "", count(data.lines, "line")));
      if (data.truncated) badges.append(node("span", "log-truncated", "Truncated"));
      log = data.text;
      filter.disabled = !log;
      showLines();
    } catch {
      if (version === generation) status.textContent = "Could not load the log. Refresh to retry.";
    } finally {
      if (version === generation) refresh.disabled = false;
    }
  }
  return {element, load};
}

function timelineEntry(node, entry) {
  const row = node("li");
  const meta = node("div", "timeline-meta");
  const start = entry.type === "session_started";
  const time = new Date(entry.created_at * 1000);
  meta.append(node("b", "", start ? "Session started" : entry.kind));
  if (entry.session_id != null) meta.append(node("span", "", "#" + entry.session_id));
  meta.append(node("time", "", time.toLocaleString()));
  const description = start ? [entry.title, entry.role, entry.harness].filter(Boolean).join(" · ") : entry.summary;
  row.append(meta, node("div", "timeline-text", description));
  return row;
}

export function createTimelineView({request, node, icon, button} = {}) {
  let currentGroup, generation = 0;
  const {element, heading, badges, refresh, status} = panel(node, icon, button, "timeline-panel",
    "group", () => load(currentGroup));
  const entries = node("ol", "timeline-entries");
  entries.tabIndex = 0;
  entries.setAttribute("aria-label", "Group timeline");
  element.append(status, entries);

  async function load(groupId) {
    const version = ++generation;
    currentGroup = groupId;
    refresh.disabled = true;
    heading.textContent = `Group #${groupId}`;
    badges.replaceChildren();
    entries.replaceChildren();
    status.textContent = "Loading timeline…";
    try {
      const data = await request(`/api/groups/${groupId}/timeline`);
      if (version !== generation) return;
      heading.textContent = data.group.name;
      badges.append(node("span", "timeline-active", count(data.active_count, "active session")));
      for (const [kind, n] of Object.entries(data.event_counts_by_kind)) {
        badges.append(node("span", "", `${kind} · ${n}`));
      }
      for (const [id, n] of Object.entries(data.handoffs_by_session)) {
        badges.append(node("span", "timeline-handoff", `#${id} · ${count(n, "handoff")}`));
      }
      // Keep the server's chronological order, including ties within a second.
      entries.replaceChildren(...data.entries.map(entry => timelineEntry(node, entry)));
      status.textContent = data.entries.length ? "" : "No timeline entries yet.";
    } catch {
      if (version === generation) status.textContent = "Could not load the timeline. Refresh to retry.";
    } finally {
      if (version === generation) refresh.disabled = false;
    }
  }
  return {element, load};
}
