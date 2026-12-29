// Markdown supplies project paths only. The caller owns all navigation and image URLs.
const unsafeChars = /[\\\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]/;
const privateNames = new Set([
  ".git", ".git-credentials", "credentials.json", "gcp-sa.json", "google.env", "id_rsa", "id_ed25519",
]);

export function resolveRelativeProjectPath(currentFilePath, rawTarget) {
  if (typeof currentFilePath !== "string" || typeof rawTarget !== "string" ||
      currentFilePath.startsWith("/") || currentFilePath.includes(":") ||
      unsafeChars.test(currentFilePath) || unsafeChars.test(rawTarget)) return null;
  let target;
  try {
    target = decodeURIComponent(rawTarget.trim());
  } catch {
    return null;
  }
  // A numeric scheme payload can look like a line jump. Only accept :line on
  // unambiguous paths such as app.js:42 or ./README:42.
  if (!target || target.trim() !== target || target.startsWith("/") || unsafeChars.test(target) ||
      /%[a-f\d]{2}/i.test(target) || /^[a-z][a-z\d+-]*:/i.test(target)) return null;

  const fragment = target.match(/(?:#L(\d+)(?:-L(\d+))?|:(\d+))$/i);
  let line = null;
  if (fragment) {
    line = Number(fragment[1] || fragment[3]);
    if (!Number.isSafeInteger(line) || line < 1) return null;
    if (fragment[2] && (!Number.isSafeInteger(Number(fragment[2])) || Number(fragment[2]) < line)) return null;
    target = target.slice(0, fragment.index);
  }
  if (!target || /[:?#]/.test(target)) return null;

  const directory = currentFilePath.slice(0, currentFilePath.lastIndexOf("/") + 1);
  const parts = [];
  for (const part of (directory + target).split("/")) {
    if (!part || part === ".") continue;
    if (part === "..") {
      if (!parts.length) return null;
      parts.pop();
      continue;
    }
    const name = part.toLowerCase();
    if (privateNames.has(name) || name.startsWith(".env") || /\.(?:key|pem|p12|pfx|token)$/.test(name)) return null;
    parts.push(part);
  }
  return parts.length ? {path: parts.join("/"), line} : null;
}

function sameOriginImage(src) {
  if (typeof src !== "string" || !src || src.trim() !== src || unsafeChars.test(src) || src.startsWith("//")) return false;
  if (src.startsWith("/")) return true;
  try {
    const url = new URL(src, globalThis.location.origin);
    return /^https?:$/.test(url.protocol) && url.origin === globalThis.location.origin &&
      !url.username && !url.password;
  } catch {
    return false;
  }
}

// Consume code and literal tags as units, including quoted attributes. Their
// contents must never become Markdown controls.
const inlineToken = new RegExp([
  /`[^`\n]+`/,
  /<[a-zA-Z!?/](?:[^<>"']|"[^"]*"|'[^']*')*>/,
  /!?\[([^\[\]\n]*)\]\(([^()\n]*)\)/,
  /\*\*[^*\n]+\*\*|\*[^*\n]+\*/,
  /(?<!\w)(?:__[^_\n]+__|_[^_\n]+_)(?!\w)/,
].map(pattern => pattern.source).join("|"), "g");
const fence = /^ {0,3}(`{3,}|~{3,})/;
const heading = /^ {0,3}(#{1,6})(?:\s+|$)(.*)$/;
const quote = /^ {0,3}> ?/;
const item = /^\s*(?:[-+*]|(\d+)[.)])\s+(.*)$/;
const rule = /^ {0,3}(?:-{3,}|\*{3,}|_{3,})\s*$/;

function cells(line) {
  return line.trim().replace(/^\||(?<!\\)\|$/g, "").split(/(?<!\\)\|/)
    .map(cell => cell.trim().replace(/\\\|/g, "|"));
}

export function renderMarkdown(source, {node, currentPath = "", resolveImageUrl, onOpenFile}) {
  const article = node("article", "md-viewer");

  function reference(image, label, rawTarget) {
    const target = resolveRelativeProjectPath(currentPath, rawTarget);
    if (!target) return null;
    if (image) {
      if (!/\.(?:png|jpe?g|webp|gif)$/i.test(target.path)) return null;
      const src = resolveImageUrl?.(target.path);
      if (!sameOriginImage(src)) return null;
      const img = node("img");
      img.alt = label;
      img.title = target.path;
      img.loading = "lazy";
      img.src = src;
      return img;
    }
    if (!onOpenFile) return null;
    const link = node("button", "md-link", label || target.path);
    link.type = "button";
    link.title = target.path + (target.line ? ":" + target.line : "");
    link.onclick = () => onOpenFile(target);
    if (/[/\\]|\.\w+(?:[:#]\S*)?$/.test(label.trim())) {
      const shown = resolveRelativeProjectPath(currentPath, label);
      if (label !== link.title && (shown?.path !== target.path || (shown.line && shown.line !== target.line))) {
        link.className += " md-mismatch";
        link.append(node("bdi", "", " → " + link.title));
      }
    }
    return link;
  }

  function inline(parent, text) {
    let start = 0;
    for (const match of text.matchAll(inlineToken)) {
      const [token, label, target] = match;
      if (start < match.index) parent.append(node("span", "", text.slice(start, match.index)));
      let el;
      if (target !== undefined) {
        el = reference(token.startsWith("!"), label, target);
      } else if (token.startsWith("`")) {
        el = node("code", "", token.slice(1, -1));
      } else if (!token.startsWith("<")) {
        const bold = token[0] === token[1];
        el = bold ? node("strong", "", token.slice(2, -2)) : node("em", "", token.slice(1, -1));
      }
      parent.append(el || node("span", "", token));
      start = match.index + token.length;
    }
    if (start < text.length) parent.append(node("span", "", text.slice(start)));
    return parent;
  }

  const lines = source.replace(/<!--[\s\S]*?(?:-->|$)/g, "").split(/\r\n?|\n/);
  let i = 0;

  let paragraph = [];
  function flush() {
    if (paragraph.length) article.append(inline(node("p"), paragraph.join("\n")));
    paragraph = [];
  }

  function table() {
    if (!lines[i].includes("|") || !lines[i + 1]?.includes("|")) return false;
    const headers = cells(lines[i]), separators = cells(lines[i + 1]);
    if (headers.length !== separators.length || !separators.every(s => /^:?-+:?$/.test(s))) return false;
    flush();
    const align = separators.map(s => s.endsWith(":") ? (s.startsWith(":") ? "md-center" : "md-right") : "");
    function row(values, tag) {
      const tr = node("tr");
      values.slice(0, headers.length).forEach((value, index) => {
        tr.append(inline(node(tag, align[index]), value));
      });
      return tr;
    }
    const el = node("table"), head = node("thead"), body = node("tbody");
    head.append(row(headers, "th"));
    i += 2;
    while (lines[i]?.includes("|")) body.append(row(cells(lines[i++]), "td"));
    el.append(head, body);
    const wrapper = node("div", "md-table");
    wrapper.append(el);
    article.append(wrapper);
    return true;
  }

  while (i < lines.length) {
    const line = lines[i];
    const opening = line.match(fence), title = line.match(heading), first = line.match(item);
    if (line.trim() && !opening && !title && !first && !quote.test(line) && !rule.test(line)) {
      if (table()) continue;
      paragraph.push(line);
      i++;
      continue;
    }
    flush();
    i++;
    if (opening) {
      const code = [];
      while (i < lines.length) {
        const next = lines[i++];
        const closing = next.match(/^ {0,3}(`{3,}|~{3,})\s*$/);
        if (closing && closing[1].startsWith(opening[1])) break;
        code.push(next);
      }
      const pre = node("pre");
      pre.append(node("code", "", code.join("\n")));
      article.append(pre);
    } else if (title) {
      article.append(inline(node("h" + title[1].length), title[2]));
    } else if (rule.test(line)) {
      article.append(node("hr"));
    } else if (quote.test(line)) {
      const content = [line.replace(quote, "")];
      while (quote.test(lines[i])) content.push(lines[i++].replace(quote, ""));
      article.append(inline(node("blockquote"), content.join("\n")));
    } else if (first) {
      const ordered = !!first[1];
      const list = node(ordered ? "ol" : "ul");
      if (ordered) list.start = Number(first[1]);
      list.append(inline(node("li"), first[2]));
      let next;
      while ((next = lines[i]?.match(item)) && !!next[1] === ordered) {
        list.append(inline(node("li"), next[2]));
        i++;
      }
      article.append(list);
    }
  }
  flush();
  return article;
}
