"""Offline asset, route and interaction checks for the read-only file browser."""
import base64
import os
from pathlib import Path
import re
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "web/files_ui.js"
MARKDOWN = ROOT / "web/md_viewer.js"
CSS = ROOT / "web/files_ui.css"
NODE = shutil.which("node")
NODE_ENV = os.environ.copy()
if not NODE:
    # The codium shell launcher starts the editor. Run the bundled binary directly.
    codium = Path(shutil.which("codium") or "/usr/share/codium/bin/codium").resolve()
    binary = codium.parent.parent / "codium"
    if binary.is_file() and os.access(binary, os.X_OK):
        NODE = str(binary)
        NODE_ENV["ELECTRON_RUN_AS_NODE"] = "1"


class FilesAssets(unittest.TestCase):
    def test_static_assets_are_safe_and_self_contained(self):
        for asset in (JS, MARKDOWN, CSS):
            with self.subTest(asset=asset.name):
                source = asset.read_text(encoding="utf-8")
                self.assertNotRegex(source, r"(?i)\b(?:innerHTML|outerHTML|insertAdjacentHTML|"
                                            r"""document\s*(?:\??\.\s*|\[\s*['"])write(?:ln)?|srcdoc)\b""")
                if asset != CSS:
                    self.assertNotRegex(source, r"\b(?:fetch|XMLHttpRequest|WebSocket|eval|localStorage|sessionStorage|"
                                                r"POST|DELETE|PUT|PATCH|contentEditable)\b")
                    # The same-origin check uses the URL constructor and rejects "//".
                    source = source.replace('new URL(', '(').replace('"//"', '""')
                self.assertNotRegex(source, r"(?i)[a-z][a-z\d+.-]*://|//[^\s/]|@import\b|\burl\s*\(")
        js = JS.read_text(encoding="utf-8")
        self.assertRegex(js, r"\bexport function createFilesPanel\(")
        self.assertIn('from "/static/md_viewer.js"', js)

    def test_only_file_browser_get_routes(self):
        contract = (ROOT / "docs/orbitd-contract.md").read_text(encoding="utf-8")
        routes = set(re.findall(r"`GET (/api/[^?\s`]+)`", contract))
        js = JS.read_text(encoding="utf-8").replace("${project.id}", "<id>")
        used = re.findall(r"/api/[\w/<>-]+", js)
        raw = "/api/projects/<id>/file-raw"
        self.assertCountEqual(used, ["/api/projects/<id>/files", "/api/projects/<id>/file-preview", raw])
        self.assertTrue(set(used) <= routes | {raw})
        self.assertEqual(js.count("/api/"), len(used))
        self.assertNotIn("/api/", MARKDOWN.read_text(encoding="utf-8"))

    def test_responsive_bounded_panes(self):
        css = CSS.read_text(encoding="utf-8")
        for token in (".files-panes", ".files-list", ".files-preview", "grid-template-columns",
                      "@container", "overflow: auto", "max-height:", "var(--mono)", "white-space: pre"):
            self.assertIn(token, css)


HARNESS = r"""
    import assert from "node:assert/strict";
    globalThis.location = new URL("https://orbit.test/");
    function node(tag, className = "", text = "") {
      return {
        tag, className, children: [],
        append(...items) { this.children.push(...items); },
        replaceChildren(...items) { text = ""; this.children = items; },
        get textContent() { return text + this.children.map(el => el.textContent).join(""); },
        set textContent(value) { this.children = []; text = String(value); },
        setAttribute(key, value) { this[key] = String(value); },
        removeAttribute(key) { delete this[key]; },
        scrollIntoView(options) { this.scrolled = options; },
      };
    }
    function button(label, onclick, cls, symbol, write) {
      assert.ok(!write, "observer controls only");
      return Object.assign(node("button", cls, label), {onclick});
    }
    const calls = [], replies = [];
    function request(...args) {
      calls.push(args);
      const result = replies.shift();
      if (result instanceof Error) throw result;
      return result;
    }
    function expectCall(route, params = {}) {
      const args = calls.shift();
      assert.equal(args.length, 1, "request(path) must use the host's default GET");
      const [path, query, extra] = args[0].split("?");
      assert.equal(path, "/api/projects/7/" + route);
      assert.equal(extra, undefined);
      assert.ok(!args[0].includes("#"));
      assert.deepEqual([...new URLSearchParams(query)].sort(), Object.entries(params).sort());
    }
    function pending() {
      let resolve, reject;
      replies.push(new Promise((yes, no) => { resolve = yes; reject = no; }));
      return {resolve, reject};
    }
    const project = {id: 7, name: "Space <lab>"};
    const helpers = {node, button, icon: () => node("svg"), project, request};
    const entry = (path, kind = "file", git_status = null, size = 1536) =>
      ({name: path.split("/").pop(), path, kind, size, git_status});
    const listing = (...entries) => ({root: "/private/root", entries, truncated: false});
    const preview = (content, lines = 1) =>
      ({content, size: content.length, lines, truncated: false, binary: false});
    const all = el => [el, ...el.children.flatMap(all)];
    const tag = (el, name) => all(el).filter(child => child.tag === name);
    const find = (el, cls) => all(el).find(child => child.className.split(" ").includes(cls));
    const click = (el, label) => tag(el, "button").find(b => b.textContent === label).onclick();
    const row = (el, name) => tag(find(el, "files-list"), "li")
      .find(li => find(li, "files-name").textContent === name).children[0];
    const crumbs = el => tag(tag(el, "nav")[0], "button").map(b => b.textContent);
    const text = el => find(el, "files-preview").textContent;
"""


@unittest.skipUnless(NODE, "Node.js or VSCodium is required")
class FilesBehavior(unittest.TestCase):
    def run_module(self, script="", *, check=None):
        # Feed an ES module on stdin so older Node versions need no package.json.
        args = [NODE, "--input-type=module"]
        if check:
            args.append("--check")
            source = check.read_text(encoding="utf-8")
        else:
            # Map the browser's static import to the real local module, without an HTTP server.
            def module_url(content):
                return "data:text/javascript;base64," + base64.b64encode(content).decode("ascii")

            markdown = module_url(MARKDOWN.read_bytes())
            panel = module_url(JS.read_bytes().replace(b"/static/md_viewer.js", markdown.encode("ascii")))
            source = (f'import {{renderMarkdown, resolveRelativeProjectPath}} from "{markdown}";\n'
                      f'import {{createFilesPanel}} from "{panel}";\n')
            source += HARNESS + script + """
                assert.deepEqual(calls, [], "unexpected request");
                assert.deepEqual(replies, [], "unused response");
            """
        result = subprocess.run(args, env=NODE_ENV, input=source, cwd=ROOT, text=True,
                                capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_syntax(self):
        for asset in (JS, MARKDOWN):
            with self.subTest(asset=asset.name):
                self.run_module(check=asset)

    def test_markdown_resolves_relative_paths_and_source_lines(self):
        self.run_module(r"""
            for (const [current, target, path, line] of [
              ["", "./README.md", "README.md", null],
              ["docs/guide.md", "./more/../index.md", "docs/index.md", null],
              ["docs/guide.md", "../assets/π%20chart.PNG", "assets/π chart.PNG", null],
              ["docs/a/guide.md", "../../lib/run.py#L42", "lib/run.py", 42],
              ["docs/guide.md", "bin/app.js#L10-L20", "docs/bin/app.js", 10],
              ["docs/guide.md", "app.js:42", "docs/app.js", 42],
              ["docs/guide.md", "./README:2", "docs/README", 2],
            ]) {
              assert.deepEqual(resolveRelativeProjectPath(current, target), {path, line}, target);
            }
        """)

    def test_markdown_rejects_external_unsafe_and_sensitive_targets(self):
        self.run_module(r"""
            const currentPath = "docs/guide.md";
            const unsafe = [
              "http://outside.test/x.png", "HTTPS://orbit.test/x.png", "//outside.test/x.png",
              "javascript:42", "JaVaScRiPt:alert", "data:image/png;base64,x", "vbscript:msgbox",
              "file:///etc/hosts", "mailto:user@example.test", "ftp://outside.test/x.png", "tel:123",
              "/etc/hosts", "C:/outside.txt", "..\\escape.png", "../../escape.png", "./../../bad",
              "%2F%2Foutside.test/x.png", "%2e%2e/%2e%2e/x.png", "file%3A/x", "x%5Cy.png",
              "%2", "%252e%252e/x", "a%00b", "x%0ay", "a%3Ab", "a\u202eb", "a?path=xyz",
              "x.md#L0", "x.md#L4-L2", "x.md:9007199254740992", "x.md#L1-L9007199254740992",
              ".git/config", "../.GIT/objects/1", "%2egit/HEAD", ".env", "../.env.local", ".envrc",
              "key.pem", "private.KEY#L4", "dir/gcp-sa.json", "GOOGLE.ENV", "credentials.json",
              "id_rsa", "../id_ed25519:2", ".git-credentials", "a.p12", "a.pfx", "a.token",
            ];
            for (const target of unsafe) {
              assert.equal(resolveRelativeProjectPath(currentPath, target), null, target);
            }
            const doc = renderMarkdown(unsafe.map(t => `[link](${t}) ![img](${t})`).join("\n\n"), {
              node, currentPath, onOpenFile: assert.fail, resolveImageUrl: assert.fail,
            });
            assert.ok(all(doc).every(el => !el.onclick && !el.href && !el.src));
            assert.equal(tag(doc, "img").length, 0);
        """)

    def test_markdown_blocks_inlines_and_tables(self):
        self.run_module(r"""
            const doc = renderMarkdown([
              ...Array.from({length: 6}, (_, i) => "#".repeat(i + 1) + " Title " + (i + 1)),
              "", "A **strong** word, *emphasis* and `inline`.", "", "Another paragraph.",
              "", "- alpha", "- beta", "", "1. first", "2. second", "", "> quoted text",
              "", "---", "", "| File | Value |", "| :--- | ---: |", "| run.py | **42** |",
              "| site.js | `7` |",
            ].join("\r\n"), {node});
            for (let n = 1; n <= 6; ++n) assert.equal(tag(doc, "h" + n)[0].textContent, "Title " + n);
            assert.match(tag(doc, "p")[0].textContent, /A strong word, emphasis and inline\./);
            assert.equal(tag(doc, "p")[1].textContent, "Another paragraph.");
            assert.equal(tag(doc, "strong")[0].textContent, "strong");
            assert.equal(tag(doc, "em")[0].textContent, "emphasis");
            assert.equal(tag(doc, "code")[0].textContent, "inline");
            assert.deepEqual(tag(tag(doc, "ul")[0], "li").map(el => el.textContent), ["alpha", "beta"]);
            assert.deepEqual(tag(tag(doc, "ol")[0], "li").map(el => el.textContent), ["first", "second"]);
            assert.equal(tag(doc, "blockquote")[0].textContent, "quoted text");
            assert.equal(tag(doc, "hr").length, 1);
            const [table] = tag(doc, "table");
            assert.deepEqual(tag(table, "th").map(el => el.textContent), ["File", "Value"]);
            assert.deepEqual(tag(table, "td").map(el => el.textContent), ["run.py", "42", "site.js", "7"]);
            assert.equal(tag(table, "strong")[0].textContent, "42");
            assert.equal(tag(table, "code")[0].textContent, "7");
        """)

    def test_markdown_comments_raw_html_and_code_are_inert(self):
        self.run_module(r"""
            const html = '<img src="x" onerror="alert(1)"><script>alert(2)</script><svg onload="alert(3)">' +
              '<img alt="a > ![x](logo.png)"\n title="[x](file.txt)">';
            const code = '# no heading\n**plain** [file](safe.txt) ![image](img.png)\n  ' + html;
            const doc = renderMarkdown([
              "before <!-- hidden", "![image](hidden.png) [file](note.md) --> after",
              "", html, "", "`![image](img.png)`", "", "```js", code, "```",
            ].join("\n"), {node, onOpenFile: assert.fail, resolveImageUrl: assert.fail});
            assert.match(doc.textContent, /before\s+after/);
            assert.doesNotMatch(doc.textContent, /hidden|note\.md|<!--|-->/);
            assert.ok(tag(doc, "p").some(p => p.textContent === html));
            assert.equal(tag(doc, "code")[0].textContent, "![image](img.png)");
            assert.equal(tag(tag(doc, "pre")[0], "code")[0].textContent.trimEnd(), code);
            for (const name of ["img", "script", "svg", "a", "button", "h1", "strong"]) {
              assert.equal(tag(doc, name).length, 0, name);
            }
            assert.ok(all(doc).every(el => !el.onclick && !el.onload && !el.onerror));
        """)

    def test_markdown_link_tooltips_and_deceptive_labels(self):
        self.run_module(r"""
            const opened = [];
            const doc = renderMarkdown("[guide](./intro.md) [good.py](../src/other.py#L3-L8)", {
              node, currentPath: "docs/README.md", onOpenFile: target => opened.push(target),
            });
            const [guide, misleading] = tag(doc, "button");
            assert.equal(guide.type, "button");
            assert.equal(guide.title, "docs/intro.md");
            assert.equal(guide.textContent, "guide");
            assert.equal(find(guide, "md-mismatch"), undefined);
            assert.match(misleading.title, /^src\/other\.py\b/);
            assert.ok(find(misleading, "md-mismatch"));
            assert.ok(misleading.textContent.includes("src/other.py"));
            assert.equal(tag(doc, "a").length, 0);
            assert.deepEqual(opened, []);
            guide.onclick();
            misleading.onclick();
            assert.deepEqual(opened, [{path: "docs/intro.md", line: null}, {path: "src/other.py", line: 3}]);
        """)

    def test_markdown_images_require_raster_path_and_same_origin_url(self):
        self.run_module(r"""
            const paths = [];
            const doc = renderMarkdown("![chart](../assets/chart.PNG) ![logo](logo.webp)", {
              node, currentPath: "docs/README.md", resolveImageUrl(path) {
                paths.push(path);
                return "/api/projects/7/file-raw?" + new URLSearchParams({path});
              },
            });
            assert.deepEqual(paths, ["assets/chart.PNG", "docs/logo.webp"]);
            const images = tag(doc, "img");
            assert.deepEqual(images.map(el => el.title), paths);
            assert.deepEqual(images.map(el => el.alt), ["chart", "logo"]);
            images.forEach((el, i) => {
              const url = new URL(el.src, location);
              assert.equal(url.origin, location.origin);
              assert.equal(url.searchParams.get("path"), paths[i]);
            });
            const local = renderMarkdown("![thumb](photo.JPEG)", {
              node, resolveImageUrl: () => location.origin + "/image",
            });
            assert.equal(tag(local, "img")[0].src, location.origin + "/image");
            const blocked = renderMarkdown("![x](x.svg) ![y](y.html) ![z](z.pdf)", {
              node, resolveImageUrl: assert.fail,
            });
            assert.equal(tag(blocked, "img").length, 0);
            for (const url of [
              null, "", "//outside.test/img.png", "/\\outside.test/img.png",
              "https://orbit.test@outside.test/img.png", "https://orbit.test:8443/img.png",
              "http://orbit.test/img.png", "https://outside.test/img.png", "javascript:alert(1)",
              "data:image/png;base64,abc", "file:///tmp/img.png", "blob:https://orbit.test/id",
            ]) {
              const rejected = renderMarkdown("![x](x.png)", {node, resolveImageUrl: () => url});
              assert.equal(tag(rejected, "img").length, 0, String(url));
            }
        """)

    def test_project_listing_order_metadata_and_inert_links(self):
        self.run_module(r"""
            const {element, refresh} = createFilesPanel(helpers);
            assert.deepEqual(calls, []);
            assert.ok(element.textContent.includes(project.name));
            assert.equal(find(element, "files-scope").textContent, "Project root");
            assert.deepEqual(crumbs(element), ["Root"]);
            replies.push({...listing(entry("src", "dir", "M"), entry("z.txt", "file", "??"),
              entry("<img>", "file", "A", 0), entry("jump", "symlink")), truncated: true});
            await refresh();
            expectCall("files");
            assert.deepEqual(tag(element, "li").map(li => find(li, "files-name").textContent),
              ["src", "z.txt", "<img>", "jump"]);
            assert.equal(tag(element, "img").length, 0);
            assert.doesNotMatch(element.textContent, /private/);
            assert.match(element.textContent, /truncated/i);
            assert.match(row(element, "z.txt").textContent, /1\.5 KiB/);
            assert.match(row(element, "<img>").textContent, /0 B/);
            for (const [name, status] of [["src", "M"], ["z.txt", "??"], ["<img>", "A"]]) {
              assert.equal(find(row(element, name), "files-git").textContent, status);
            }
            const link = row(element, "jump");
            assert.match(link.textContent, /symlink/i);
            assert.ok(all(link).every(el => !el.onclick && el.tag !== "button"));
            replies.push(listing());
            await click(element, "Refresh");
            expectCall("files");
            assert.match(element.textContent, /empty directory/i);
            assert.doesNotMatch(element.textContent, /jump|truncated/i);
        """)

    def test_scoped_navigation_hidden_filter_and_encoded_preview(self):
        self.run_module(r"""
            const worktree = "feature &x=#1", dir = "src ?+%&", sub = dir + "/β", file = sub + "/.a#&?";
            const {element, refresh, openPath} = createFilesPanel({...helpers, initialWorktree: worktree});
            replies.push(listing(entry(dir, "dir")), listing(entry(sub, "dir")), listing());
            await refresh();
            expectCall("files", {worktree});
            assert.equal(find(element, "files-scope").textContent, "Worktree: " + worktree);
            await row(element, dir).onclick();
            expectCall("files", {worktree, path: dir});
            await row(element, "β").onclick();
            expectCall("files", {worktree, path: sub});
            assert.deepEqual(crumbs(element), ["Root", dir, "β"]);
            const [toggle] = tag(element, "input");
            assert.equal(toggle.type, "checkbox");
            assert.match(element.textContent, /Show hidden/);
            toggle.checked = true;
            replies.push(listing(entry(file)));
            await toggle.onchange();
            expectCall("files", {worktree, path: sub, include_hidden: "1"});
            const content = "<script>alert(1)</script>\n[redacted]\n";
            replies.push({...preview(content, 2), size: 1048576, truncated: true});
            await row(element, ".a#&?").onclick();
            expectCall("file-preview", {path: file, worktree});
            assert.equal(tag(element, "pre")[0].textContent, content);
            assert.equal(tag(element, "script").length, 0);
            for (const part of [file, "1 MiB", "2 lines", "Truncated"]) assert.ok(text(element).includes(part));
            replies.push(listing(), listing(), listing(), listing());
            await click(element, dir);
            expectCall("files", {worktree, path: dir, include_hidden: "1"});
            assert.equal(tag(element, "pre").length, 0);
            toggle.checked = false;
            await toggle.onchange();
            expectCall("files", {worktree, path: dir});
            await click(element, "Root");
            expectCall("files", {worktree});
            await openPath("", "");
            expectCall("files");
            assert.equal(find(element, "files-scope").textContent, "Project root");
        """)

    def test_direct_jumps_refresh_and_initial_scope(self):
        self.run_module(r"""
            const {element, openPath, refresh} = createFilesPanel({...helpers, initialWorktree: "base"});
            const worktree = "other", path = "docs.v1/README";
            const parent = listing(entry(path));
            replies.push(new Error("Expected a directory without symlinks."), parent, preview("one"));
            await openPath("./docs.v1/./README", worktree);
            expectCall("files", {worktree, path});
            expectCall("files", {worktree, path: "docs.v1"});
            expectCall("file-preview", {worktree, path});
            assert.deepEqual(crumbs(element), ["Root", "docs.v1"]);
            assert.equal(row(element, "README")["aria-current"], "true");
            assert.match(find(element, "files-details").textContent, /1 line$/);
            assert.equal(tag(element, "pre")[0].textContent, "one");
            replies.push(parent, preview("two"));
            await refresh();
            expectCall("files", {worktree, path: "docs.v1"});
            expectCall("file-preview", {worktree, path});
            assert.equal(tag(element, "pre")[0].textContent, "two");
            replies.push(preview("", 0));
            await openPath(path, worktree);
            expectCall("file-preview", {worktree, path});
            assert.match(text(element), /0 B.*0 lines/);
            assert.equal(tag(element, "pre")[0].textContent, "");
            replies.push(listing());
            await openPath();
            expectCall("files", {worktree: "base"});
            assert.deepEqual(crumbs(element), ["Root"]);
            assert.equal(find(element, "files-scope").textContent, "Worktree: base");
            assert.doesNotMatch(text(element), /README/);
        """)

    def test_direct_jump_beyond_listing_and_replacement_by_symlink(self):
        self.run_module(r"""
            const {element, openPath, refresh} = createFilesPanel(helpers);
            const path = "unlisted";
            replies.push(Error("Expected a directory without symlinks."),
              {...listing(entry("a")), truncated: true}, preview("outside first page"));
            await openPath(path);
            expectCall("files", {path});
            expectCall("files");
            expectCall("file-preview", {path});
            assert.equal(tag(element, "pre")[0].textContent, "outside first page");
            replies.push(listing(entry(path, "symlink")));
            await refresh();
            expectCall("files");
            assert.equal(tag(element, "pre").length, 0);
            assert.match(text(element), /unavailable/i);
            assert.equal(row(element, path).onclick, undefined);
        """)

    def test_binary_blocked_and_unavailable_replace_prior_content(self):
        self.run_module(r"""
            const {element, refresh} = createFilesPanel(helpers);
            replies.push(listing(entry("ok"), entry("blob"), entry("private.key")), preview("old text"),
              {...preview("not for display"), binary: true, truncated: true});
            await refresh();
            expectCall("files");
            await row(element, "ok").onclick();
            expectCall("file-preview", {path: "ok"});
            await row(element, "blob").onclick();
            expectCall("file-preview", {path: "blob"});
            assert.match(text(element), /Binary file — preview unavailable/);
            assert.match(text(element), /Truncated/);
            assert.doesNotMatch(text(element), /old text|not for display/);
            assert.equal(row(element, "ok")["aria-current"], undefined);
            for (const [error, expected] of [
              [Error("Sensitive file preview blocked."), /blocked/i],
              [Object.assign(Error("private details"), {status: 403}), /blocked/i],
              [Error("Orbit returned HTTP 403"), /blocked/i],
              [Error("private details <img>"), /unavailable/i],
            ]) {
              replies.push(error);
              await row(element, "private.key").onclick();
              expectCall("file-preview", {path: "private.key"});
              assert.match(text(element), expected);
              assert.doesNotMatch(text(element), /private details|<img>|Binary file/);
              assert.equal(tag(element, "pre").length, 0);
            }
        """)

    def test_preview_clipped_on_utf8_boundary(self):
        self.run_module(r"""
            const {element, refresh} = createFilesPanel(helpers);
            const prefix = "a".repeat(65535);
            replies.push(listing(entry("large")), preview(prefix + "🙂tail"));
            await refresh();
            expectCall("files");
            await row(element, "large").onclick();
            expectCall("file-preview", {path: "large"});
            const [pre] = tag(element, "pre");
            assert.equal(pre.textContent, prefix);
            assert.equal(pre.tabIndex, 0);
            assert.match(text(element), /Truncated/);
        """)

    def test_directory_error_and_invalid_project(self):
        self.run_module(r"""
            for (const project of [null, {id: "7/../8"}]) {
              const ui = createFilesPanel({...helpers, project});
              await ui.refresh();
              assert.match(ui.element.textContent, /select a project/i);
              assert.deepEqual(calls, []);
            }
            const {element, openPath} = createFilesPanel(helpers);
            replies.push(Error("private details <img>"), listing(entry("retry")));
            await openPath("sub");
            expectCall("files", {path: "sub"});
            assert.match(element.textContent, /directory unavailable/i);
            assert.doesNotMatch(element.textContent, /private details|<img>/);
            await click(element, "Refresh");
            expectCall("files", {path: "sub"});
            assert.ok(row(element, "retry"));
        """)

    def test_late_listings_and_directory_errors_cannot_change_scope(self):
        self.run_module(r"""
            const {element, refresh, openPath} = createFilesPanel(helpers);
            const first = pending(), a = refresh();
            const second = pending(), b = openPath("old", "a");
            replies.push(listing(entry("new/current")));
            await openPath("new", "b");
            expectCall("files");
            expectCall("files", {path: "old", worktree: "a"});
            expectCall("files", {path: "new", worktree: "b"});
            second.reject(Error("Expected a directory without symlinks."));
            first.resolve(listing(entry("stale")));
            await Promise.all([a, b]);
            assert.deepEqual(crumbs(element), ["Root", "new"]);
            assert.equal(find(element, "files-scope").textContent, "Worktree: b");
            assert.ok(row(element, "current"));
            assert.doesNotMatch(element.textContent, /stale|unavailable/);
        """)

    def test_new_selection_and_navigation_invalidate_pending_previews(self):
        self.run_module(r"""
            const {element, refresh, openPath} = createFilesPanel(helpers);
            replies.push(listing(entry("a"), entry("b"), entry("c")));
            await refresh();
            expectCall("files");
            const first = pending(), a = row(element, "a").onclick();
            const second = pending(), b = row(element, "b").onclick();
            replies.push(preview("latest"));
            await row(element, "c").onclick();
            for (const path of ["a", "b", "c"]) expectCall("file-preview", {path});
            first.resolve(preview("stale"));
            second.reject(Error("Sensitive file preview blocked."));
            await Promise.all([a, b]);
            assert.equal(tag(element, "pre")[0].textContent, "latest");
            assert.equal(row(element, "c")["aria-current"], "true");
            const third = pending(), c = row(element, "a").onclick();
            expectCall("file-preview", {path: "a"});
            assert.doesNotMatch(text(element), /latest/);
            replies.push(listing(entry("a")));
            await openPath("", "other");
            expectCall("files", {worktree: "other"});
            third.resolve(preview("wrong worktree"));
            await c;
            assert.equal(tag(element, "pre").length, 0);
            assert.doesNotMatch(element.textContent, /wrong worktree/);
            assert.equal(row(element, "a")["aria-current"], undefined);
        """)

    def test_markdown_modes_scope_and_link_navigation(self):
        self.run_module(r"""
            const worktree = "feature &x=#1", path = "docs/READ.MARKDOWN";
            const source = "# Guide\r\n\r\n[redacted] <!-- private -->\r\n" +
              "![π](../img/a%20b.png) [Source](../src/app.js#L2-L4)\r\n<script>bad</script>\r\n";
            const {element, openPath} = createFilesPanel({...helpers, apiPrefix: () => "/d/lab"});
            replies.push(listing(entry(path), entry("docs/new.md")), preview(source, 5));
            await openPath("docs", worktree);
            expectCall("files", {path: "docs", worktree});
            await row(element, "READ.MARKDOWN").onclick();
            expectCall("file-preview", {path, worktree});
            const pressed = () => tag(element, "button").filter(b => b["aria-pressed"] === "true");
            assert.equal(pressed()[0].textContent, "Rendered");
            assert.equal(find(element, "files-path").textContent, path);
            assert.equal(tag(element, "h1")[0].textContent, "Guide");
            assert.doesNotMatch(text(element), /private/);
            const [img] = tag(element, "img");
            assert.equal(img.title, "img/a b.png");
            const url = new URL(img.src, location);
            assert.equal(url.pathname, "/d/lab/api/projects/7/file-raw");
            assert.deepEqual(Object.fromEntries(url.searchParams), {worktree, path: img.title});
            click(element, "Raw");
            assert.equal(pressed()[0].textContent, "Raw");
            assert.equal(tag(element, "pre")[0].textContent, source);
            for (const name of ["script", "img", "h1", "article"]) assert.equal(tag(element, name).length, 0);
            replies.push(preview("[Intro](./READ.MARKDOWN)"));
            await row(element, "new.md").onclick();
            expectCall("file-preview", {worktree, path: "docs/new.md"});
            assert.equal(pressed()[0].textContent, "Rendered");
            replies.push(preview(source, 5));
            await click(element, "Intro");
            expectCall("file-preview", {worktree, path});
            click(element, "Raw");
            click(element, "Rendered");
            assert.equal(tag(element, "script").length, 0);
            const code = "one\r\n<script>two</script>\r\nthree\r\nfour\r\n";
            const target = "src/app.js";
            assert.ok(find(element, "md-link").title.includes(target));
            replies.push(Error("Expected a directory without symlinks."), listing(entry(target)), preview(code, 4));
            await click(element, "Source");
            expectCall("files", {worktree, path: target});
            expectCall("files", {worktree, path: "src"});
            expectCall("file-preview", {worktree, path: target});
            assert.deepEqual(crumbs(element), ["Root", "src"]);
            assert.equal(find(element, "files-path").textContent, target);
            assert.equal(tag(element, "pre")[0].textContent, code);
            const mark = tag(element, "mark")[0];
            assert.equal(mark.textContent, "<script>two</script>");
            assert.equal(mark.scrolled.block, "center");
            assert.equal(tag(element, "script").length, 0);
            assert.equal(pressed().length, 0);
        """)

    def test_line_jump_refresh_and_out_of_bounds(self):
        self.run_module(r"""
            const {element, openPath, refresh} = createFilesPanel(helpers);
            const path = "example.txt", source = "a\n\nb\n";
            const parent = listing(entry(path), entry("example.md"));
            replies.push(parent);
            await refresh();
            expectCall("files");
            for (const line of [1, 2, 3, 4, 0, -1, 999999, "2", 1.1, null]) {
              replies.push(preview(source, 3));
              await openPath(path, "", {line});
              expectCall("file-preview", {path});
              const [mark] = tag(element, "mark");
              if ([1, 2, 3].includes(line)) {
                assert.equal(mark.textContent, source.split("\n")[line - 1]);
                assert.ok(mark.scrolled);
              } else {
                assert.equal(mark, undefined);
                if (line === 4) assert.match(text(element), /Line 4 outside preview/);
              }
              assert.equal(tag(element, "pre")[0].textContent, source);
            }
            const md = "# Example\n**bold**\n";
            replies.push(preview(md, 2), parent, preview(md, 2));
            await openPath("example.md", "", {line: 2});
            expectCall("file-preview", {path: "example.md"});
            assert.equal(tag(element, "mark")[0].textContent, "**bold**");
            await refresh();
            expectCall("files");
            expectCall("file-preview", {path: "example.md"});
            assert.equal(tag(element, "pre")[0].textContent, md);
            assert.equal(tag(element, "mark")[0].textContent, "**bold**");
            click(element, "Rendered");
            assert.equal(tag(element, "strong")[0].textContent, "bold");
        """)

    def test_raster_preview_zoom_open_and_late_events(self):
        self.run_module(r"""
            const path = "π chart #1&?.png", worktree = "lab &?#";
            const {element, refresh} = createFilesPanel({
              ...helpers, initialWorktree: worktree, apiPrefix: () => "/d/desk",
            });
            replies.push(listing(entry(path), entry("file.txt")),
              {binary: true, image: true, size: 2097152, truncated: true, content: null});
            await refresh();
            expectCall("files", {worktree});
            await row(element, path).onclick();
            expectCall("file-preview", {worktree, path});
            const [img] = tag(element, "img"), [open] = tag(element, "a");
            assert.equal(img.alt, path);
            assert.equal(img.title, path);
            assert.equal(open.textContent, "Open image");
            assert.equal(open.title, path);
            assert.equal(open.href, img.src);
            assert.equal(open.target, "_blank");
            assert.equal(open.rel, "noopener noreferrer");
            const url = new URL(img.src, location);
            assert.equal(url.origin, location.origin);
            assert.equal(url.pathname, "/d/desk/api/projects/7/file-raw");
            assert.equal(url.hash, "");
            assert.deepEqual(Object.fromEntries(url.searchParams), {path, worktree});
            img.naturalWidth = 1600;
            img.naturalHeight = 900;
            img.onload();
            assert.match(text(element), /2 MiB.*1600 × 900 px/);
            assert.doesNotMatch(text(element), /Truncated|unavailable/);
            assert.ok(find(element, "files-fit"));
            click(element, "100%");
            assert.equal(find(element, "files-fit"), undefined);
            assert.equal(tag(element, "button").find(b => b["aria-pressed"] === "true").textContent, "100%");
            click(element, "Fit");
            assert.ok(find(element, "files-fit"));
            assert.equal(tag(element, "img")[0], img);
            replies.push(preview("latest"));
            await row(element, "file.txt").onclick();
            expectCall("file-preview", {worktree, path: "file.txt"});
            img.onerror();
            img.onload();
            assert.equal(tag(element, "pre")[0].textContent, "latest");
            assert.doesNotMatch(text(element), /1600|unavailable|Open image/);
        """)

    def test_raster_preview_requires_daemon_opt_in_and_local_prefix(self):
        self.run_module(r"""
            const path = "test.gif";
            const {element, refresh} = createFilesPanel(helpers);
            replies.push(listing(entry(path)));
            await refresh();
            expectCall("files");
            for (const image of [false, 1, "true", undefined]) {
              replies.push({image, binary: true, size: 99});
              await row(element, path).onclick();
              expectCall("file-preview", {path});
              assert.equal(tag(element, "img").length, 0);
              assert.match(text(element), /Binary file/);
            }
            replies.push({image: true, binary: false, size: 99});
            await row(element, path).onclick();
            expectCall("file-preview", {path});
            const [img] = tag(element, "img");
            assert.equal(img.src, "/api/projects/7/file-raw?path=test.gif");
            img.onerror();
            assert.match(text(element), /Image preview unavailable/);
            for (const prefix of ["//elsewhere.test", "https://elsewhere.test", "/\\elsewhere.test", "data:"]) {
              const panel = createFilesPanel({...helpers, apiPrefix: () => prefix});
              replies.push(listing(entry(path)), {image: true, binary: true, size: 99});
              await panel.refresh();
              expectCall("files");
              await row(panel.element, path).onclick();
              expectCall("file-preview", {path});
              assert.equal(tag(panel.element, "img").length, 0);
              assert.equal(tag(panel.element, "a").length, 0);
            }
        """)


if __name__ == "__main__":
    unittest.main()
