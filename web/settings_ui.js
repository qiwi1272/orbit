const PROVIDERS = ["auto", "forgejo", "gitea", "git"];
const HARNESSES = ["shell", "codex", "agy"];

function sameValue(a, b) {
  if (Array.isArray(a)) {
    return Array.isArray(b) && a.length === b.length && a.every((value, i) => value === b[i]);
  }
  return a === b;
}

function validSettings(values) {
  return values && PROVIDERS.includes(values.forgejo_provider) && HARNESSES.includes(values.default_harness) &&
    typeof values.use_mullvad_exclude === "boolean" && Array.isArray(values.forgejo_repos) &&
    values.forgejo_repos.every(slug => typeof slug === "string") &&
    ["forgejo_url", "forgejo_token_path", "lan_viewer_url", "default_codex_profile"]
      .every(key => typeof values[key] === "string");
}

// Catch common accidental credential pastes before sending anything to the daemon.
function looksLikeCredential(value) {
  return /(?:^|[^a-f0-9])(?:[a-f0-9]{40}|[a-f0-9]{64})(?![a-f0-9])/i.test(value) ||
    /\b(?:gh[pousr]_|github_pat_|glpat-|sk-)[\w-]{12,}/i.test(value) ||
    /(?:token|password|secret|private[ _-]?key|authorization|cookie|mnemonic|seed)["']?\s*[:=]|\bBearer\s+\S+/i.test(value);
}

function validationMessage({forgejo_url, lan_viewer_url, forgejo_token_path, forgejo_repos, default_codex_profile}) {
  if (forgejo_token_path && (!forgejo_token_path.startsWith("/") || forgejo_token_path.includes("..") ||
      [...forgejo_token_path].length > 1024 || /[\p{C}\p{Zl}\p{Zp}]/u.test(forgejo_token_path))) {
    return "Enter an absolute token file path or leave it blank. Never paste a PAT.";
  }
  const values = [forgejo_url, lan_viewer_url, forgejo_token_path, default_codex_profile, ...forgejo_repos];
  if (values.some(looksLikeCredential)) {
    return "Remove credentials from settings. Enter only the path to the private token file.";
  }
  for (const url of [forgejo_url, lan_viewer_url]) {
    if (url && !/^https?:\/\/(?:localhost|\[::1\]|[\d.]+)(?::\d{1,5})?(?:\/[^?#\\\s]*)?$/i.test(url)) {
      return "Use a local HTTP or HTTPS base URL without credentials, a query or a fragment.";
    }
  }
  if (forgejo_repos.length > 32 || forgejo_repos.some(slug =>
    !/^[\w.-]+\/[\w.-]+$/.test(slug) || slug.split("/").some(part => part === "." || part === ".."))) {
    return "Enter up to 32 repositories in owner/repo format.";
  }
  if (default_codex_profile && !/^[a-z0-9][a-z0-9._-]{0,63}$/i.test(default_codex_profile)) {
    return "Use up to 64 letters, digits, dots, dashes or underscores for the profile. Start with a letter or digit.";
  }
  return "";
}

export function createSettingsPanel({request, node, icon, button, writable, onSaved}) {
  const element = node("form", "settings-panel");
  const bar = node("div", "settings-row");
  const file = node("code", "settings-path");
  const reload = button("Refresh", refresh, "", "refresh");
  bar.append(icon("folder"), node("span", "", "Settings file"), file, reload);

  const controls = {}, badges = {};
  function field(name, title, control, help) {
    const check = control.type === "checkbox";
    const label = node("label", check ? "settings-check" : "settings-field");
    controls[name] = Object.assign(control, {name, autocomplete: "off", spellcheck: false});
    badges[name] = node("small", "settings-override");
    label.append(node("span", "", title), control);
    if (help) label.append(node("small", "", help));
    label.append(badges[name]);
    return label;
  }

  function input(type = "text", placeholder = "") {
    return Object.assign(node("input"), {type, placeholder});
  }

  function select(choices) {
    const control = node("select");
    for (const value of choices) control.append(Object.assign(node("option", "", value), {value}));
    return control;
  }

  function section(title, ...fields) {
    const group = node("fieldset", "settings-group");
    group.append(node("legend", "", title), ...fields);
    return group;
  }

  const actions = node("div", "settings-row");
  const status = node("p", "settings-status");
  status.setAttribute("role", "status");
  const save = button("Save", null, "primary");
  save.type = "submit";
  actions.append(status, save);
  element.append(bar,
    section("Forgejo",
      field("forgejo_url", "Forgejo URL", input("text", "Loopback or private LAN URL")),
      field("forgejo_provider", "Provider", select(PROVIDERS)),
      field("forgejo_repos", "Repositories", Object.assign(node("textarea"), {rows: 3}),
        "Separate owner/repo entries with commas or new lines."),
      field("forgejo_token_path", "Token file path", input(),
        "Enter the absolute path only. PATs stay in private 0600 token files and never in settings.json.")),
    section("Network",
      field("lan_viewer_url", "LAN viewer URL", input("text", "Loopback or private LAN URL")),
      field("use_mullvad_exclude", "Use mullvad-exclude", input("checkbox"),
        "Bypass the VPN for private Forgejo requests.")),
    section("Session defaults",
      field("default_harness", "Default harness", select(HARNESSES)),
      field("default_codex_profile", "Default Codex profile", input())),
    actions);

  let loaded = false, busy = false;
  let savedSnapshot = null;
  function syncControls() {
    const controller = writable();
    reload.disabled = busy;
    for (const control of [...Object.values(controls), save]) {
      // Orbit toggles every data-write control on role changes.
      if (loaded && !busy) control.dataset.write = "";
      else delete control.dataset.write;
      control.disabled = busy || !loaded || !controller;
    }
  }

  function report(message, state = "") {
    status.textContent = message;
    status.className = "settings-status" + (state ? " " + state : "");
  }

  function readValues() {
    return {
      forgejo_url: controls.forgejo_url.value.trim(),
      forgejo_provider: controls.forgejo_provider.value,
      forgejo_repos: controls.forgejo_repos.value.split(/[,\r\n]/).map(s => s.trim()).filter(Boolean),
      forgejo_token_path: controls.forgejo_token_path.value,
      use_mullvad_exclude: controls.use_mullvad_exclude.checked,
      lan_viewer_url: controls.lan_viewer_url.value.trim(),
      default_harness: controls.default_harness.value,
      default_codex_profile: controls.default_codex_profile.value.trim()
    };
  }

  function render({schema, settings, effective, overrides, path}) {
    if (schema !== 1 || !validSettings(settings) || !validSettings(effective) ||
        !Array.isArray(overrides) || typeof path !== "string") throw Error();
    file.textContent = path;
    for (const [key, control] of Object.entries(controls)) {
      const value = settings[key];
      if (control.type === "checkbox") control.checked = value;
      else control.value = Array.isArray(value) ? value.join("\n") : value;
      const current = effective[key];
      const display = Array.isArray(current) ? current.join(", ") : String(current);
      badges[key].textContent = overrides.includes(key) ? "Env override: " + (display || "(empty)") : "";
    }
    // Compare against the saved fields, never the environment overrides.
    savedSnapshot = readValues();
  }

  async function update(payload) {
    if (busy) return;
    busy = true;
    if (!payload) loaded = false;
    syncControls();
    report(payload ? "Saving settings…" : "Loading settings…");
    let result;
    try {
      result = payload ? await request("/api/settings", payload, "PATCH") : await request("/api/settings");
      render(result);
      loaded = true;
      if (!writable()) report("Read-only. Only controllers can save settings.");
      else {
        const hint = result.overrides.length ? " Environment overrides take precedence." : "";
        report((payload ? "Settings saved." : "Settings loaded.") + hint, payload ? "settings-saved" : "");
      }
    } catch {
      report(payload ? "Could not save settings. Check the values and try again."
        : "Could not load settings. Refresh to retry.", "error");
      return;
    } finally {
      busy = false;
      syncControls();
    }
    if (payload) onSaved?.(result);
  }

  function refresh() {
    return update();
  }

  element.oninput = () => report("Unsaved changes.");
  element.onsubmit = event => {
    event.preventDefault();
    if (busy || !loaded) return;
    if (!writable()) {
      syncControls();
      report("Read-only. Only controllers can save settings.");
      return;
    }
    const current = readValues();
    const patch = {};
    for (const key of Object.keys(current)) {
      if (!savedSnapshot || !sameValue(current[key], savedSnapshot[key])) patch[key] = current[key];
    }
    if (Object.keys(patch).length === 0) return report("No changes to save.");
    const message = validationMessage({...savedSnapshot, ...patch});
    if (message) return report(message, "error");
    return update(patch);
  };
  syncControls();
  return {element, refresh};
}
