"""Offline contract and interaction checks for the Wave 2 panels."""
from pathlib import Path
import re
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"
NODE = shutil.which("node")


class WebPanelTests(unittest.TestCase):
    def test_assets(self):
        for name in ("panels.js", "panels.css"):
            with self.subTest(asset=name):
                path = WEB / name
                self.assertTrue(path.is_file())
                self.assertTrue(path.read_text(encoding="utf-8").strip())

    @unittest.skipUnless(NODE, "Node.js is unavailable")
    def test_javascript_syntax(self):
        result = subprocess.run([NODE, "--check", "web/panels.js"], cwd=ROOT,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_no_html_injection_sinks(self):
        source = (WEB / "panels.js").read_text(encoding="utf-8")
        self.assertNotRegex(source, r"\b(?:innerHTML|outerHTML|insertAdjacentHTML|document\s*\.\s*write(?:ln)?)\b")

    def test_no_external_urls(self):
        for name in ("panels.js", "panels.css"):
            with self.subTest(asset=name):
                source = (WEB / name).read_text(encoding="utf-8")
                self.assertNotRegex(source, r"(?i)\b(?:https?|wss?|ftp):|//[^\s/]|@import\b")

    def test_exports(self):
        source = (WEB / "panels.js").read_text(encoding="utf-8")
        for name in ("ciStateTone", "createForgejoPanel", "createWorktreesPanel"):
            self.assertRegex(source, rf"\bexport\s+function\s+{name}\s*\(")

    def test_routes_match_daemon_contract(self):
        contract = (ROOT / "docs/orbitd-contract.md").read_text(encoding="utf-8")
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
            "/api/projects/<id>/worktrees",
            "/api/projects/<id>/worktrees/<name>",
            "/api/projects/<id>/worktrees/<name>/diff",
        })

    def run_panel(self, script):
        # Supply the app's DOM helper interface without a browser or npm dependencies.
        harness = """
            import assert from "node:assert/strict";
            import {ciStateTone, createForgejoPanel, createWorktreesPanel} from "./web/panels.js";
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
            const calls = [];
            let response;
            async function request(path, data, method = data ? "POST" : "GET") {
              calls.push([method, path]);
              if (response instanceof Error) throw response;
              if (method === "DELETE") return null;
              return response;
            }
            const helpers = {node, icon: () => node("svg"), button, request};
        """
        result = subprocess.run([NODE, "--input-type=module"], input=harness + script,
                                cwd=ROOT, capture_output=True, text=True, timeout=15)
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
