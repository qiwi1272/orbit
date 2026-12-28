// The daemon scopes all paths and supplies bounded, redacted preview text.
function fileSize(bytes) {
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let unit = 0;
  while (bytes >= 1024 && unit < units.length - 1) {
    bytes /= 1024;
    unit++;
  }
  return `${Number(bytes.toFixed(1))} ${units[unit]}`;
}

export function createFilesPanel({request, node, icon, button, project, initialWorktree = ""}) {
  const element = node("section", "files-panel");
  const toolbar = node("div", "files-toolbar");
  const badge = node("span", "files-scope");
  const toggle = node("label", "files-hidden");
  const hidden = node("input");
  hidden.type = "checkbox";
  hidden.onchange = () => list(directory);
  toggle.append(hidden, node("span", "", "Show hidden"));
  toolbar.append(icon("folder"), node("h3", "", project?.name), badge, toggle,
    button("Refresh", refresh, "", "refresh"));

  const crumbs = node("nav", "files-crumbs");
  crumbs.setAttribute("aria-label", "File path");
  const panes = node("div", "files-panes");
  const browser = node("section", "files-browser");
  const status = node("p", "files-status");
  status.setAttribute("role", "status");
  const rows = node("ul", "files-list");
  rows.setAttribute("aria-label", "Directory entries");
  browser.append(status, rows);

  const preview = node("section", "files-preview");
  preview.setAttribute("aria-label", "File preview");
  const details = node("div", "files-details");
  details.setAttribute("aria-live", "polite");
  const body = node("div", "files-body");
  preview.append(details, body);
  panes.append(browser, preview);
  element.append(toolbar, crumbs, panes);

  // A new listing removes all rows and invalidates any preview from the old one.
  let generation = 0, scope = initialWorktree, directory = "", selected = "";
  const files = new Map();

  function renderPath() {
    badge.textContent = scope ? `Worktree: ${scope}` : "Project root";
    const parts = directory ? directory.split("/") : [];
    crumbs.replaceChildren();
    for (const [index, label] of ["Root", ...parts].entries()) {
      const path = parts.slice(0, index).join("/");
      const crumb = button(label, () => list(path), "files-crumb");
      if (index === parts.length) crumb.setAttribute("aria-current", "location");
      if (index) crumbs.append(node("span", "", "/"));
      crumbs.append(crumb);
    }
  }

  function query(path) {
    const params = new URLSearchParams();
    if (path) params.set("path", path);
    if (scope) params.set("worktree", scope);
    return params;
  }

  function row({kind, path, name, size, git_status}) {
    const item = node("li");
    const dir = kind === "dir";
    let entry;
    if (dir || kind === "file") {
      entry = button("", () => dir ? list(path) : showFile(path), "files-entry");
      entry.append(icon(dir ? "folder" : "board"));
      if (!dir) files.set(path, entry);
    } else {
      entry = node("div", "files-entry files-link");
    }
    entry.append(node("span", "files-name", name));
    if (git_status) {
      const git = node("span", "files-git", git_status);
      git.title = "Git status";
      entry.append(git);
    }
    if (!dir) entry.append(node("small", "", kind === "file" ? fileSize(size) : "Symlink"));
    item.append(entry);
    return item;
  }

  function message(text, error = false) {
    const line = node("p", error ? "error" : "", text);
    if (error) line.setAttribute("role", "alert");
    body.replaceChildren(line);
  }

  async function showFile(path) {
    const version = ++generation;
    files.get(selected)?.removeAttribute("aria-current");
    selected = path;
    files.get(path)?.setAttribute("aria-current", "true");
    details.replaceChildren(node("code", "files-path", path));
    message("Loading preview…");
    try {
      const data = await request(`/api/projects/${project.id}/file-preview?${query(path)}`);
      if (version !== generation) return;
      details.append(node("span", "", fileSize(data.size)));
      let truncated = data.truncated;
      if (data.binary) {
        message("Binary file — preview unavailable");
      } else {
        // Keep the DOM bounded even if a host exceeds the default 64 KiB limit.
        const {read} = new TextEncoder().encodeInto(data.content, new Uint8Array(65536));
        truncated = truncated || read < data.content.length;
        details.append(node("span", "", `${data.lines} line${data.lines === 1 ? "" : "s"}`));
        const pre = node("pre", "", data.content.slice(0, read));
        pre.tabIndex = 0;
        body.replaceChildren(pre);
      }
      if (truncated) details.append(node("span", "files-truncated", "Truncated"));
    } catch (error) {
      if (version !== generation) return;
      const blocked = error?.status === 403 || /sensitive file|\b403\b/i.test(error?.message);
      message(blocked ? "Sensitive file preview blocked." : "File preview unavailable.", true);
    }
  }

  async function list(path, file = "") {
    const version = ++generation;
    directory = path;
    selected = file;
    renderPath();
    files.clear();
    rows.replaceChildren();
    details.replaceChildren(node("strong", "", "Preview"));
    message("Select a file to preview it.");
    if (!project || !/^[1-9]\d*$/.test(project.id)) {
      status.textContent = "Select a project to browse files.";
      return;
    }
    status.textContent = "Loading directory…";
    const params = query(path);
    if (hidden.checked) params.set("include_hidden", "1");
    const suffix = params.toString();
    try {
      const data = await request(`/api/projects/${project.id}/files${suffix ? "?" + suffix : ""}`);
      if (version !== generation) return;
      const count = data.entries.length;
      rows.replaceChildren(...data.entries.map(row));
      status.textContent = count ? `${count} ${count === 1 ? "entry" : "entries"}` : "Empty directory.";
      if (data.truncated) status.append(node("span", "files-truncated", "Listing truncated"));
      if (file) {
        const entry = data.entries.find(item => item.path === file);
        // Explicit jumps can refer to a hidden file or one beyond the listing limit.
        if (entry?.kind === "file" || (!entry && (data.truncated || file.split("/").pop().startsWith(".")))) {
          return showFile(file);
        }
        selected = "";
        message("File preview unavailable.", true);
      }
    } catch (error) {
      if (version !== generation) return;
      // openPath can receive a file without a preceding listing. The workspace
      // client forwards the daemon's directory error as a plain Error.
      if (path && !file && error?.message === "Expected a directory without symlinks.") {
        return list(path.split("/").slice(0, -1).join("/"), path);
      }
      status.textContent = "Directory unavailable. Refresh to retry.";
    }
  }

  function refresh() {
    return list(directory, selected);
  }

  function openPath(relPath = "", worktree = initialWorktree) {
    if (!relPath.startsWith("/")) {
      relPath = relPath.split("/").filter(part => part && part !== ".").join("/");
    }
    if (worktree === scope && files.has(relPath)) return showFile(relPath);
    scope = worktree;
    return list(relPath);
  }

  renderPath();
  return {element, refresh, openPath};
}
