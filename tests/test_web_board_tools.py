"""Offline contract and behavior tests for the Wave 3 board tools."""
from pathlib import Path
import re
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"
ASSETS = ("board_tools.js", "board_tools.css")
NODE = shutil.which("node")


class BoardToolsTests(unittest.TestCase):
    def test_assets(self):
        for name in ASSETS:
            with self.subTest(asset=name):
                path = WEB / name
                self.assertTrue(path.is_file())
                self.assertTrue(path.read_text(encoding="utf-8").strip())

    @unittest.skipUnless(NODE, "Node.js is unavailable")
    def test_javascript_syntax(self):
        result = subprocess.run([NODE, "--check", "web/board_tools.js"], cwd=ROOT,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_no_html_injection_sinks(self):
        source = (WEB / "board_tools.js").read_text(encoding="utf-8")
        self.assertNotRegex(source, r"\b(?:innerHTML|outerHTML|insertAdjacentHTML|document\s*\.\s*write(?:ln)?)\b")

    def test_no_external_urls(self):
        for name in ASSETS:
            with self.subTest(asset=name):
                source = (WEB / name).read_text(encoding="utf-8")
                self.assertNotRegex(source, r"(?i)\b(?:https?|wss?|ftp):|//[^\s/]|@import\b")

    def test_exports(self):
        source = (WEB / "board_tools.js").read_text(encoding="utf-8")
        for name in ("createBoardFilter", "createPromptHistory", "createLanStatusPanel"):
            self.assertRegex(source, rf"\bexport\s+function\s+{name}\s*\(")

    def test_routes_match_daemon_contract(self):
        contract = (ROOT / "docs/orbitd-contract.md").read_text(encoding="utf-8")
        allowed = set(re.findall(r"`GET (/api/[^`\s?]+)`", contract))
        source = (WEB / "board_tools.js").read_text(encoding="utf-8")
        paths = re.findall(r"""/api/[^`'"\s]+""", source)
        self.assertEqual(len(paths), source.count("/api/"))
        self.assertIn("/api/lan-viewer/summary", paths)
        for route in paths:
            with self.subTest(route=route):
                path, query, params = route.partition("?")
                self.assertIn(path, allowed)
                if query:
                    self.assertEqual(path, "/api/lan-viewer/summary")
                    self.assertIn(params, ("refresh=0", "refresh=1"))


@unittest.skipUnless(NODE, "Node.js is unavailable")
class BoardToolsBehavior(unittest.TestCase):
    def run_module(self, script):
        imports = """
            import assert from "node:assert/strict";
            import {createPromptHistory, createBoardFilter, createLanStatusPanel} from "./web/board_tools.js";
        """
        result = subprocess.run([NODE, "--input-type=module"], input=imports + script,
                                cwd=ROOT, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_prompt_history(self):
        self.run_module(r"""
            const h = createPromptHistory({maxItems: 3});
            assert.equal(h.up("draft"), "draft");
            for (const prompt of [" ", "one", "one"]) h.push(prompt);
            assert.deepEqual(h.items(), ["one"]);
            h.push("two");
            h.push("one");
            assert.deepEqual(h.items(), ["one", "two", "one"]);
            h.push(" three\nlines ");
            h.items().pop();
            assert.deepEqual(h.items(), ["two", "one", " three\nlines "]);
            assert.equal(h.up(" unsent\ntext "), " three\nlines ");
            assert.equal(h.up(" three\nlines "), "one");
            assert.equal(h.up("one"), "two");
            assert.equal(h.up("two"), "two");
            assert.equal(h.down(), "one");
            assert.equal(h.down(), " three\nlines ");
            assert.equal(h.down(), " unsent\ntext ");
            assert.equal(h.down(), null);
            h.up("next");
            h.reset();
            assert.equal(h.up(""), " three\nlines ");
            assert.equal(h.down(), "");
            h.up("old");
            h.push(" three\nlines ");
            assert.equal(h.down(), null);
            assert.deepEqual(h.items(), ["two", "one", " three\nlines "]);
        """)

    def test_history_limits_and_isolation(self):
        self.run_module("""
            const history = createPromptHistory(), disabled = createPromptHistory({maxItems: 0});
            for (let i = 0; i < 55; i++) history.push(String(i));
            assert.equal(history.items().length, 50);
            assert.equal(history.items()[0], "5");
            disabled.push("ignored");
            assert.deepEqual(disabled.items(), []);
            assert.equal(disabled.up("keep"), "keep");
        """)

    # Only the DOM operations provided by Orbit's helper interface are needed.
    helpers = """
        function node(tag, className, textContent = "") {
          return {
            tag, className, textContent, value: "", children: [],
            setAttribute(key, value) { this[key] = value; },
            append(...items) { this.children.push(...items); },
            replaceChildren(...items) { this.children = items; }
          };
        }
        const text = el => typeof el === "string" ? el : el.textContent + el.children.map(text).join(" ");
    """

    def test_board_filter(self):
        self.run_module(self.helpers + """
            const changes = [];
            const filter = createBoardFilter({node, onChange: state => changes.push(state)});
            const [kind, search] = filter.element.children;
            assert.deepEqual(kind.children.map(o => o.value),
              ["all", "handoff", "summary", "dispatch", "board", "state", "error"]);
            const event = {kind: "handoff", summary: "Review [CI]"};
            assert.ok(filter.matches(event));
            search.value = "[ci]";
            search.oninput();
            assert.ok(filter.matches(event));
            assert.ok(!filter.matches({kind: "handoff", summary: "Review CI"}));
            kind.value = "summary";
            kind.onchange();
            assert.ok(!filter.matches(event));
            search.value = "UMM";
            search.oninput();
            assert.ok(filter.matches({kind: "summary", summary: "Ready"}));
            assert.ok(!filter.matches({kind: "board", summary: "umm"}));
            assert.deepEqual(filter.state(), {kind: "summary", query: "UMM"});
            filter.reset();
            assert.deepEqual(changes[0], {kind: "all", query: "[ci]"});
            assert.deepEqual(changes[3], {kind: "all", query: ""});
            assert.ok(filter.matches(event));
        """)

    def test_lan_summary_and_refresh(self):
        self.run_module(self.helpers + """
            const calls = [];
            let result = {configured: true, reachable: true, base_url: "viewer", fetched_at: 100,
              hosts: [{name: "dev", state: "up", updated_at: "2026-12-26T23:00Z",
                       details: {lag: 0, paused: false, note: "<b>ready</b>"}}],
              venues: [{name: "spot", state: "stale", details: {book: {bids: 2}}}]};
            const request = async (...args) => {
              calls.push(args);
              if (result instanceof Error) throw result;
              return result;
            };
            let reload;
            const button = (label, click) => reload = Object.assign(node("button", "", label), {click});
            const {element, refresh} = createLanStatusPanel({node, request, button, icon: () => node("svg")});
            await refresh();
            for (const value of ["viewer", "Reachable", "Hosts", "dev", "up", "2026-12-26T23:00Z",
                                 "lag", "0", "paused", "false", "<b>ready</b>", "Venues", "spot", "stale", "bids"])
              assert.ok(text(element).includes(value), value);
            result = {configured: true, reachable: false, base_url: "viewer", hosts: [], venues: [], error: "Timeout"};
            await reload.click();
            assert.deepEqual(calls, [["/api/lan-viewer/summary"], ["/api/lan-viewer/summary?refresh=1"]]);
            for (const value of ["Unreachable", "Timeout", "UFW", "10.0.0.0/24 -> 8080/tcp"])
              assert.ok(text(element).includes(value), value);
            assert.ok(!text(element).includes("spot"));
            result = {configured: true, reachable: false, base_url: "http://127.0.0.1:8080", hosts: [], venues: [], error: "Down"};
            await refresh(true);
            for (const value of ["Unreachable", "Down", "local tunnel", "http://127.0.0.1:8080"])
              assert.ok(text(element).includes(value), value);
            assert.ok(!text(element).includes("UFW"));
            result = Error("raw upstream response");
            await refresh();
            assert.ok(!text(element).includes("raw upstream response"));
            assert.equal(reload.disabled, false);
            result = {configured: true, reachable: true, hosts: [], venues: []};
            await refresh();
            assert.ok(text(element).includes("No hosts reported"));
            assert.ok(text(element).includes("No venues reported"));
        """)
