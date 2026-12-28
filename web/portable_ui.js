function field(node, title, control, cls = "") {
  const label = node("label", cls, title);
  label.append(control);
  return label;
}

function input(node, name, type = "text", options = {}) {
  return Object.assign(node("input"), {name, type, autocomplete: "off", ...options});
}

function statusLine(node) {
  const line = node("p", "portable-status");
  line.setAttribute("role", "status");
  return line;
}

function downloadJSON(node, text) {
  if (typeof Blob !== "function" || typeof globalThis.URL?.createObjectURL !== "function" ||
      typeof URL.revokeObjectURL !== "function") return false;
  const link = node("a");
  link.download = "orbit-export.json";
  const url = URL.createObjectURL(new Blob([text], {type: "application/json"}));
  try {
    link.href = url;
    link.click();
    return true;
  } finally {
    URL.revokeObjectURL(url);
  }
}

function exportSection({request, node, button, writable}) {
  const section = node("section", "portable-section");
  const row = node("div", "portable-row");
  const status = statusLine(node);
  const fallback = node("div", "export-fallback");
  const options = [];
  for (const [name, title, checked] of [
    ["include_events", "Events", true], ["include_sessions", "Sessions", true],
    ["include_conversations", "Conversation headers", false]
  ]) {
    const box = input(node, name, "checkbox", {checked, disabled: !writable()});
    options.push(box);
    row.append(field(node, title, box, "portable-check"));
  }
  const submit = button("Export JSON", download, "primary", "collect", true);
  submit.disabled = !writable();
  row.append(submit);
  section.append(node("h3", "", "Export"), row, status, fallback);

  async function download() {
    if (submit.disabled || !writable()) return;
    submit.disabled = true;
    fallback.replaceChildren();
    status.textContent = "Preparing export…";
    const query = options.map(box => box.name + "=" + Number(box.checked)).join("&");
    let text;
    try {
      const bundle = await request("/api/export?" + query);
      if (!writable()) {
        status.textContent = "Controller access required.";
        return;
      }
      if (bundle?.schema !== 1) throw Error();
      text = JSON.stringify(bundle);
    } catch {
      status.textContent = "Export failed. Try again.";
      return;
    } finally {
      submit.disabled = !writable();
    }
    try {
      if (downloadJSON(node, text)) {
        status.textContent = "Download started.";
        return;
      }
    } catch {
      // Some browsers expose the download APIs but block their use.
    }
    const output = Object.assign(node("textarea"), {readOnly: true, rows: 4, value: text, spellcheck: false});
    status.textContent = "Download unavailable. Copy the JSON and save it to a file.";
    fallback.append(field(node, "Exported JSON", output));
  }
  return section;
}

function importSummary(node, {counts, warnings}) {
  if (!counts || typeof counts !== "object" || Array.isArray(counts) ||
      !Array.isArray(warnings) || !warnings.every(w => typeof w === "string")) throw Error();
  const summary = node("dl");
  for (const [section, totals] of Object.entries(counts)) {
    if (!totals || typeof totals !== "object" || Array.isArray(totals) ||
        !Object.values(totals).every(n => Number.isInteger(n) && n >= 0)) throw Error();
    const values = Object.entries(totals).map(([key, value]) => value + " " + key);
    summary.append(node("dt", "", section), node("dd", "", values.join(" · ")));
  }
  const issues = node("ul", "portable-warning");
  for (const warning of warnings) issues.append(node("li", "", warning));
  return [summary, issues];
}

export function createPortableModal({request, node, icon, button, writable, onImported} = {}) {
  const element = node("form", "portable-modal");
  element.onsubmit = event => event.preventDefault();
  const section = node("section", "portable-section");
  const source = node("div", "import-source");
  const file = input(node, "file", "file", {accept: ".json,application/json"});
  const mode = node("select");
  mode.name = "mode";
  for (const value of ["merge", "replace"]) {
    mode.append(Object.assign(node("option", "", value), {value}));
  }
  mode.value = "merge";
  source.append(field(node, "JSON file (optional)", file), field(node, "Import mode", mode));
  const json = Object.assign(node("textarea"), {
    name: "bundle", rows: 5, spellcheck: false, autocomplete: "off", placeholder: "Paste JSON or choose a file above"
  });
  const list = node("div", "remap-list");
  const rows = [];
  const add = button("Add remap", addRow, "", "plus");
  const remapBar = node("div", "portable-row");
  remapBar.append(node("small", "", "Path prefixes (optional)"), add);
  const warning = node("p", "portable-warning",
    "Replace clears existing accounts, preferences, projects, groups, sessions, events and conversations.");
  const status = statusLine(node);
  const summary = node("div", "import-preview");
  summary.tabIndex = 0;
  summary.setAttribute("aria-label", "Import counts and warnings");
  const actions = node("div", "portable-row");
  const preview = button("Preview import", () => run(true), "", "search");
  const apply = button("Apply import", () => run(false), "primary");
  actions.append(preview, apply);
  section.append(node("h3", "", "Import"), source, field(node, "Bundle JSON", json),
    remapBar, list, warning, status, summary, actions);
  element.append(exportSection({request, node, button, writable}), section);

  let revision = 0, approved = null, reading = null, applying = false;
  function update() {
    const locked = applying || !writable();
    file.disabled = mode.disabled = json.disabled = add.disabled = locked;
    for (const row of rows) row.old.disabled = row.next.disabled = row.remove.disabled = locked;
    preview.disabled = locked || !!reading;
    apply.disabled = locked || !approved;
    warning.hidden = mode.value !== "replace";
  }

  function invalidate() {
    if (applying) return;
    revision++;
    approved = null;
    summary.replaceChildren();
    status.textContent = "";
    update();
  }
  mode.onchange = invalidate;
  json.oninput = () => {
    reading = null;
    file.value = "";
    invalidate();
  };
  file.onchange = async () => {
    const selected = file.files?.[0];
    if (applying || !writable()) return;
    reading = selected;
    invalidate();
    if (!selected) return;
    json.value = "";
    if (selected.size > 8 * 1024 * 1024) {
      reading = null;
      file.value = "";
      status.textContent = "Choose a JSON file of at most 8 MiB.";
      update();
      return;
    }
    status.textContent = "Reading file…";
    try {
      const text = await selected.text();
      if (reading !== selected || !writable()) return;
      json.value = text;
      status.textContent = "";
    } catch {
      if (reading === selected) {
        file.value = "";
        status.textContent = "Could not read the file. Paste JSON instead.";
      }
    } finally {
      if (reading === selected) {
        reading = null;
        update();
      }
    }
  };

  function addRow() {
    if (!writable() || applying) return;
    const row = node("div", "remap-row");
    const old = input(node, "old", "text", {placeholder: "Old prefix"});
    const next = input(node, "new", "text", {placeholder: "New prefix"});
    old.oninput = next.oninput = invalidate;
    const remove = button("Remove", () => {
      const index = rows.indexOf(pair);
      if (!writable() || applying || index < 0) return;
      rows.splice(index, 1);
      list.replaceChildren(...rows.map(item => item.row));
      invalidate();
    }, "stop");
    const pair = {row, old, next, remove};
    rows.push(pair);
    row.append(field(node, "Old prefix", old), field(node, "New prefix", next), remove);
    list.append(row);
    invalidate();
    old.focus();
  }

  // Check the exact preview inputs again, including changes made without input events.
  function matches({text, mode: choice, remaps}) {
    return text === json.value && choice === mode.value && remaps.length === rows.length &&
      rows.every(({old, next}, i) => old.value === remaps[i][0] && next.value === remaps[i][1]);
  }

  async function run(dryRun) {
    if (applying || reading || (dryRun ? preview : apply).disabled) return;
    if (!writable() || (!dryRun && (!approved || !matches(approved)))) return invalidate();
    const snapshot = dryRun ? {
      text: json.value, mode: mode.value, remaps: rows.map(({old, next}) => [old.value, next.value])
    } : approved;
    invalidate();
    const version = revision;
    const {text, mode: choice, remaps} = snapshot;
    let bundle;
    try {
      bundle = JSON.parse(text);
      if (!bundle || typeof bundle !== "object" || Array.isArray(bundle)) throw Error();
    } catch {
      status.textContent = "Enter a valid JSON object to preview the import.";
      return;
    }
    if (remaps.some(pair => pair.some(prefix => !prefix.trim() || prefix.includes("\0")))) {
      status.textContent = "Enter both prefixes for each remap or remove the row.";
      return;
    }
    applying = !dryRun;
    update();
    preview.disabled = true;
    status.textContent = dryRun ? "Checking bundle…" : "Applying import…";
    let result;
    try {
      result = await request("/api/import", {bundle, mode: choice, remaps, dry_run: dryRun});
      if (version !== revision) return;
      if (dryRun && (!writable() || !matches(snapshot))) return invalidate();
      if (result?.ok !== true || result.dry_run !== dryRun || result.mode !== choice) throw Error();
      summary.replaceChildren(...importSummary(node, result));
      status.textContent = dryRun ? "Preview ready. No changes saved." : "Import complete.";
      if (dryRun) approved = snapshot;
    } catch {
      if (version === revision) status.textContent = dryRun
        ? "Preview failed. Check the bundle and path prefixes." : "Import failed. Preview again.";
      return;
    } finally {
      if (version === revision) {
        applying = false;
        update();
      }
    }
    if (!dryRun) onImported?.(result);
  }
  update();
  return {element};
}

function validPort(value) {
  return Number.isInteger(value) && value >= 1 && value <= 65535;
}

function tunnelCommand({ssh_host: host, local_port: local, remote_port: remote = 4780, use_mullvad_exclude}) {
  // Only offer a copyable command for complete profiles with a single safe destination.
  if (!validPort(local) || !validPort(remote) || typeof host !== "string" ||
      !/^(?:[\w.][\w.-]*@)?[\w:][\w.:-]*$/.test(host)) return "";
  const prefix = use_mullvad_exclude ? "mullvad-exclude " : "";
  return prefix + `ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:${local}:127.0.0.1:${remote} -- ${host}`;
}

function profileForm(node, button, save, status) {
  const form = node("form", "remote-form");
  const name = input(node, "name", "text", {required: true, maxLength: 64});
  const url = input(node, "url", "url", {required: true, placeholder: "Loopback or private LAN URL"});
  const ssh = input(node, "ssh_host", "text", {placeholder: "user@host"});
  const port = {min: 1, max: 65535};
  const remote = input(node, "remote_port", "number", {...port, required: true, defaultValue: "4780", value: "4780"});
  const local = input(node, "local_port", "number", {...port, placeholder: "Optional"});
  const exclude = input(node, "use_mullvad_exclude", "checkbox", {checked: false});
  const notes = input(node, "notes", "text", {maxLength: 400, placeholder: "Optional"});
  const submit = button("Add Profile", null, "primary", "plus", true);
  submit.type = "submit";
  form.append(node("h3", "", "Add profile"), field(node, "Name", name), field(node, "URL", url, "remote-url"),
    field(node, "SSH host (optional)", ssh), field(node, "Remote port", remote, "remote-port"),
    field(node, "Local port", local, "remote-port"),
    field(node, "Notes", notes, "remote-notes"), field(node, "Use mullvad-exclude", exclude, "portable-check"), submit);

  form.onsubmit = async event => {
    event.preventDefault();
    const profile = {
      name: name.value.trim(), url: url.value.trim(), ssh_host: ssh.value.trim() || null,
      remote_port: Number(remote.value), local_port: local.value ? Number(local.value) : null,
      use_mullvad_exclude: exclude.checked, notes: notes.value.trim()
    };
    if (!/^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(profile.name) || !profile.url) {
      status.textContent = "Enter a local URL and a name that starts with a letter or digit. Dots, dashes and underscores are allowed.";
      return;
    }
    if (!validPort(profile.remote_port) || (profile.local_port !== null && !validPort(profile.local_port))) {
      status.textContent = "Choose ports from 1 to 65535.";
      return;
    }
    if (await save(profile)) form.reset();
  };
  return form;
}

export function createRemotesPanel({request, node, icon, button, writable, copyText} = {}) {
  const element = node("section", "remotes-panel");
  const bar = node("div", "portable-row");
  const host = node("code");
  const reload = button("Refresh", refresh, "", "refresh");
  const status = statusLine(node);
  const list = node("div", "remote-list");
  const form = writable() ? profileForm(node, button, save, status) : null;
  bar.append(icon("monitor"), node("span", "", "Current host"), host, reload);
  element.append(bar, status, list);
  if (form) element.append(form);
  let profiles = [];

  function card(profile) {
    const {name, url, notes} = profile;
    const article = node("article", "remote-card");
    const heading = node("div", "portable-row");
    heading.append(node("strong", "", name), node("code", "", url));
    if (writable()) {
      const del = button("Delete", () => remove(name), "stop", null, true);
      del.setAttribute("aria-label", "Delete profile " + name);
      heading.append(del);
    }
    article.append(heading);
    if (notes) article.append(node("p", "", notes));
    const command = tunnelCommand(profile);
    if (command) {
      const line = node("div", "remote-tunnel");
      const feedback = statusLine(node);
      const copy = button("Copy", async () => {
        if (copy.disabled) return;
        copy.disabled = true;
        try {
          const result = copyText ? await copyText(command) : await navigator.clipboard.writeText(command);
          if (result === false) throw Error();
          feedback.textContent = "Tunnel command copied.";
        } catch {
          feedback.textContent = "Copy failed. Select and copy the command above.";
        } finally {
          copy.disabled = false;
        }
      });
      copy.setAttribute("aria-label", "Copy SSH tunnel command for " + name);
      line.append(node("code", "", command), copy);
      article.append(line, feedback);
    } else {
      article.append(node("small", "", "SSH tunnel unavailable. Set an SSH host and local port."));
    }
    return article;
  }

  function render(items) {
    list.replaceChildren(...items.map(card));
    if (!items.length) list.append(node("p", "", "No remote profiles saved."));
    profiles = items;
  }

  // Serialize reads and mutations so an older list cannot undo a successful edit.
  async function update(message, task, failure) {
    if (reload.disabled) return false;
    reload.disabled = list.inert = true;
    if (form) form.inert = true;
    status.textContent = message;
    try {
      await task();
      status.textContent = "";
      return true;
    } catch {
      status.textContent = failure;
      return false;
    } finally {
      reload.disabled = list.inert = false;
      if (form) form.inert = false;
    }
  }

  function refresh() {
    return update("Loading profiles…", async () => {
      const data = await request("/api/remotes");
      host.textContent = data.current_host;
      render(data.profiles);
    }, "Could not load remote profiles. Refresh to retry.");
  }

  function save(profile) {
    if (!writable()) return false;
    return update("Saving profile…", async () => {
      const data = await request("/api/remotes", profile);
      render(data.profiles);
    }, "Could not save the profile. Check the local URL and SSH settings.");
  }

  function remove(name) {
    if (!writable() || !name || name === "." || name === "..") return;
    return update("Deleting profile…", async () => {
      await request(`/api/remotes/${encodeURIComponent(name)}`, null, "DELETE");
      render(profiles.filter(profile => profile.name !== name));
    }, "Could not delete the profile. Refresh to retry.");
  }
  return {element, refresh};
}
