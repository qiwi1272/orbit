"""Offline checks for project paths and read-only terminal link activation."""
import os
from pathlib import Path
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "web/term_links.js"
NODE = shutil.which("node")
NODE_ENV = os.environ.copy()
if not NODE:
    launcher = Path(shutil.which("codium") or "/usr/share/codium/bin/codium").resolve()
    binary = launcher.parent.parent / "codium"
    if binary.is_file() and os.access(binary, os.X_OK):
        NODE = str(binary)
        NODE_ENV["ELECTRON_RUN_AS_NODE"] = "1"


HARNESS = r"""
    import assert from "node:assert/strict";
    import {createRequire} from "node:module";

    const find = (text, worktreePath) => findProjectLinks(text, {projectRoot: "/repo", worktreePath});
    const opened = [];
    const helpers = {
      getProject: () => ({id: 7, root_path: "/repo"}),
      getWorktreeName: () => "", getWorktreePath: () => null,
      onOpenFile: target => opened.push(target),
    };
    const linksAt = (provider, y) => new Promise(resolve =>
      provider.provideLinks(y, links => resolve(links ?? [])));
"""


class TerminalLinkAssets(unittest.TestCase):
    def test_local_read_only_module(self):
        source = JS.read_text(encoding="utf-8")
        for name in ("findProjectLinks", "createTerminalLinkProvider"):
            self.assertIn("export function " + name + "(", source)
        self.assertNotRegex(source, r"(?i)\b(?:innerHTML|outerHTML|insertAdjacentHTML|"
                                    r"document\s*\.\s*write(?:ln)?|srcdoc|fetch|XMLHttpRequest|"
                                    r"WebSocket|window\s*\.\s*open|eval)\b|(?:https?|wss?)://")


@unittest.skipUnless(NODE, "Node.js or VSCodium is required")
class TerminalLinks(unittest.TestCase):
    def run_module(self, script):
        # Load as an ES module without needing package.json on older Node versions.
        result = subprocess.run([NODE, "--input-type=module"], cwd=ROOT,
                                input=JS.read_text(encoding="utf-8") + HARNESS + script,
                                env=NODE_ENV, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_relative_paths_punctuation_line_numbers_and_offsets(self):
        self.run_module(r"""
            const row = "See (docs/workspace.png), README.md and web/app.js:42 orbit_lib/orbit_auth.py#L10-L20.";
            const expected = [
              ["docs/workspace.png", null, ""], ["README.md", null, ""],
              ["web/app.js", 42, ":42"], ["orbit_lib/orbit_auth.py", 10, "#L10-L20"],
            ].map(([path, line, suffix]) => {
              const text = path + suffix, start = row.indexOf(text);
              return {start, end: start + text.length, path, worktree: "", line, text};
            });
            assert.deepEqual(find(row), expected);
        """)

    def test_file_urls_respect_project_and_nested_or_separate_worktrees(self):
        self.run_module(r"""
            for (const root of ["/repo/.orbit-worktrees/topic", "/checkouts/topic"]) {
              const row = "file:///repo/a.md#L7 file://" + root + "/b.py:12 c.js";
              const links = find(row, root);
              assert.deepEqual(links.map(l => [l.path, l.worktree, l.line]),
                [["a.md", "", 7], ["b.py", "topic", 12], ["c.js", "topic", null]]);
              assert.deepEqual(links.map(l => l.text), row.split(" "));
              for (const link of links) assert.equal(row.slice(link.start, link.end), link.text);
            }
            assert.deepEqual(find("file:///checkouts/topic-other/b.py", "/checkouts/topic"), []);
            assert.deepEqual(find("file:///repo/.orbit-worktrees/other/b.py", "/repo/.orbit-worktrees/topic"), []);
            assert.deepEqual(findProjectLinks("file:///repo/b.py", {projectRoot: ""}), []);
        """)

    def test_url_decoding_and_relative_paths(self):
        self.run_module(r"""
            const url = "file:///my%20repo/docs/a%20b.png:8";
            const [link] = findProjectLinks(url, {projectRoot: "/my repo/"});
            assert.deepEqual(link, {text: url, start: 0, end: url.length,
              path: "docs/a b.png", line: 8, worktree: ""});
            const [relative] = find("see './.github/workflows/test.yml#L5'");
            assert.equal(relative.path, ".github/workflows/test.yml");
            assert.equal(relative.line, 5);
            assert.equal(relative.text, "./.github/workflows/test.yml#L5");
            assert.deepEqual(find("ordinary terminal output 1.2.3"), []);
        """)

    def test_no_partial_links_in_unsafe_paths_urls_or_control_sequences(self):
        self.run_module(r"""
            for (const text of [
              "/repo/docs/a.md", "../docs/a.md", "lib/../docs/a.md", "lib/.git/config.js",
              "C:\\repo\\a.md", "C:/repo/a.md", "src//bad.js", "foo/.GIT/HEAD",
              "lib\\docs/a.md", "file:///repo-other/a.md", "file:///elsewhere/repo/a.md",
              "file://host/repo/a.md", "file:///repo/../repo/a.md", "file:///repo/%2e%2e/a.md",
              "file:///repo/%2egit/a.md", "file:///repo/%2Eenv", "file:///repo/bad%ZZ.md",
              "file:///repo/a%2fb.md", "file:///repo/%5cfile.md", "file:///repo/%00a.md",
              "file:////repo/a.md", "file:///repo/a.md?path=docs/b.md", "file:///repo/",
              "web/app.js:0", "web/app.js#L10-L2", "web/app.js:9007199254740992",
              "//host/docs/a.md", "https://host/docs/a.md", "http://host/?file=docs/a.md",
              "javascript:docs/a.md", "data:text/plain,docs/a.md", "mailto:docs/a.md",
              "javascript:open('docs/a.md')", "data:text/html,<p>docs/a.md</p>",
              "\x1b]8;;file:///repo/a.md\x07 README.md \x1b]8;;\x07",
              "\x1b]8;;https://host/a.md\x1b\\ docs/a.md \x1b]8;;\x1b\\",
              "\x9d8;;file:///repo/a.md\x9c README.md \x9d8;;\x9c",
            ]) assert.deepEqual(find(text), [], text);
            assert.deepEqual(find("http://host/docs/a.md README.md").map(l => l.path), ["README.md"]);
        """)

    def test_sensitive_names_with_or_without_line_suffixes(self):
        self.run_module(r"""
            for (const name of [".env", ".env.local", ".envrc", "client.key", "client.PEM",
                                ".git-credentials", "client.p12", "client.pfx", "auth.token",
                                "gcp-sa.json", "google.env", "Credentials.json", "id_rsa", "id_ed25519"]) {
              for (const text of [name, "dir/" + name + ":42", "file:///repo/" + name + "#L1-L4",
                                  "dir/" + name + "/nested.txt"])
                assert.deepEqual(find(text), [], text);
            }
        """)

    def test_provider_opens_only_on_ctrl_or_meta_and_uses_registered_scope(self):
        self.run_module(r"""
            const row = "web/app.js:42 file:///repo/a.md file:///checkouts/topic/b.py#L10-L20";
            const terminal = {buffer: {active: {getLine: i => i === 2 ? {translateToString: () => row} : undefined}}};
            let worktreePath = "/checkouts/topic";
            const provider = createTerminalLinkProvider({...helpers, terminal,
              getWorktreeName: () => "feature", getWorktreePath: () => worktreePath});
            assert.deepEqual(await linksAt(provider, 1), []);
            const links = await linksAt(provider, 3);
            assert.deepEqual(links.map(link => link.text), row.split(" "));
            for (const link of links) {
              const x = row.indexOf(link.text) + 1;
              assert.deepEqual(link.range, {start: {x, y: 3}, end: {x: x + link.text.length - 1, y: 3}});
              const untouched = () => assert.fail("ordinary clicks must leave selection alone");
              link.activate({preventDefault: untouched, stopPropagation: untouched}, link.text);
              link.activate({shiftKey: true, altKey: true}, link.text);
            }
            assert.deepEqual(opened, []);
            links[0].activate({ctrlKey: true}, links[0].text);
            links[1].activate({metaKey: true}, links[1].text);
            links[2].activate({ctrlKey: true, metaKey: true}, links[2].text);
            assert.deepEqual(opened, [
              {path: "web/app.js", worktree: "feature", line: 42},
              {path: "a.md", worktree: "", line: null},
              {path: "b.py", worktree: "feature", line: 10},
            ]);
            worktreePath = null;
            links[2].activate({ctrlKey: true}, links[2].text);
            assert.equal(opened.length, 3, "ignore stale hovered links");
            const updated = await linksAt(provider, 3);
            assert.deepEqual(updated.map(link => link.text), row.split(" ").slice(0, 2));
            updated[0].activate({metaKey: true}, updated[0].text);
            assert.deepEqual(opened[3], opened[0]);
        """)

    def test_xterm_cell_ranges_and_rendered_osc8_label(self):
        self.run_module(r"""
            const {Terminal} = createRequire(import.meta.url)("./web/vendor/xterm.js");
            const terminal = new Terminal({cols: 96, rows: 4});
            const provider = createTerminalLinkProvider({...helpers, terminal});
            await new Promise(done => terminal.write(
              "中 README.md \x1b]8;;file:///repo/a.md\x07docs/a.md\x1b]8;;\x07\r\ne\u0301 web/app.js:42", done));
            assert.equal(terminal.buffer.active.getLine(0).translateToString(true), "中 README.md docs/a.md");
            for (const [y, text, start, end] of [[1, "README.md", 4, 12], [2, "web/app.js:42", 3, 15]]) {
              const links = await linksAt(provider, y);
              assert.deepEqual(links.map(link => link.text), [text]);
              assert.deepEqual(links[0].range, {start: {x: start, y}, end: {x: end, y}});
            }
            terminal.dispose();
        """)

    def test_xterm_addon_wrapped_paths_and_urls(self):
        self.run_module(r"""
            const {Terminal} = createRequire(import.meta.url)("./web/vendor/xterm.js");
            const terminal = new Terminal({cols: 11, rows: 8});
            const provider = createTerminalLinkProvider(helpers);
            terminal.loadAddon(provider);
            // A wide character leaves a blank padding cell on rows 1 and 3.
            // Row 5 ends in a literal space, which must remain a token boundary.
            await new Promise(done => terminal.write(
              "https://a/中file.md\r\ndocs/abcde中.md\r\n1234567890 中foo.md\r\nfile:///repo/docs/a.md", done));
            for (const y of [1, 2, 5]) assert.deepEqual(await linksAt(provider, y), []);
            for (const y of [3, 4]) {
              const [link] = await linksAt(provider, y);
              assert.equal(link.text, "docs/abcde中.md");
              assert.deepEqual(link.range, {start: {x: 1, y: 3}, end: {x: 5, y: 4}});
            }
            assert.deepEqual((await linksAt(provider, 6)).map(link => link.text), ["中foo.md"]);
            const [url] = await linksAt(provider, 8);
            assert.deepEqual(url.range, {start: {x: 1, y: 7}, end: {x: 11, y: 8}});
            url.activate({metaKey: true});
            terminal.dispose();
            url.activate({ctrlKey: true});
            assert.deepEqual(opened, [{path: "docs/a.md", line: null, worktree: ""}]);
        """)


if __name__ == "__main__":
    unittest.main()
