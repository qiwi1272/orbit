"""Offline contract and interaction checks for the repository panels."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"
NODE = shutil.which(os.environ.get("NODE", "node"))
NODE_ENV = os.environ.copy()
if not NODE and "NODE" not in os.environ:
    # Use VSCodium's bundled Node without opening the editor.
    codium = Path(shutil.which("codium") or "/usr/share/codium/bin/codium").resolve()
    binary = codium.parent.parent / "codium"
    if binary.is_file() and os.access(binary, os.X_OK):
        NODE = str(binary)
        NODE_ENV["ELECTRON_RUN_AS_NODE"] = "1"


class WebPanelTests(unittest.TestCase):
    def test_assets(self):
        for name in ("panels.js", "panels.css"):
            with self.subTest(asset=name):
                path = WEB / name
                self.assertTrue(path.is_file())
                self.assertTrue(path.read_text(encoding="utf-8").strip())

    @unittest.skipUnless(NODE, "Node.js is unavailable")
    def test_javascript_syntax(self):
        result = subprocess.run([NODE, "--check", "web/panels.js"], cwd=ROOT, env=NODE_ENV,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_no_html_injection_sinks(self):
        for name in ("panels.js", "panels.css"):
            with self.subTest(asset=name):
                source = (WEB / name).read_text(encoding="utf-8")
                self.assertNotRegex(source, r"(?i)\b(?:innerHTML|outerHTML|insertAdjacentHTML|"
                                            r"createContextualFragment|srcdoc|"
                                            r"""document\s*(?:\??\.\s*|\[\s*['"])write(?:ln)?)\b""")

    def test_no_external_urls(self):
        for name in ("panels.js", "panels.css"):
            with self.subTest(asset=name):
                source = (WEB / name).read_text(encoding="utf-8")
                self.assertNotRegex(source, r"(?i)\b(?:https?|wss?|ftp):|//[^\s/]|@import\b")

    def test_inspection_heading_preserves_displayed_ref_case(self):
        # The DOM harness sees textContent before the panel's uppercase styling.
        css = (WEB / "panels.css").read_text(encoding="utf-8")
        self.assertRegex(css, r"\.panel-inspection\s+\.panel-list\s+h4\s*\{[^}]*text-transform:\s*none\b")

    def test_exports(self):
        source = (WEB / "panels.js").read_text(encoding="utf-8")
        for name in ("ciStateTone", "createForgejoPanel", "createWorktreesPanel", "createGitRemotesPanel"):
            self.assertRegex(source, rf"\bexport\s+function\s+{name}\s*\(")

    def test_routes_match_daemon_contract(self):
        contract = (ROOT / "docs/orbitd-contract.md").read_text(encoding="utf-8")
        self.assertRegex(contract, r"`GET /api/projects/<id>/git-remotes`.*\?remote=NAME&branch=NAME")
        allowed = set(re.findall(r"`(?:GET|POST|PATCH|DELETE) (/api/[^`\s?]+)`", contract))
        source = (WEB / "panels.js").read_text(encoding="utf-8")
        paths = re.findall(r"""/api/[^`'"\s]+""", source)
        self.assertEqual(len(paths), source.count("/api/"))
        used = set()
        for route in paths:
            with self.subTest(route=route):
                path, query, params = route.partition("?")
                path = re.sub(r"/\$\{project\.id\}(?=/|$)", "/<id>", path)
                path = re.sub(r"/\$\{name\}(?=/|$)", "/<name>", path)
                self.assertIn(path, allowed)
                if query:
                    self.assertEqual((path, params), ("/api/forgejo/summary", "refresh=1"))
                used.add(path)
        self.assertTrue(used.issubset(allowed))
        self.assertEqual(used | {"/api/forgejo/status"}, {
            "/api/forgejo/status",
            "/api/forgejo/summary",
            "/api/projects/<id>/git-remotes",
            "/api/projects/<id>/worktrees",
            "/api/projects/<id>/worktrees/<name>",
            "/api/projects/<id>/worktrees/<name>/diff",
        })

    def run_panel(self, script):
        # Supply the app's DOM helper interface without a browser or npm dependencies.
        harness = """
            import assert from "node:assert/strict";
            import {ciStateTone, createForgejoPanel, createWorktreesPanel, createGitRemotesPanel} from "./web/panels.js";
            function node(tag, className, textContent = "") {
              return {
                tag, className, textContent, children: [], dataset: {}, classList: {add() {}},
                append(...items) { this.children.push(...items); },
                replaceChildren(...items) { this.children = items; },
                setAttribute(key, value) { this[key] = value; },
                getAttribute(key) { return this[key]; }
              };
            }
            const button = (label, onclick, cls, symbol, write) =>
              Object.assign(node("button", cls, label), {onclick, dataset: write ? {write: ""} : {}});
            function all(el) {
              return typeof el === "string" ? [] : [el, ...el.children.flatMap(all)];
            }
            const text = el => typeof el === "string" ? el : el.textContent + el.children.map(text).join("");
            const action = (el, label) => all(el).find(n => n.tag === "button" && n.textContent === label);
            const find = (el, tag) => all(el).find(n => n.tag === tag);
            async function submit(el) {
              let prevented = false;
              await find(el, "form").onsubmit({preventDefault() { prevented = true; }});
              assert.ok(prevented);
            }
            const calls = [];
            let response;
            async function request(path, data, method = data ? "POST" : "GET") {
              calls.push([method, path]);
              if (response instanceof Error) throw response;
              if (method === "DELETE") return null;
              return response;
            }
            const helpers = {node, icon: () => node("svg"), button, request};
            const gitPanel = () => createGitRemotesPanel({...helpers, project: {id: 3, name: "tools"}});
            const gitPath = "/api/projects/3/git-remotes";
            const git = {
              project_id: 3, branch: "topic", short_sha: "abcd1234", upstream: "team/lan/release/v1",
              ahead: 1, behind: 2, unpushed_commits: [{short_sha: "abcd1234", subject: "Fix <script> & tags"}],
              remotes: [
                {name: "origin", fetch_url: "host:tools", push_url: "[redacted]", is_local_or_lan: false},
                {name: "team", fetch_url: "/team/tools", push_url: "/team/tools", is_local_or_lan: true},
                {name: "team/lan", fetch_url: "/lan/tools", push_url: "/lan/write", is_local_or_lan: true}
              ]
            };
        """
        result = subprocess.run([NODE, "--input-type=module"], input=harness + script,
                                cwd=ROOT, env=NODE_ENV, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(NODE, "Node.js is unavailable")
    def test_forgejo_setup_summary_and_refresh(self):
        self.run_panel(r"""
            assert.deepEqual(["Success", "pending", "failure", null].map(ciStateTone),
                             ["ok", "warn", "bad", "muted"]);
            const {element, refresh} = createForgejoPanel(helpers);
            response = {configured: false, base_url: "local", repos: []};
            await refresh();
            assert.ok(text(element).includes("chmod 600 ~/.orbit-agy/forgejo.token"));
            response = {configured: true, reachable: true, base_url: "local", repos: [{
              repo: "dev/tools", default_branch: "main", ci_state: "success",
              head: {short_sha: "aabbcc", message: "Fix <script>\nbody", author: "dev"},
              checks: [{context: "lint", state: "success", description: "passed"}],
              open_prs: [{number: 7, title: "Review", draft: true, user: "dev"}],
              runs: [{title: "Build", status: "running", commit_sha: "aabbcc"}]
            }]};
            await action(element, "Refresh").onclick();
            assert.deepEqual(calls, [["GET", "/api/forgejo/summary"], ["GET", "/api/forgejo/summary?refresh=1"]]);
            for (const part of ["Reachable", "dev/tools", "aabbcc", "Fix <script>", "lint", "#7", "Review", "Build"])
              assert.ok(text(element).includes(part), part);
            assert.ok(!text(element).includes("body"));
            response = Error("Offline");
            await refresh();
            assert.ok(text(element).includes("Offline"));
            assert.equal(action(element, "Refresh").disabled, false);
        """)

    @unittest.skipUnless(NODE, "Node.js is unavailable")
    def test_optional_provider_badge_in_info_bar(self):
        self.run_panel(r"""
            const {element, refresh} = createForgejoPanel(helpers);
            const info = all(element).find(n => n.className?.includes("panel-info"));
            const badges = () => all(info).filter(n => n.className?.includes("panel-badge")).map(text);
            response = {configured: false, provider: "forgejo", base_url: "local", repos: []};
            await refresh();
            assert.deepEqual(badges(), ["forgejo", "Not configured"]);
            response = {...response, configured: true, provider: "gitea", reachable: true};
            await refresh();
            assert.deepEqual(badges(), ["gitea", "Reachable"]);
            delete response.provider;
            await refresh();
            assert.deepEqual(badges(), ["Reachable"]);
        """)

    @unittest.skipUnless(NODE, "Node.js is unavailable")
    def test_worktree_files_jump_is_optional_and_read_only(self):
        self.run_panel(r"""
            const project = {id: 8, name: "tools"};
            const opened = [];
            const options = {...helpers, project, writable: () => false};
            response = {worktrees: [
              {name: "new #1", ahead: 2, dirty: false},
              {name: "patch+β", ahead: 0, dirty: true}
            ]};
            const legacy = createWorktreesPanel(options);
            await legacy.refresh();
            assert.equal(action(legacy.element, "Files"), undefined);
            const {element, refresh} = createWorktreesPanel({
              ...options, onOpenFiles: (p, name) => opened.push([p, name])
            });
            await refresh();
            const cards = all(element).filter(n => n.tag === "article");
            assert.equal(cards.length, 2);
            for (const card of cards) {
              assert.ok(action(card, "Inspect"));
              assert.ok(action(card, "Remove").disabled);
              const files = action(card, "Files");
              assert.ok(!files.disabled && !("write" in files.dataset));
              await files.onclick();
            }
            assert.equal(opened[0][0], project);
            assert.deepEqual(opened, [[project, "new #1"], [project, "patch+β"]]);
            assert.deepEqual(calls, Array(2).fill(["GET", "/api/projects/8/worktrees"]));
        """)

    @unittest.skipUnless(NODE, "Node.js is unavailable")
    def test_git_remotes_summary_and_bounded_preview(self):
        self.run_panel(r"""
            const {element, refresh} = gitPanel();
            assert.deepEqual(calls, []);
            response = {...git, ahead: 12, unpushed_commits: [
              ...git.unpushed_commits, ...Array.from({length: 9}, (_, i) => ({
                short_sha: "bcde123" + i, subject: "Change " + i
              }))
            ]};
            await refresh();
            assert.deepEqual(calls, [["GET", gitPath]]);
            for (const part of ["tools", "topic", "HEAD", "abcd1234", "Upstream", "team/lan/release/v1",
                                "12 ahead", "2 behind", "Configured remotes", "origin", "Fetch", "host:tools",
                                "Push", "[redacted]", "/lan/tools", "/lan/write", "Local/LAN",
                                "Unpushed commits · 10 of 12", "Fix <script> & tags", "bcde1238", "Change 8"])
              assert.ok(text(element).includes(part), part);
            const rows = all(element).filter(n => n.tag === "li");
            const commit = rows.find(row => text(row).includes("Fix <script> & tags"));
            assert.equal(find(commit, "code").textContent, "abcd1234");
            const origin = rows.find(row => text(row).includes("origin"));
            assert.ok(!text(origin).includes("Local/LAN"));
            assert.ok(!all(element).some(n => ["script", "a", "img"].includes(n.tag) || "write" in n.dataset));
            assert.ok(action(element, "Reset").hidden);
            assert.equal(action(element, "Inspect").type, "submit");
            assert.equal(find(element, "select").value, "team/lan");
            assert.equal(find(element, "input").value, "release/v1");
        """)

    @unittest.skipUnless(NODE, "Node.js is unavailable")
    def test_git_remote_query_refresh_and_reset(self):
        self.run_panel(r"""
            const {element, refresh} = gitPanel();
            const remote = "mirror+&", branch = "fix/β+#&";
            const selected = gitPath + "?remote=mirror%2B%26&branch=fix%2F%CE%B2%2B%23%26";
            const remotes = [...git.remotes, {...git.remotes[0], name: remote}];
            response = {...git, remotes};
            await refresh();
            assert.ok(all(element).some(n => n.tag === "option" && n.value === remote));
            find(element, "select").value = remote;
            find(element, "input").value = branch;
            response = {...git, remotes, remote, branch, current_branch: "topic", remote_sha: "abc",
                        upstream: remote + "/" + branch, ahead: 0, behind: 0, unpushed_commits: []};
            const pending = submit(element);
            assert.ok(action(element, "Refresh").disabled);
            assert.ok(!text(element).includes("Fix <script>"));
            await pending;
            assert.equal(find(element, "h3").textContent, "topic");
            assert.equal(find(element, "input").value, branch);
            assert.equal(find(element, "select").value, remote);
            for (const part of [response.upstream, "0 ahead", "0 behind", "Unpushed commits · 0"])
              assert.ok(text(element).includes(part), part);
            assert.ok(!text(element).includes("Fix <script>"));
            response = {...response, current_branch: null};
            await action(element, "Refresh").onclick();
            assert.equal(find(element, "h3").textContent, "Detached HEAD");
            assert.ok(!action(element, "Reset").hidden);
            response = git;
            await action(element, "Reset").onclick();
            assert.equal(find(element, "select").value, "team/lan");
            assert.deepEqual(calls, [gitPath, selected, selected, gitPath].map(path => ["GET", path]));
        """)

    @unittest.skipUnless(NODE, "Node.js is unavailable")
    def test_git_empty_project_repository_and_missing_refs(self):
        self.run_panel(r"""
            const empty = createGitRemotesPanel(helpers);
            await empty.refresh();
            assert.ok(text(empty.element).includes("Select a project"));
            assert.deepEqual(calls, []);
            const {element, refresh} = gitPanel();
            const untracked = {...git, upstream: null, ahead: 0, behind: 0, unpushed_commits: []};
            response = {...untracked, remotes: [], short_sha: null};
            await refresh();
            assert.ok(text(element).includes("No commits yet"));
            assert.ok(text(element).includes("No remotes configured"));
            assert.equal(find(element, "form"), undefined);
            response = {...untracked, branch: null};
            await refresh();
            assert.ok(text(element).includes("Detached HEAD"));
            assert.ok(text(element).includes("No upstream"));
            assert.equal(find(element, "select").value, "origin");
            await submit(element);
            assert.equal(calls.length, 2);
            find(element, "input").value = "missing";
            response = {...untracked, current_branch: null, remote: "origin", branch: "missing",
                        remote_ref: "refs/remotes/origin/missing", remote_sha: null};
            await submit(element);
            assert.deepEqual(calls.at(-1), ["GET", gitPath + "?remote=origin&branch=missing"]);
            assert.ok(text(element).includes("origin/missing"));
            assert.ok(text(element).includes("unavailable locally"));
            assert.ok(!text(element).includes("0 ahead") && !text(element).includes("Unpushed commits · 0"));
        """)

    @unittest.skipUnless(NODE, "Node.js is unavailable")
    def test_git_remotes_errors_clear_preview_and_allow_retry(self):
        self.run_panel(r"""
            const {element, refresh} = gitPanel();
            for (const message of ["Expected the top-level Git working directory.", "Offline <img>"]) {
              response = Error(message);
              await refresh();
              assert.ok(text(element).includes("Unavailable"));
              assert.ok(text(element).includes(message));
              assert.equal(find(element, "img"), undefined);
              assert.equal(action(element, "Refresh").disabled, false);
            }
            response = git;
            await Promise.all([refresh(), refresh()]);
            assert.equal(calls.length, 3);
            find(element, "input").value = "bad..ref";
            response = Error("Invalid Git branch.");
            await submit(element);
            assert.ok(text(element).includes("Invalid Git branch."));
            assert.ok(!text(element).includes("Fix <script>"));
            assert.equal(find(element, "input").value, "bad..ref");
            find(element, "input").value = "main";
            response = {...git, current_branch: "topic", remote: "team/lan", branch: "main",
                        upstream: "team/lan/main", remote_sha: "abc"};
            await submit(element);
            assert.ok(!text(element).includes("Unavailable"));
            assert.ok(text(element).includes("Fix <script>"));
            assert.deepEqual(calls.at(-1), ["GET", gitPath + "?remote=team%2Flan&branch=main"]);
            response = null;
            await refresh();
            assert.ok(text(element).includes("Git remotes unavailable."));
            assert.ok(!text(element).includes("Fix <script>"));
            assert.ok(!action(element, "Reset").hidden);
        """)

    @unittest.skipUnless(NODE, "Node.js is unavailable")
    def test_inspection_shortens_only_sha_base_refs_and_keeps_full_tooltip(self):
        self.run_panel(r"""
            const {element, refresh} = createWorktreesPanel({
              ...helpers, project: {id: 8, name: "tools"}, writable: () => false
            });
            response = {worktrees: [{name: "worker", ahead: 1, dirty: false}]};
            await refresh();
            const inspect = action(element, "Inspect");
            const commits = [{short_sha: "abcd1234", subject: "Change"}];
            for (const [base_ref, short] of [
              ["47203f22" + "abcdef01".repeat(4), "47203f22"],
              ["ABCDEF123456", "ABCDEF12"],
              ["01234567".repeat(8), "01234567"],
              ["main"], ["feature/0123456789ab"], ["abcdef12345"], ["a".repeat(65)], ["fix/<img>"]
            ]) {
              response = {worktree: {base_ref, commits, dirty: false, patch: ""}};
              await inspect.onclick();
              const heading = find(element, "h4");
              assert.equal(text(heading), `Commits ahead of ${short ?? base_ref} · 1`, base_ref);
              assert.equal(heading.title, base_ref);
              assert.equal(find(element, "img"), undefined);
              await inspect.onclick();
              assert.equal(find(element, "h4"), undefined);
            }
        """)

    @unittest.skipUnless(NODE, "Node.js is unavailable")
    def test_inspection_and_removal_guards(self):
        self.run_panel(r"""
            let controller = false, confirmed = false, prompts = 0;
            globalThis.window = {confirm() { prompts++; return confirmed; }};
            const {element, refresh} = createWorktreesPanel({
              ...helpers, project: {id: 8, name: "tools"}, writable: () => controller
            });
            const base = "/api/projects/8/worktrees";
            const tree = {branch: "orbit/check", name: "check #1", ahead: 2, dirty: false, orphaned: true};
            const listing = {project_id: 8, worktrees: [tree, {...tree, name: "busy", dirty: true}]};
            response = listing;
            await refresh();
            assert.deepEqual(calls.pop(), ["GET", base]);
            for (const part of ["orbit/check", "2 ahead", "Dirty", "Orphaned"])
              assert.ok(text(element).includes(part), part);
            const remove = () => action(element, "Remove");
            assert.ok(remove().disabled);
            await remove().onclick();
            controller = true;
            await refresh();
            const dirty = all(element).filter(n => n.tag === "article")[1];
            assert.ok(action(dirty, "Remove").disabled);
            await action(dirty, "Remove").onclick();
            assert.equal(prompts, 0);
            await remove().onclick();
            assert.equal(prompts, 1);
            assert.deepEqual(calls, [["GET", base]]);
            response = {worktree: {
              base_ref: "main", dirty: true, commits: [{short_sha: "1234567", subject: "Change"}],
              diff_stat: "1 file changed", patch: "+".repeat(65535) + "🙂", patch_truncated: false
            }};
            await action(element, "Inspect").onclick();
            assert.deepEqual(calls.pop(), ["GET", base + "/check%20%231/diff"]);
            assert.ok(text(element).includes("Change"));
            assert.ok(text(element).includes("1 file changed"));
            const patch = all(element).find(n => n.tag === "details");
            assert.ok(text(patch).includes("truncated"));
            assert.equal(all(patch).find(n => n.tag === "pre").textContent, "+".repeat(65535));
            assert.ok(remove().disabled);
            confirmed = true;
            await remove().onclick();
            assert.equal(prompts, 1);
            response = listing;
            await refresh();
            controller = false;
            await remove().onclick();
            assert.equal(prompts, 1);
            controller = true;
            response = {worktrees: []};
            await remove().onclick();
            assert.equal(prompts, 2);
            assert.deepEqual(calls.slice(-2), [["DELETE", base + "/check%20%231"], ["GET", base]]);
            assert.ok(text(element).includes("No Orbit worktrees"));
        """)

    @unittest.skipUnless(NODE, "Node.js is unavailable")
    def test_recheck_after_removal_refused(self):
        self.run_panel(r"""
            globalThis.window = {confirm: () => true};
            const notices = [];
            let dirty = false;
            const panel = createWorktreesPanel({
              ...helpers, project: {id: 4}, writable: () => true,
              onNotice: message => notices.push(message),
              async request(path, data, method) {
                if (method === "DELETE") {
                  dirty = true;
                  throw Error("Local changes");
                }
                return {worktrees: [{name: "worker", dirty, ahead: 0}]};
              }
            });
            await panel.refresh();
            await action(panel.element, "Remove").onclick();
            assert.deepEqual(notices, ["Local changes"]);
            assert.ok(action(panel.element, "Remove").disabled);
            assert.ok(text(panel.element).includes("Dirty"));
        """)
