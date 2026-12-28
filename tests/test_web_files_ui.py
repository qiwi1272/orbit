"""Offline asset, route and interaction checks for the read-only file browser."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "web/files_ui.js"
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
        for asset in (JS, CSS):
            with self.subTest(asset=asset.name):
                source = asset.read_text(encoding="utf-8")
                self.assertNotRegex(source, r"(?i)\b(?:innerHTML|outerHTML|insertAdjacentHTML|"
                                            r"""document\s*(?:\??\.\s*|\[\s*['"])write(?:ln)?|srcdoc)\b""")
                self.assertNotRegex(source, r"(?i)[a-z][a-z\d+.-]*://|//[^\s/]|@import\b|url\s*\(")
        js = JS.read_text(encoding="utf-8")
        self.assertRegex(js, r"\bexport function createFilesPanel\(")
        self.assertNotRegex(js, r"\b(?:fetch|XMLHttpRequest|WebSocket|eval|localStorage|sessionStorage|"
                                r"POST|DELETE|PUT|PATCH|contentEditable)\b")

    def test_only_documented_get_routes(self):
        contract = (ROOT / "docs/orbitd-contract.md").read_text(encoding="utf-8")
        routes = set(re.findall(r"`GET (/api/[^?\s`]+)`", contract))
        js = JS.read_text(encoding="utf-8").replace("${project.id}", "<id>")
        used = re.findall(r"/api/[\w/<>-]+", js)
        self.assertCountEqual(used, ["/api/projects/<id>/files", "/api/projects/<id>/file-preview"])
        self.assertTrue(set(used) <= routes)
        self.assertEqual(js.count("/api/"), len(used))

    def test_responsive_bounded_panes(self):
        css = CSS.read_text(encoding="utf-8")
        for token in (".files-panes", ".files-list", ".files-preview", "grid-template-columns",
                      "@container", "overflow: auto", "max-height:", "var(--mono)", "white-space: pre"):
            self.assertIn(token, css)


HARNESS = r"""
    import assert from "node:assert/strict";
    function node(tag, className = "", text = "") {
      return {
        tag, className, children: [],
        append(...items) { this.children.push(...items); },
        replaceChildren(...items) { text = ""; this.children = items; },
        get textContent() { return text + this.children.map(el => el.textContent).join(""); },
        set textContent(value) { this.children = []; text = String(value); },
        setAttribute(key, value) { this[key] = String(value); },
        removeAttribute(key) { delete this[key]; },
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
    const row = (el, name) => tag(el, "li").find(li => find(li, "files-name").textContent === name).children[0];
    const crumbs = el => tag(tag(el, "nav")[0], "button").map(b => b.textContent);
    const text = el => find(el, "files-preview").textContent;
"""


@unittest.skipUnless(NODE, "Node.js or VSCodium is required")
class FilesBehavior(unittest.TestCase):
    def run_module(self, script="", *, check=False):
        # Feed an ES module on stdin so older Node versions need no package.json.
        source = JS.read_text(encoding="utf-8")
        args = [NODE, "--input-type=module"]
        if check:
            args.append("--check")
        else:
            source += HARNESS + script + """
                assert.deepEqual(calls, [], "unexpected request");
                assert.deepEqual(replies, [], "unused response");
            """
        result = subprocess.run(args, env=NODE_ENV, input=source, cwd=ROOT, text=True,
                                capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_syntax(self):
        self.run_module(check=True)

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


if __name__ == "__main__":
    unittest.main()
