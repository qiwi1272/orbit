import {renderMarkdown} from "/static/md_viewer.js";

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

export function createFilesPanel({request, node, icon, button, project, initialWorktree = "", apiPrefix = () => ""}) {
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
  let generation = 0, scope = initialWorktree, directory = "", selected = "", selectedLine = null;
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

  function modes(label, first, second, select, initial = false) {
    const group = node("div", "files-modes");
    group.setAttribute("role", "group");
    group.setAttribute("aria-label", label);
    const left = button(first, () => choose(false)), right = button(second, () => choose(true));
    function choose(alternate) {
      left.setAttribute("aria-pressed", String(!alternate));
      right.setAttribute("aria-pressed", String(alternate));
      select(alternate);
    }
    group.append(left, right);
    details.append(group);
    choose(initial);
  }

  function imageUrl(path) {
    // JSON requests are prefixed by request(). Browser image loads bypass it.
    const prefix = apiPrefix();
    if (prefix !== "" && !/^\/(?!\/)[^\\\s?#]+$/.test(prefix)) return null;
    return `${prefix}/api/projects/${project.id}/file-raw?${query(path)}`;
  }

  function showImage(path) {
    const src = imageUrl(path);
    if (!src) return message("Image preview unavailable.", true);
    const viewport = node("div", "files-image");
    viewport.tabIndex = 0;
    const img = node("img");
    img.alt = img.title = path;
    const dimensions = node("span");
    img.onload = () => {
      dimensions.textContent = `${img.naturalWidth} × ${img.naturalHeight} px`;
    };
    img.onerror = () => viewport.replaceChildren(node("p", "error", "Image preview unavailable."));
    const open = node("a", "files-open-image", "Open image");
    open.href = img.src = src;
    open.target = "_blank";
    open.rel = "noopener noreferrer";
    open.title = path;
    viewport.append(img);
    body.replaceChildren(viewport);
    details.append(dimensions);
    modes("Image zoom", "Fit", "100%", full => {
      viewport.className = full ? "files-image" : "files-image files-fit";
    });
    details.append(open);
  }

  function showSource(content, line) {
    const pre = node("pre");
    pre.tabIndex = 0;
    let mark;
    if (line) {
      // Preserve the original separators and use only three nodes even for long previews.
      const parts = content.split(/(\r\n?|\n)/);
      const index = (line - 1) * 2;
      if (index < parts.length && (parts[index] || index < parts.length - 1)) {
        mark = node("mark", "files-line", parts[index]);
        mark.title = `Line ${line}`;
        pre.append(node("span", "", parts.slice(0, index).join("")), mark,
          node("span", "", parts.slice(index + 1).join("")));
      }
    }
    if (!mark) pre.textContent = content;
    body.replaceChildren(pre);
    mark?.scrollIntoView?.({block: "center", inline: "nearest"});
  }

  function showText(path, content, line) {
    if (!/\.(md|markdown)$/i.test(path)) return showSource(content, line);
    modes("Markdown view", "Rendered", "Raw", raw => {
      if (raw) return showSource(content, line);
      const article = renderMarkdown(content, {
        node, currentPath: path, resolveImageUrl: imageUrl,
        onOpenFile: target => openPath(target.path, scope, {line: target.line}),
      });
      article.tabIndex = 0;
      body.replaceChildren(article);
    }, line !== null);
  }

  async function showFile(path, line = null) {
    const version = ++generation;
    files.get(selected)?.removeAttribute("aria-current");
    selected = path;
    selectedLine = line;
    files.get(path)?.setAttribute("aria-current", "true");
    const name = node("code", "files-path", path);
    name.title = path;
    details.replaceChildren(name);
    message("Loading preview…");
    try {
      const data = await request(`/api/projects/${project.id}/file-preview?${query(path)}`);
      if (version !== generation) return;
      details.append(node("span", "", fileSize(data.size)));
      if (data.image === true) return showImage(path);
      let truncated = data.truncated;
      if (data.binary) {
        message("Binary file — preview unavailable");
      } else {
        // Keep the DOM bounded even if a host exceeds the default 64 KiB limit.
        const {read} = new TextEncoder().encodeInto(data.content, new Uint8Array(65536));
        truncated = truncated || read < data.content.length;
        details.append(node("span", "", `${data.lines} line${data.lines === 1 ? "" : "s"}`));
        const outside = line > data.lines;
        if (line) details.append(node("span", "files-line-number",
          outside ? `Line ${line} outside preview` : `Line ${line}`));
        showText(path, data.content.slice(0, read), outside ? null : line);
      }
      if (truncated) details.append(node("span", "files-truncated", "Truncated"));
    } catch (error) {
      if (version !== generation) return;
      const blocked = error?.status === 403 || /sensitive file|\b403\b/i.test(error?.message);
      message(blocked ? "Sensitive file preview blocked." : "File preview unavailable.", true);
    }
  }

  async function list(path, file = "", line = null) {
    const version = ++generation;
    directory = path;
    selected = file;
    selectedLine = line;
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
          return showFile(file, line);
        }
        selected = "";
        message("File preview unavailable.", true);
      }
    } catch (error) {
      if (version !== generation) return;
      // openPath can receive a file without a preceding listing. The workspace
      // client forwards the daemon's directory error as a plain Error.
      if (path && !file && error?.message === "Expected a directory without symlinks.") {
        return list(path.split("/").slice(0, -1).join("/"), path, line);
      }
      status.textContent = "Directory unavailable. Refresh to retry.";
    }
  }

  function refresh() {
    return list(directory, selected, selectedLine);
  }

  function openPath(relPath = "", worktree = initialWorktree, {line = null} = {}) {
    if (!Number.isSafeInteger(line) || line < 1) line = null;
    if (!relPath.startsWith("/")) {
      relPath = relPath.split("/").filter(part => part && part !== ".").join("/");
    }
    if (worktree === scope && files.has(relPath)) return showFile(relPath, line);
    scope = worktree;
    return list(relPath, "", line);
  }

  renderPath();
  return {element, refresh, openPath};
}
