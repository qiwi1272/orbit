// Match complete terminal tokens. Searching for a filename inside a rejected
// token would also link the tail of a remote URL or a parent traversal.
const FILE_PREFIX = /^file:\/{2}(?=\/[^/])/;
const LOCATION = /:(\d+)$|#L(\d+)(?:-L(\d+))?$/;
const CONTROL = /[\x00-\x08\x0a-\x1f\x7f-\x9f]/;
const BLOCKED = new Set([
  ".", "..", ".git", ".orbit-worktrees", ".git-credentials", "credentials.json", "gcp-sa.json",
  "google.env", "id_rsa", "id_ed25519"
]);

function safePart(part) {
  if (!/^[\p{L}\p{M}\p{N}._+ -]+$/u.test(part) || part.trim() !== part) return false;
  const name = part.toLowerCase();
  return !BLOCKED.has(name) && !name.startsWith(".env") && !/\.(?:key|pem|p12|pfx|token)$/.test(name);
}

function directoryPrefix(root) {
  if (typeof root !== "string" || !root.startsWith("/") || CONTROL.test(root) ||
      root.includes("\\") || /\/(?:\.{1,2}|\.git)(?:\/|$)/i.test(root)) return null;
  return root.endsWith("/") ? root : root + "/";
}

function resolveToken(text, roots, worktree) {
  const location = LOCATION.exec(text);
  let path = text, line = null;
  if (location) {
    path = text.slice(0, location.index);
    line = Number(location[1] ?? location[2]);
    const last = Number(location[3] ?? line);
    if (!Number.isSafeInteger(line) || line < 1 || !Number.isSafeInteger(last) || last < line) return null;
  }

  if (FILE_PREFIX.test(path)) {
    // Decode once, without URL normalization that would silently resolve "..".
    if (/%2f/i.test(path)) return null;
    try {
      path = decodeURIComponent(path.replace(FILE_PREFIX, ""));
    } catch {
      return null;
    }
    const root = roots.find(entry => path.startsWith(entry.prefix));
    if (!root) return null;
    path = path.slice(root.prefix.length);
    worktree = root.worktree;
  } else {
    // Bare words in terminal output are usually prose.
    if (!path.includes("/") && !/\.[\p{N}_+-]*\p{L}[\p{L}\p{N}_+-]*$/u.test(path) &&
        !/^(?:Makefile|Dockerfile|LICENSE|README)$/.test(path)) return null;
    if (path.startsWith("./")) path = path.slice(2);
  }
  if (!path.split("/").every(safePart)) return null;
  return {path, worktree, line};
}

// Offsets are zero-based, end-exclusive UTF-16 indices into the unmodified text.
// A relative path belongs to the active checkout. A file URL names its own root.
export function findProjectLinks(lineText, {projectRoot, worktreePath = null, worktreeName} = {}) {
  if (typeof lineText !== "string" || CONTROL.test(lineText)) return [];
  const project = directoryPrefix(projectRoot), checkout = directoryPrefix(worktreePath);
  const worktree = worktreeName || (checkout ? checkout.split("/").at(-2) : "");
  const roots = [{prefix: project, worktree: ""}, {prefix: checkout, worktree}]
    .filter(entry => entry.prefix).sort((a, b) => b.prefix.length - a.prefix.length);
  if (!roots.length) return [];

  const links = [];
  for (const token of lineText.matchAll(/\S+/g)) {
    let start = token.index, end = start + token[0].length;
    while (start < end && "([{<'\"\x60".includes(lineText[start])) start++;
    while (start < end && ")]}>'\"\x60,;:.!".includes(lineText[end - 1])) end--;
    const text = lineText.slice(start, end);
    const target = resolveToken(text, roots, worktree);
    if (target) links.push({start, end, ...target, text});
  }
  return links;
}

// xterm asks for one physical row, but a URL can wrap before a path-like
// suffix. Only consider complete logical lines, bounding work on long output.
const MAX_ROWS = 32;

function readLine(buffer, y) {
  let row = y, line = buffer?.getLine(row - 1);
  if (!line) return null;
  while (line.isWrapped) {
    if (row === 1 || y - row >= MAX_ROWS) return null;
    row--;
    line = buffer.getLine(row - 1);
    if (!line) return null;
  }

  const first = row, cells = [];
  let text = "";
  do {
    if (row - first >= MAX_ROWS) return null;
    if (!line.getCell) return {text: line.translateToString(true)};
    const next = buffer.getLine(row);
    for (let i = 0; i < line.length; i++) {
      const cell = line.getCell(i), width = cell.getWidth();
      if (!width) continue;
      // A wide glyph wrapping to the next row leaves one empty padding cell.
      // Unlike a printed space it must not split a token.
      if (i === line.length - 1 && !cell.getChars() && next?.isWrapped && next.getCell(0).getWidth() === 2) continue;
      // The vendored xterm already marks OSC-8 cells. Keep an unmatchable
      // placeholder so a label can never become a plain path or join two paths.
      const chars = cell.extended?.urlId ? "\uFFFC" : cell.getChars() || " ";
      text += chars;
      for (let j = 0; j < chars.length; j++) cells.push({x: i + 1, y: row, endX: i + width});
    }
    line = next;
    row++;
  } while (line?.isWrapped);
  return {text, cells};
}

// Pass terminal when using terminal.registerLinkProvider(provider), or use
// terminal.loadAddon(provider) to supply the terminal and manage registration.
export function createTerminalLinkProvider({terminal, getProject, getWorktreeName, getWorktreePath, onOpenFile}) {
  let registration;
  return {
    activate(term) {
      terminal = term;
      registration = term.registerLinkProvider(this);
    },
    dispose() {
      registration?.dispose();
      terminal = null;
    },
    provideLinks(y, callback) {
      const project = getProject();
      const row = project && readLine(terminal?.buffer.active, y);
      if (!row) return callback([]);
      const {id, root_path: projectRoot} = project;
      const worktreePath = getWorktreePath?.(), worktreeName = getWorktreeName?.();
      const matches = findProjectLinks(row.text, {projectRoot, worktreePath, worktreeName});
      const links = [];
      for (const {start, end, text, path, line, worktree} of matches) {
        // xterm uses one-based, inclusive cell coordinates, including wide glyphs.
        const left = row.cells?.[start] ?? {x: start + 1, y};
        const right = row.cells?.[end - 1] ?? {endX: end, y};
        if (left.y > y || right.y < y) continue;
        links.push({
          text,
          range: {start: {x: left.x, y: left.y}, end: {x: right.endX, y: right.y}},
          activate(event) {
            if (!terminal || !(event.ctrlKey || event.metaKey)) return;
            // xterm can cache a hovered link across a change of project or checkout.
            const current = getProject();
            if (current?.id !== id || current?.root_path !== projectRoot ||
                getWorktreePath?.() !== worktreePath || getWorktreeName?.() !== worktreeName) return;
            onOpenFile({path, worktree, line});
          }
        });
      }
      callback(links);
    }
  };
}
