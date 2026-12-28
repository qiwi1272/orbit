"""Offline Wave 9 checks for workspace discovery, host routing and reconnect."""
from pathlib import Path
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "web/host_switcher.js"
CSS = ROOT / "web/host_switcher.css"
NODE = shutil.which("node")


class HostSwitcherAssets(unittest.TestCase):
    def test_assets_and_safety(self):
        for path in (JS, CSS):
            with self.subTest(asset=path.name):
                self.assertTrue(path.is_file())
                source = path.read_text(encoding="utf-8")
                self.assertTrue(source.strip())
                self.assertNotRegex(source, r"(?i)\b(?:(?:inner|outer|insertAdjacent)HTML|"
                                            r"""document\s*(?:\??\.\s*|\[\s*['"])write(?:ln)?)\b""")
                self.assertNotRegex(source, r"(?i)[a-z][a-z\d+.-]*://|//[^\s/]|@import\b")

    @unittest.skipUnless(NODE, "Node.js is unavailable")
    def test_javascript_syntax(self):
        result = subprocess.run([NODE, "--check", "web/host_switcher.js"], cwd=ROOT,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_exports_and_styles(self):
        js = JS.read_text(encoding="utf-8")
        css = CSS.read_text(encoding="utf-8")
        for name in ("formatHostBadge", "createHostSwitcher"):
            self.assertRegex(js, rf"\bexport\s+function\s+{name}\s*\(")
        for selector in (".host-switcher", ".host-select", ".host-alert"):
            self.assertIn(selector, css)
        self.assertIn("var(--", css)


@unittest.skipUnless(NODE, "Node.js is unavailable")
class HostSwitcherBehavior(unittest.TestCase):
    def run_module(self, script):
        helpers = r"""
            import assert from "node:assert/strict";
            import {createHostSwitcher, formatHostBadge} from "./web/host_switcher.js";

            const calls = [], selections = [];
            let response;
            function request(path, data, method = data ? "POST" : "GET") {
              calls.push([method, path, data]);
              if (response instanceof Error) throw response;
              return response;
            }
            function node(tag, className = "", text = "") {
              return {
                tag, className, value: "", children: [], disabled: false, hidden: false,
                append(...items) { this.children.push(...items); },
                replaceChildren(...items) { this.children = items; text = ""; },
                setAttribute(key, value) { this[key] = value; },
                get textContent() { return String(text) + this.children.map(el => el.textContent).join(""); },
                set textContent(value) { this.children = []; text = value; }
              };
            }
            const button = (label, onclick, cls) => Object.assign(node("button", cls, label), {onclick});
            const helpers = {node, button, icon: () => node("svg"), request,
              onSelectHost: host => selections.push(host)};
            const all = el => [el, ...el.children.flatMap(all)];
            const local = {name: "local", proxied: true, reachable: true, daemon_id: "local-id"};
            const dev = {name: "dev", proxied: true, reachable: true, daemon_id: "12345678abcd"};
            const offline = {name: "lab", proxied: true, reachable: false, daemon_id: null};
            const lan = {name: "lan", proxied: false, reachable: true, daemon_id: "lan-id"};
            const workspace = {mode: "workspace", default_host: "dev", hosts: [local, dev, offline, lan]};
            const changed = {...dev, daemon_id: "87654321abcd"};
            const mismatch = {code: "daemon_mismatch", expected: dev.daemon_id, actual: changed.daemon_id};
            const ui = createHostSwitcher(helpers);
            const {element, refresh, currentHost, expectedDaemonId, apiPrefix, wsPrefix} = ui;
            const select = all(element).find(item => item.tag === "select");
            const alert = all(element).find(item => item.role === "alert");
            const retry = all(element).find(item => item.tag === "button" && item.textContent === "Reconnect");
            function choose(value) {
              select.value = value;
              return select.onchange();
            }
            function route(name, prefix, id) {
              assert.equal(currentHost(), name);
              assert.equal(select.value, name);
              assert.equal(apiPrefix(), prefix);
              assert.equal(wsPrefix(), prefix);
              assert.equal(expectedDaemonId(), id);
            }
        """
        result = subprocess.run([NODE, "--input-type=module"], input=helpers + script, cwd=ROOT,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_badge(self):
        self.run_module("""
            assert.equal(formatHostBadge(), "");
            assert.equal(formatHostBadge({name: "dev", role: "controller", reachable: true}),
              "dev · controller · online");
            assert.equal(formatHostBadge({name: "dev", role: " ", reachable: false}), "dev · offline");
            assert.equal(formatHostBadge({name: "dev", daemonId: dev.daemon_id}), "dev · 12345678");
            assert.equal(formatHostBadge({name: "dev", role: null, daemonId: "<invalid>"}), "dev");
        """)

    def test_standalone_and_invalid_discovery(self):
        self.run_module("""
            assert.deepEqual(calls, []);
            assert.ok(element.hidden && !ui.isActive());
            route("", "", "");
            for (response of [Error("404 private"), null, {hosts: []}, {mode: "workspace", hosts: {}}]) {
              assert.equal(await refresh(), false);
              assert.ok(element.hidden && !ui.isActive());
              route("", "", "");
              assert.deepEqual(calls.splice(0), [["GET", "/workspace/hosts", undefined]]);
              assert.doesNotMatch(element.textContent, /private/);
            }
            assert.deepEqual(selections, []);
        """)

    def test_workspace_options_and_default_host(self):
        self.run_module("""
            response = workspace;
            assert.equal(await refresh(), true);
            assert.deepEqual(calls, [["GET", "/workspace/hosts", undefined]]);
            assert.ok(ui.isActive() && !element.hidden && !select.disabled && alert.hidden);
            assert.ok(select["aria-label"]);
            assert.deepEqual(select.children.map(o => [o.tag, o.value, o.textContent, o.disabled]), [
              ["option", "local", "local", false], ["option", "dev", "dev", false],
              ["option", "lab", "lab (offline)", false], ["option", "lan", "lan (tunnel required)", true]
            ]);
            route("dev", "/d/dev", dev.daemon_id);
            await choose("lan");
            route("dev", "/d/dev", dev.daemon_id);
            assert.deepEqual(selections, []);
        """)

    def test_default_order_and_encoded_paths(self):
        self.run_module("""
            response = {...workspace, default_host: "lan", hosts: [lan, dev, local]};
            await refresh();
            route("local", "/d/local", local.daemon_id);
            const other = {...dev, name: "dev / lab"};
            response = {...workspace, default_host: "absent", hosts: [lan, other, offline]};
            await refresh();
            route(other.name, "/d/dev%20%2F%20lab", dev.daemon_id);
            response = {...workspace, hosts: [lan]};
            await refresh();
            route("", "", "");
            assert.ok(select.disabled);
            assert.deepEqual(selections, []);
        """)

    def test_switch_clears_alert_and_refresh_preserves_choice(self):
        self.run_module("""
            response = workspace;
            await refresh();
            ui.setMismatch(mismatch);
            assert.ok(!alert.hidden);
            await choose("local");
            route("local", "/d/local", local.daemon_id);
            assert.ok(alert.hidden);
            const updated = {...local, daemon_id: "fresh-id"};
            response = {...workspace, hosts: [dev, offline, updated]};
            await refresh();
            route("local", "/d/local", updated.daemon_id);
            await choose("lab");
            route("lab", "/d/lab", "");
            assert.deepEqual(selections, [local, offline]);
        """)

    def test_identity_stays_pinned_until_reconnect(self):
        self.run_module("""
            response = workspace;
            await refresh();
            ui.setMismatch(mismatch);
            assert.ok(!alert.hidden);
            assert.match(alert.textContent, /dev.*mismatch.*12345678.*87654321/i);
            route("dev", "/d/dev", dev.daemon_id);
            response = {...workspace, default_host: "local", hosts: [local, changed]};
            await refresh();
            route("dev", "/d/dev", dev.daemon_id);
            assert.deepEqual(selections, []);
            await retry.onclick();
            assert.equal(calls.length, 3);
            assert.ok(alert.hidden && !retry.disabled);
            route("dev", "/d/dev", changed.daemon_id);
            assert.deepEqual(selections, [changed]);
            ui.setMismatch({code: "host_offline"});
            assert.match(alert.textContent, /dev.*offline/i);
            ui.clearMismatch();
            assert.ok(alert.hidden);
            route("dev", "/d/dev", changed.daemon_id);
        """)

    def test_losing_proxy_access_does_not_change_the_destination(self):
        self.run_module("""
            response = workspace;
            await refresh();
            response = {...workspace, default_host: "local", hosts: [local, {...dev, proxied: false}]};
            await refresh();
            route("dev", "/d/dev", dev.daemon_id);
            assert.ok(!alert.hidden && select.children[1].disabled);
            await choose("local");
            route("local", "/d/local", local.daemon_id);
            assert.ok(alert.hidden);
            assert.deepEqual(selections, [local]);
        """)

    def test_failed_reconnect_never_falls_back_to_local(self):
        self.run_module("""
            response = workspace;
            await refresh();
            ui.setMismatch({code: "host_offline"});
            for (response of [Error("private"), {...workspace, hosts: [local]},
                {...workspace, hosts: [local, {...dev, proxied: false}]},
                {...workspace, hosts: [local, {...dev, reachable: false, daemon_id: null}]}]) {
              await retry.onclick();
              assert.ok(!element.hidden && !alert.hidden && !retry.disabled);
              assert.match(alert.textContent, /offline/i);
              assert.doesNotMatch(alert.textContent, /private/);
              route("dev", "/d/dev", dev.daemon_id);
              assert.deepEqual(selections, []);
            }
            response = workspace;
            await retry.onclick();
            assert.ok(alert.hidden);
            assert.deepEqual(selections, [dev]);
        """)

    def test_switch_during_reconnect_ignores_late_response(self):
        self.run_module("""
            response = workspace;
            await refresh();
            ui.setMismatch(mismatch);
            let finish;
            response = new Promise(resolve => finish = resolve);
            const pending = retry.onclick();
            assert.ok(retry.disabled);
            await retry.onclick();
            await choose("local");
            finish({...workspace, hosts: [changed]});
            await pending;
            assert.equal(calls.length, 2);
            assert.ok(alert.hidden && !retry.disabled);
            route("local", "/d/local", local.daemon_id);
            assert.deepEqual(selections, [local]);
        """)

    def test_late_retry_cannot_overwrite_a_newer_probe(self):
        self.run_module("""
            response = workspace;
            await refresh();
            ui.setMismatch(mismatch);
            let finish;
            response = new Promise(resolve => finish = resolve);
            const pending = retry.onclick();
            response = {...workspace, hosts: [local, changed]};
            await refresh();
            finish({...workspace, hosts: [local]});
            await pending;
            assert.match(alert.textContent, /mismatch/i);
            route("dev", "/d/dev", dev.daemon_id);
            assert.deepEqual(selections, []);
        """)


if __name__ == "__main__":
    unittest.main()
