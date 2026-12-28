"""Offline Wave 8 checks for shared servers, the fleet and Codex profiles."""
from pathlib import Path
import re
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "web/fleet_ui.js"
CSS = ROOT / "web/fleet_ui.css"
NODE = shutil.which("node")


class FleetAssets(unittest.TestCase):
    def test_assets_and_safety(self):
        for path in (JS, CSS):
            with self.subTest(asset=path.name):
                self.assertTrue(path.is_file())
                source = path.read_text(encoding="utf-8")
                self.assertTrue(source.strip())
                self.assertNotRegex(source, r"(?i)\b(?:(?:inner|outer|insertAdjacent)HTML|"
                                            r"""document\s*(?:\??\.\s*|\[\s*['"])write(?:ln)?)\b""")
                self.assertNotRegex(source, r"(?i)(?:https?|wss?|ftp)://|//[^\s/]|@import\b")

    @unittest.skipUnless(NODE, "Node.js is unavailable")
    def test_javascript_syntax(self):
        result = subprocess.run([NODE, "--check", "web/fleet_ui.js"], cwd=ROOT,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_exports_and_styles(self):
        js = JS.read_text(encoding="utf-8")
        css = CSS.read_text(encoding="utf-8")
        for factory in ("createSharedServerPanel", "createFleetPanel", "createCodexProfileSelect"):
            self.assertRegex(js, rf"\bexport\s+function\s+{factory}\s*\(")
        for selector in (".shared-server-panel", ".shared-meter", ".fleet-panel", ".fleet-daemon",
                         ".codex-profile-select"):
            self.assertIn(selector, css)

    def test_routes_match_daemon_contract(self):
        contract = (ROOT / "docs/orbitd-contract.md").read_text(encoding="utf-8")
        allowed = set(re.findall(r"`(?:GET|POST) (/api/[^`\s?]+)`", contract))
        routes = set(re.findall(r"/api/[\w/?=-]+", JS.read_text(encoding="utf-8")))
        self.assertTrue({r.split("?", 1)[0] for r in routes}.issubset(allowed))
        self.assertEqual(routes, {
            "/api/fleet",
            "/api/fleet?refresh=1",
            "/api/shared-servers",
            "/api/shared-servers/start",
        })


@unittest.skipUnless(NODE, "Node.js is unavailable")
class FleetBehavior(unittest.TestCase):
    def run_module(self, script):
        helpers = r"""
            import assert from "node:assert/strict";
            import {createSharedServerPanel, createFleetPanel, createCodexProfileSelect} from "./web/fleet_ui.js";

            const calls = [], notices = [];
            let response, controller = true;
            function request(path, data, method = data ? "POST" : "GET") {
              calls.push([method, path, data]);
              if (response instanceof Error) throw response;
              return response;
            }
            function node(tag, className = "", text = "") {
              return {
                tag, className, value: "", children: [], disabled: false, dataset: {},
                append(...items) { this.children.push(...items); },
                replaceChildren(...items) { this.children = items; text = ""; },
                setAttribute(key, value) { this[key] = value; },
                get textContent() { return String(text) + this.children.map(el => el.textContent).join(""); },
                set textContent(value) { this.children = []; text = value; }
              };
            }
            const button = (label, onclick, cls, symbol, write) =>
              Object.assign(node("button", cls, label), {onclick, type: "button",
                disabled: !!write && !controller, dataset: write ? {write: ""} : {}});
            const helpers = {node, button, icon: () => node("svg"), request, writable: () => controller,
              onNotice: message => notices.push(message)};
            const all = el => [el, ...el.children.flatMap(all)];
            const tags = (el, tag) => all(el).filter(item => item.tag === tag);
            const byClass = (el, cls) => all(el).filter(item => item.className.split(/\s+/).includes(cls));
            const action = (el, label) => tags(el, "button").find(item => item.textContent === label);
            const starts = el => tags(el, "button").filter(item => item.textContent === "Start");
            function includes(el, ...parts) {
              for (const part of parts) assert.ok(el.textContent.includes(part), part);
            }
            const profiles = [{name: "worker", model: "alpha", model_reasoning_effort: "ultra"},
              {name: "light", model: null, model_reasoning_effort: null}];
            const running = {available: true, running: true, status: "running"};
            const inactive = {available: true, running: false, status: "inactive"};
            const unavailable = {available: false, running: false, status: "unavailable"};
            const capacity = {active_workers: 6, recommended_max_workers: 16, per_worker_mb: 150,
              mem_available_mb: 4448, mode: "shared"};
            const summary = {codex: running, agy: inactive, capacity, profiles, warnings: ["Check <host> RAM"],
              default_config: {model: "beta", model_reasoning_effort: "high"}};
            const daemon = {name: "dev", url: "http://192.168.1.20:4780", ssh_host: "user@192.168.1.20", reachable: true,
              version: "0.15.0", bind_mode: "lan", active_sessions: 3, harnesses: {codex: "/bin/codex", agy: null}};
            const fleet = {schema: 1, totals: {daemons_online: 1, daemons_total: 2, active_sessions: 3},
              daemons: [daemon, {name: "<lab>", url: "https://localhost:4781/", reachable: false,
                version: null, bind_mode: null, active_sessions: 0, harnesses: {}}],
              lan_status: {sources: {prices: {state: "fresh", details: "private"}, jobs: {status: "idle"}}}};
        """
        result = subprocess.run([NODE, "--input-type=module"], input=helpers + script, cwd=ROOT,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_profile_options_and_tooltip(self):
        self.run_module("""
            const empty = createCodexProfileSelect({node});
            assert.equal(empty.tag, "select");
            assert.deepEqual(tags(empty, "option").map(o => [o.value, o.textContent]), [["", "Default (config.toml)"]]);
            const select = createCodexProfileSelect({node, profiles});
            const options = tags(select, "option");
            assert.deepEqual(options.map(o => o.value), ["", "worker", "light"]);
            includes(options[1], "worker", "alpha", "ultra");
            assert.equal(options[2].textContent, "light");
            assert.match(select.title, /-p.*shared background server.*3x lower RAM.*-c/);
        """)

    def test_shared_status_capacity_and_profiles(self):
        self.run_module("""
            const {element, refresh} = createSharedServerPanel(helpers);
            assert.deepEqual(calls, []);
            response = summary;
            await refresh();
            assert.deepEqual(calls, [["GET", "/api/shared-servers", undefined]]);
            includes(element, "Codex", "running", "AGY", "inactive", "config.toml", "beta", "high",
              "-p worker", "alpha", "ultra", "-p light", "Check <host> RAM", "6 / 16", "150", "4448", "shared");
            const [meter] = tags(element, "meter");
            assert.deepEqual([meter.value, meter.max], [6, 16]);
            response = {...summary, codex: inactive, agy: unavailable, warnings: [], profiles: [],
              capacity: {...capacity, mem_available_mb: null, recommended_max_workers: 0,
                mode: "embedded", per_worker_mb: 380}};
            await action(element, "Refresh").onclick();
            includes(element, "inactive", "unavailable", "embedded", "380", "6 / 0");
            assert.doesNotMatch(element.textContent, /undefined|null|NaN|Check <host>|-p worker/);
            const [full] = tags(element, "meter");
            assert.ok(full.max > 0 && full.value <= full.max);
        """)

    def test_start_observer_role_change_and_running_guards(self):
        self.run_module("""
            controller = false;
            const {element, refresh} = createSharedServerPanel(helpers);
            response = summary;
            await refresh();
            assert.deepEqual(starts(element).map(b => b.disabled), [true, true]);
            for (const start of starts(element)) await start.onclick();
            controller = true;
            for (const b of tags(element, "button")) if ("write" in b.dataset) b.disabled = false;
            const [codex, agy] = starts(element);
            assert.ok(codex.disabled && !agy.disabled);
            await codex.onclick();
            controller = false;
            await agy.onclick();
            assert.equal(calls.length, 1);
            assert.deepEqual(notices, []);
        """)

    def test_start_both_harnesses_and_serialize_requests(self):
        self.run_module("""
            for (const [index, harness] of ["codex", "agy"].entries()) {
              const {element, refresh} = createSharedServerPanel(helpers);
              response = {...summary, codex: inactive};
              await refresh();
              let finish;
              response = new Promise(resolve => finish = resolve);
              const start = starts(element)[index];
              const pending = start.onclick();
              assert.ok(starts(element).every(b => b.disabled));
              await start.onclick();
              await refresh();
              finish({harness, result: running, summary: {...summary, agy: running, warnings: []}});
              await pending;
              assert.ok(starts(element).every(b => b.disabled));
              await start.onclick();
              assert.doesNotMatch(element.textContent, /inactive|Check <host>/);
              assert.deepEqual(calls.splice(0), [["GET", "/api/shared-servers", undefined],
                ["POST", "/api/shared-servers/start", {harness}]]);
              assert.match(notices[index], /started/i);
            }
        """)

    def test_start_errors_and_optional_notice(self):
        self.run_module("""
            for (const onNotice of [helpers.onNotice, undefined, async () => { throw Error("private"); }]) {
              const {element, refresh} = createSharedServerPanel({...helpers, onNotice});
              response = Error("private");
              await refresh();
              assert.match(element.textContent, /refresh to retry/i);
              response = summary;
              await refresh();
              for (response of [Error("private"), {harness: "agy", result: {...inactive, error: "private"}, summary}]) {
                const start = starts(element)[1];
                await start.onclick();
                assert.match(element.textContent, /could not start AGY/i);
                assert.doesNotMatch(element.textContent, /private/);
                assert.ok(!start.disabled);
              }
            }
            assert.equal(notices.length, 2);
            assert.ok(notices.every(message => /could not start AGY/i.test(message) && !message.includes("private")));
        """)

    def test_fleet_totals_cards_links_and_lan_sources(self):
        self.run_module("""
            const {element, refresh} = createFleetPanel(helpers);
            response = fleet;
            await refresh();
            assert.deepEqual(calls, [["GET", "/api/fleet", undefined]]);
            includes(element, "1 / 2", "3 active sessions", "LAN sources", "prices", "fresh", "jobs", "idle");
            const cards = byClass(element, "fleet-daemon");
            assert.equal(cards.length, 2);
            includes(cards[0], "dev", "online", "0.15.0", "lan", "3 active sessions", "codex", "user@192.168.1.20");
            includes(cards[1], "<lab>", "offline", "0 active sessions");
            assert.doesNotMatch(element.textContent, /private|bin|agy|null|undefined/);
            assert.deepEqual(tags(element, "a").map(a => [a.textContent, a.href, a.target, a.rel]),
              fleet.daemons.map(d => ["Open", new URL(d.url).href, "_blank", "noopener noreferrer"]));
        """)

    def test_fleet_rejects_unsafe_or_invalid_links(self):
        self.run_module("""
            const {element, refresh} = createFleetPanel(helpers);
            const urls = ["javascript:alert(1)", "data:text/plain,hello", "file:///tmp", "ws://localhost",
              "//localhost", "/relative", "not a URL", "http://user@localhost", null];
            response = {...fleet, daemons: urls.map(url => ({...daemon, url}))};
            await refresh();
            assert.equal(byClass(element, "fleet-daemon").length, urls.length);
            assert.equal(tags(element, "a").length, 0);
        """)

    def test_manual_refresh_viewer_rows_errors_and_empty_fleet(self):
        self.run_module("""
            const {element, refresh} = createFleetPanel(helpers);
            const reload = action(element, "Refresh");
            let finish;
            response = new Promise(resolve => finish = resolve);
            const pending = reload.onclick();
            assert.ok(reload.disabled);
            await reload.onclick();
            finish({...fleet, lan_status: {hosts: [{name: "hub", state: "up"}],
              venues: [{name: "orders", state: "stale"}]}});
            await pending;
            assert.deepEqual(calls, [["GET", "/api/fleet?refresh=1", undefined]]);
            includes(element, "hub", "orders", "stale");
            response = Error("private");
            await refresh();
            assert.ok(!reload.disabled);
            assert.match(element.textContent, /refresh to retry/i);
            assert.doesNotMatch(element.textContent, /private/);
            response = {totals: {daemons_online: 0, daemons_total: 0, active_sessions: 0}, daemons: [], lan_status: null};
            await refresh();
            includes(element, "0 / 0", "No daemons");
            assert.doesNotMatch(element.textContent, /LAN sources|hub|retry/);
            assert.equal(tags(element, "a").length, 0);
        """)


if __name__ == "__main__":
    unittest.main()
