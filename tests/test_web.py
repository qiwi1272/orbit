"""Headless checks for Orbit's zero-build browser client."""
from html.parser import HTMLParser
from pathlib import Path
import re
import shutil
import subprocess
import unittest
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"
ASSETS = ("index.html", "app.js", "app.css")


class AssetLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        for name, value in attrs:
            if (tag, name) in (("script", "src"), ("link", "href")) and value:
                self.links.append((tag, urlsplit(value.strip())))


class WebTests(unittest.TestCase):
    def test_web_assets(self):
        for name in ASSETS:
            with self.subTest(asset=name):
                self.assertTrue((WEB / name).is_file())
                self.assertTrue((WEB / name).read_text(encoding="utf-8").strip())

    def test_local_scripts_and_styles(self):
        page = AssetLinks()
        page.feed((WEB / "index.html").read_text(encoding="utf-8"))
        page.close()
        for tag, url in page.links:
            with self.subTest(tag=tag, url=url.geturl()):
                self.assertNotIn(url.scheme, ("http", "https"))
                self.assertFalse(url.netloc, "Protocol-relative CDN URL")
        paths = {(tag, url.path) for tag, url in page.links}
        self.assertIn(("script", "/static/app.js"), paths)
        self.assertIn(("link", "/static/app.css"), paths)
        # Optional terminal bundles load dynamically when the host provides them.
        source = (WEB / "app.js").read_text(encoding="utf-8")
        bundles = re.findall(r"""loadAsset\(["']([^"']+)["']""", source)
        self.assertIn("/vendor/xterm.js", bundles)
        self.assertIn("/vendor/xterm.css", bundles)
        self.assertIn("/vendor/addon-fit.js", bundles)
        for path in bundles:
            self.assertTrue(path.startswith("/vendor/"), path)

    def test_no_html_injection_sinks(self):
        source = (WEB / "app.js").read_text(encoding="utf-8")
        self.assertNotRegex(source, r"\b(?:innerHTML|outerHTML|insertAdjacentHTML|document\.write(?:ln)?)\b")

    def test_dynamic_grid(self):
        html = (WEB / "index.html").read_text(encoding="utf-8")
        js = (WEB / "app.js").read_text(encoding="utf-8")
        css = (WEB / "app.css").read_text(encoding="utf-8")
        self.assertIn('data-view="grid" aria-label="Grid" title="Grid"', html)
        self.assertIn('<use href="#grid"/></svg><span>Grid</span>', html)
        self.assertNotIn("2×2 Grid", html + js)
        self.assertIn("const MAX_GRID_PANES = 16;", js)
        self.assertIn(".slice(0, MAX_GRID_PANES)", js)
        self.assertNotIn(".slice(0, 4)", js)
        self.assertIn('stage.style.setProperty("--grid-cols", String(cols))', js)
        self.assertIn("stage.dataset.panes = String(visible.length)", js)
        self.assertIn('visible.length ? `Grid (${visible.length})` : "Grid"', js)
        self.assertIn("grid-template-columns: repeat(var(--grid-cols, 2), minmax(0, 1fr))", css)
        self.assertRegex(css, r"#stage\.grid:has\(> \.pane:nth-child\(5\)\)\s*\{"
                              r"[^}]*grid-auto-rows: minmax\(210px, 1fr\);[^}]*overflow-y: auto")

    def test_split_worker_columns(self):
        css = (WEB / "app.css").read_text(encoding="utf-8")
        for workers, columns in ((3, 2), (7, 3), (13, 4)):
            with self.subTest(workers=workers):
                selector = f".workers:has(.pane:nth-child({workers}))"
                rule = f"grid-template-columns: repeat({columns}, minmax(0, 1fr))"
                self.assertRegex(css, re.escape(selector) + r"\s*\{[^}]*" + re.escape(rule))

    def test_routes_match_daemon_contract(self):
        contract = (ROOT / "docs/orbitd-contract.md").read_text(encoding="utf-8")
        allowed = set(re.findall(r"`(?:GET|POST|PATCH|DELETE|WS) (/(?:api|ws)/[^` ]+)`", contract))
        # Keep suffixes after template expressions, e.g. /groups/${group.id}/events.
        route = re.compile(r"""/(?:api|ws)/(?:\$\{[^}]+\}|[^$`'"?#\s<>()])+""")
        used = set()
        for name in ASSETS:
            for path in route.findall((WEB / name).read_text(encoding="utf-8")):
                with self.subTest(asset=name, path=path):
                    normalized = re.sub(r"/(?:\$\{[^}]+\}|\d+)(?=/|$)", "/<id>", path)
                    self.assertIn(normalized, allowed)
                    used.add(normalized)
        self.assertIn("/api/sessions", used)
        self.assertIn("/ws/sessions/<id>", used)

    def test_terminal_fit_host_and_scrollback(self):
        html = (WEB / "index.html").read_text(encoding="utf-8")
        css = (WEB / "app.css").read_text(encoding="utf-8")
        js = (WEB / "app.js").read_text(encoding="utf-8")
        self.assertIn('class="icon repaint"', html)
        self.assertIn(".term-host", css)
        self.assertIn('node("div", "term-host")', js)
        self.assertIn("try { terminal.fit(); } catch {}", js)
        self.assertIn("prepareInitialReplay(bytes, s.harness)", js)
        self.assertIn("if (replay.autoRepaint) autoRepaintPending = true", js)
        self.assertNotRegex(js, r"\b(?:AGY|CODEX)_RECOVER\b")
        match = re.search(r"scrollback:\s*(\d+)", js)
        self.assertIsNotNone(match)
        self.assertGreaterEqual(int(match.group(1)), 10000)

    @unittest.skipUnless(shutil.which("node"), "Node.js is unavailable")
    def test_initial_replay_preserves_inline_scrollback(self):
        js = (WEB / "app.js").read_text(encoding="utf-8")
        start = js.index("const ALT_ENTERS =")
        helpers = js[start:js.index("function mount(", start)]
        script = """
            import assert from "node:assert/strict";
            const encoder = new TextEncoder();
        """ + helpers + r"""
            for (const harness of ["agy", "codex"]) {
              for (const length of [16384, 240000, 262144]) {
                const suffix = "\x1b[2Jnew frame\x1b[1;1H\x1b[Jlast frame";
                const bytes = encoder.encode("x".repeat(length - suffix.length) + suffix);
                const {chunks, autoRepaint} = prepareInitialReplay(bytes.slice(), harness);
                assert.equal(chunks.length, 1);
                assert.equal(chunks[0].length, length);
                assert.deepEqual(chunks[0], bytes);
                assert.doesNotMatch(new TextDecoder().decode(chunks[0]), /\x1b\[\?(1049|1000|1002|1003)h/);
                assert.equal(autoRepaint, false);
              }
              for (const mode of [1049, 1047, 47]) {
                const bytes = encoder.encode("history\x1b[?" + mode + "h\x1b[2Jscreen");
                assert.deepEqual(prepareInitialReplay(bytes.slice(), harness), {chunks: [bytes], autoRepaint: true});
                assert.deepEqual(prepareInitialReplay(bytes.slice(), "shell"), {chunks: [bytes], autoRepaint: false});
              }
              const intact = encoder.encode("😊 history");
              const partial = Uint8Array.of(0x9f, 0x98, 0x80, ...intact);
              assert.deepEqual(prepareInitialReplay(partial, harness), {chunks: [intact], autoRepaint: false});
            }
        """
        result = subprocess.run(["node", "--input-type=module"], cwd=ROOT, input=script,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_incremental_reconciliation_and_manage_modal(self):
        css = (WEB / "app.css").read_text(encoding="utf-8")
        js = (WEB / "app.js").read_text(encoding="utf-8")
        for symbol in ("function manageProject(", "function archiveProject(", "function deleteProject(",
                       "function archiveGroup(", "function deleteGroup(", "include_archived=1",
                       "showArchived", "activeDeck", "function setTeam(", "Number.isFinite(width)"):
            self.assertIn(symbol, js)
        self.assertIn(".manage-panel", css)
        self.assertIn(".archived-toggle", css)
        self.assertNotIn("delete-group", js)
        rail_start = js.index("function chatRow(")
        rail_end = js.index("function welcome(", rail_start)
        rail_src = js[rail_start:rail_end]
        self.assertNotIn("delete-session", rail_src)
        self.assertNotIn("delete-group", rail_src)

    def test_wave2_panels_wired(self):
        html = (WEB / "index.html").read_text(encoding="utf-8")
        js = (WEB / "app.js").read_text(encoding="utf-8")
        self.assertIn('id="ops-hub"', html)
        self.assertIn('/static/panels.css', js)
        self.assertIn('/static/panels.js', js)
        self.assertIn("createForgejoPanel", js)
        self.assertIn("createWorktreesPanel", js)
        self.assertIn("function openWorktrees(", js)

    def test_wave3_board_tools_and_lan_panel_wired(self):
        html = (WEB / "index.html").read_text(encoding="utf-8")
        js = (WEB / "app.js").read_text(encoding="utf-8")
        self.assertIn('href="/static/board_tools.css"', html)
        self.assertIn('id="ops-hub"', html)
        self.assertIn('from "/static/board_tools.js"', js)
        for symbol in ("createBoardFilter", "createPromptHistory", "createLanStatusPanel", "function restartSession("):
            self.assertIn(symbol, js)

    def test_wave4_deck_ux_wired(self):
        html = (WEB / "index.html").read_text(encoding="utf-8")
        js = (WEB / "app.js").read_text(encoding="utf-8")
        self.assertIn('href="/static/deck_ux.css"', html)
        self.assertIn('from "/static/deck_ux.js"', js)
        for symbol in ("createActivityPulse", "createShortcutManager", "createSnapshotDialog",
                       "function openSnapshot(", "activity-dot", "deckShortcuts.attach()"):
            self.assertIn(symbol, js)

    def test_wave5_workspace_ops_wired(self):
        html = (WEB / "index.html").read_text(encoding="utf-8")
        js = (WEB / "app.js").read_text(encoding="utf-8")
        self.assertIn('href="/static/workspace_ops.css"', html)
        self.assertIn('id="ops-hub"', html)
        self.assertIn('from "/static/workspace_ops.js"', js)
        for symbol in ("createHealthBar", "createBatchModal", "createDoctorModal",
                       "createWorktreePruneBar", "function openBatch("):
            self.assertIn(symbol, js)

    def test_wave6_search_ui_and_effort_wired(self):
        html = (WEB / "index.html").read_text(encoding="utf-8")
        js = (WEB / "app.js").read_text(encoding="utf-8")
        self.assertIn('id="search-all"', html)
        self.assertIn('/static/search_ui.css', js)
        self.assertIn('/static/search_ui.js', js)
        for symbol in ("createSearchModal", "createLogExportDialog", "createTimelineView",
                       "function openTimeline(", "function openLog(", "function chooseEffort("):
            self.assertIn(symbol, js)

    def test_wave7_portable_and_remotes_wired(self):
        html = (WEB / "index.html").read_text(encoding="utf-8")
        js = (WEB / "app.js").read_text(encoding="utf-8")
        self.assertIn('id="ops-hub"', html)
        self.assertIn('/static/portable_ui.css', js)
        self.assertIn('/static/portable_ui.js', js)
        for symbol in ("createPortableModal", "createRemotesPanel", "shared background server"):
            self.assertIn(symbol, js)

    def test_wave8_fleet_and_shared_servers_wired(self):
        html = (WEB / "index.html").read_text(encoding="utf-8")
        js = (WEB / "app.js").read_text(encoding="utf-8")
        self.assertIn('id="ops-hub"', html)
        self.assertIn('/static/fleet_ui.css', js)
        self.assertIn('/static/fleet_ui.js', js)
        for symbol in ("createSharedServerPanel", "createFleetPanel", "createCodexProfileSelect",
                       "chooseCodexProfile", "loadCodexProfiles"):
            self.assertIn(symbol, js)

    def test_wave9_host_switcher_wired(self):
        html = (WEB / "index.html").read_text(encoding="utf-8")
        js = (WEB / "app.js").read_text(encoding="utf-8")
        self.assertIn('href="/static/host_switcher.css"', html)
        self.assertIn('from "/static/host_switcher.js"', js)
        for symbol in ("createHostSwitcher", "formatHostBadge", "hostSwitcher.apiPrefix()",
                       "hostSwitcher.wsPrefix()", "X-Orbit-Expected-Daemon-Id",
                       "daemon_mismatch", "host_offline"):
            self.assertIn(symbol, js)

    def test_wave14_settings_git_remotes_and_files_wired(self):
        html = (WEB / "index.html").read_text(encoding="utf-8")
        js = (WEB / "app.js").read_text(encoding="utf-8")
        self.assertIn('href="/static/ops_hub.css"', html)
        self.assertIn('/static/settings_ui.css', js)
        self.assertIn('/static/files_ui.css', js)
        self.assertIn('/static/settings_ui.js', js)
        self.assertIn('/static/files_ui.js', js)
        for symbol in ("createSettingsPanel", "createFilesPanel", "createGitRemotesPanel",
                       "function openFiles(", "function openGitRemotes(", "function openRepo(",
                       "function openOpsHub(", "Settings & Remotes", "onOpenFiles",
                       "Revoke all browser sessions", "/api/auth/revoke-all"):
            self.assertIn(symbol, js)

    def test_wave16_consolidated_toolbar_and_lazy_css(self):
        html = (WEB / "index.html").read_text(encoding="utf-8")
        # Initial HTML loads only core shell stylesheets; modal stylesheets load lazily.
        for eager in ("app.css", "board_tools.css", "deck_ux.css", "workspace_ops.css",
                      "host_switcher.css", "ops_hub.css"):
            self.assertIn(f'href="/static/{eager}"', html)
        for lazy in ("panels.css", "search_ui.css", "portable_ui.css",
                     "fleet_ui.css", "settings_ui.css", "files_ui.css"):
            self.assertNotIn(f'href="/static/{lazy}"', html)
        # Consolidated toolbar replaces 5 separate ops pills with one #ops-hub button.
        self.assertIn('id="ops-hub"', html)
        for removed in ('id="lan-status"', 'id="forgejo"', 'id="doctor"', 'id="portable"', 'id="fleet"'):
            self.assertNotIn(removed, html)

    def test_wave17_md_image_and_terminal_links_wired(self):
        js = (WEB / "app.js").read_text(encoding="utf-8")
        self.assertIn('from "/static/term_links.js"', js)
        self.assertIn("createTerminalLinkProvider", js)
        self.assertIn("linkHandler: {activate() {}}", js)
        self.assertIn("apiPrefix: () => hostSwitcher.apiPrefix()", js)
        self.assertTrue((WEB / "md_viewer.js").is_file())
        self.assertTrue((WEB / "term_links.js").is_file())

    def test_toolbar_and_project_actions_can_wrap(self):
        css = (WEB / "app.css").read_text(encoding="utf-8")
        for selector in ("#toolbar", "#context", ".context-actions"):
            with self.subTest(selector=selector):
                self.assertRegex(css, re.escape(selector) + r"\s*\{[^}]*flex-wrap:\s*wrap")
        self.assertRegex(css, r"\.context-actions\s*\{[^}]*max-width:\s*100%")

    def run_settings_client(self, checks):
        js = (WEB / "app.js").read_text(encoding="utf-8")
        # Run the actual connection, host selection and dialog handlers without starting a terminal.
        client = js[js.index("const $ ="):js.index("async function spawn(")]
        helpers = r"""
            import assert from "node:assert/strict";
            import {createCodexProfileSelect} from "./web/fleet_ui.js";
            import {createTabbedPanel, createOpsHub} from "./web/ops_hub.js";
            const nodes = new Map();
            function element(tag) {
              return {
                tag, children: [], dataset: {}, value: "", classList: {add() {}, remove() {}},
                get firstChild() { return this.children[0] ?? null; },
                get options() { return this.children; },
                append(...items) { this.children.push(...items); },
                add(item) { this.append(item); },
                prepend(item) { this.children.unshift(item); },
                replaceChildren(...items) { this.children = items; },
                addEventListener(type, listener) { this["on" + type] = listener; },
                showModal() { this.open = true; }, close() { this.open = false; },
                setAttribute() {}, focus() {}, insertBefore() {}, scrollIntoView() {},
                querySelector(key) {
                  if (!nodes.has(key)) nodes.set(key, element(key));
                  return nodes.get(key);
                }
              };
            }
            function Option(text, value) { this.value = value; }
            const document = Object.assign(element(), {
              head: element("head"),
              createElement: element, createElementNS: (_, tag) => element(tag), querySelectorAll: () => []
            });
            const window = element(), location = {host: "localhost"};
            function setInterval() {}
            function createActivityPulse() {}
            function createHostSwitcher({onSelectHost}) {
              return {onSelectHost, isActive: () => false, apiPrefix: () => "", expectedDaemonId: () => ""};
            }
            function closeStreams() {}
            function render() {}
            const chats = () => [], projectGroups = () => [];
            let onSaved, lastPanel, initialLoad;
            function createSettingsPanel(options) { onSaved = options.onSaved; return createRemotesPanel(); }
            function createRemotesPanel() { return {element: element(), refresh() {}}; }
            function servicePanel() {
              return lastPanel = {element: element(), loads: 0, refresh() { this.loads++; return initialLoad; }};
            }
            const createForgejoPanel = servicePanel, createGitRemotesPanel = servicePanel,
                  createLanStatusPanel = servicePanel;
            const createWorktreesPanel = servicePanel, createWorktreePruneBar = () => ({element: element()});
            const createDoctorModal = servicePanel, createPortableModal = servicePanel,
                  createFleetPanel = servicePanel, createSharedServerPanel = servicePanel;
            const fakeModules = {
              settings_ui: {createSettingsPanel},
              portable_ui: {createRemotesPanel, createPortableModal},
              panels: {createForgejoPanel, createGitRemotesPanel, createWorktreesPanel},
              fleet_ui: {createFleetPanel, createSharedServerPanel, createCodexProfileSelect},
            };
            const calls = [], replies = {
              "/api/health": {bind_mode: "loopback"},
              "/api/auth/me": {authenticated: true, role: "controller", loopback: true},
              "/api/projects?include_archived=1": {projects: []}, "/api/sessions": {sessions: []},
              "/api/groups": {groups: []}, "/api/accounts": {accounts: []},
              "/api/shared-servers": {profiles: [{name: "dev"}, {name: "light"}]}
            };
            async function fetch(path) {
              calls.push(path);
              const body = await replies[path];
              return {ok: !!body, status: body ? 200 : 404, json: async () => body};
            }
            const settle = () => new Promise(resolve => setImmediate(resolve));
            function projectHarness() {
              $("#new-project").onclick();
              const form = $("#content").children[0];
              return form.children.find(field => field.textContent === "Default harness").children[0].value;
            }
            function openSettingsFromHost() {
              $("#host").onclick();
              return $("#content").children[1].children[0].onclick();
            }
        """
        client = client.replace(
            'const p = import(jsHref)',
            'const p = Promise.resolve(fakeModules[name])'
        )
        result = subprocess.run(["node", "--input-type=module"], cwd=ROOT, input=helpers + client + checks,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is unavailable")
    def test_effective_project_and_codex_defaults(self):
        self.run_settings_client("""
            replies["/api/settings"] = {settings: {default_harness: "agy"},
              effective: {default_harness: "shell", default_codex_profile: "light"}};
            await refresh();
            await settle();
            assert.equal(projectHarness(), "shell");
            const harness = chooseHarness("codex", harnesses);
            const profile = chooseCodexProfile(harness);
            assert.equal(profile.value, "light");
            harness.value = "agy";
            harness.onchange();
            assert.ok(profile.disabled);
            assert.equal(profile.value, "");
            harness.value = "codex";
            harness.onchange();
            assert.equal(profile.value, "light");
            await refresh();
            assert.equal(calls.filter(path => path === "/api/settings").length, 1);
            // Accounts poll is throttled between ticks unless forced.
            assert.equal(calls.filter(path => path === "/api/accounts").length, 1);

            await openSettingsFromHost();
            onSaved({effective: {default_harness: "codex", default_codex_profile: "dev"}});
            assert.equal(projectHarness(), "codex");
            assert.equal(chooseCodexProfile(harness).value, "dev");
            onSaved({effective: {default_harness: "unknown", default_codex_profile: "missing"}});
            assert.equal(projectHarness(), "agy");
            profile.value = "dev";
            harness.onchange();
            assert.equal(profile.value, "dev");
        """)

    @unittest.skipUnless(shutil.which("node"), "Node.js is unavailable")
    def test_host_switch_and_late_settings_responses(self):
        self.run_settings_client("""
            let finishRead, finishPoll;
            replies["/api/settings"] = new Promise(resolve => finishRead = resolve);
            await refresh();
            assert.equal($("#connection").className, "online");
            await openSettingsFromHost();
            onSaved({effective: {default_harness: "shell"}});
            finishRead({effective: {default_harness: "codex"}});
            await settle();
            assert.equal(projectHarness(), "shell");

            replies["/api/health"] = new Promise(resolve => finishPoll = resolve);
            const oldPoll = refresh();
            replies["/api/health"] = {};
            replies["/api/settings"] = new Promise(resolve => finishRead = resolve);
            hostSwitcher.onSelectHost();
            assert.deepEqual(effectiveSettings, {});
            assert.deepEqual(codexProfiles, []);
            await settle();
            assert.equal(calls.filter(path => path === "/api/settings").length, 2);
            finishPoll({});
            await oldPoll;
            delete replies["/api/settings"];  // An older daemon returns 404.
            hostSwitcher.onSelectHost();
            await settle();
            finishRead({effective: {default_harness: "codex"}});
            await settle();
            assert.equal(calls.filter(path => path === "/api/settings").length, 3);
            assert.equal($("#connection").className, "online");
            assert.equal(projectHarness(), "agy");
        """)

    @unittest.skipUnless(shutil.which("node"), "Node.js is unavailable")
    def test_settings_save_refreshes_only_the_open_service_panel(self):
        self.run_settings_client("""
            await refresh();
            for (const open of [() => openOpsHub("forge"), () => openOpsHub("lan"),
                                () => openGitRemotes({id: 1, name: "demo"})]) {
              await openSettingsFromHost();
              modal.close();
              let finish;
              initialLoad = new Promise(resolve => finish = resolve);
              open();
              await settle();
              const pending = onSaved({effective: {}});
              assert.equal(lastPanel.loads, 1);
              finish();
              await pending;
              assert.equal(lastPanel.loads, 2);
              modal.close();
              await onSaved({effective: {}});
              assert.equal(lastPanel.loads, 2);
            }
            let finish;
            initialLoad = new Promise(resolve => finish = resolve);
            openOpsHub("forge");
            await settle();
            const oldPanel = lastPanel;
            const pending = onSaved({effective: {}});
            openOpsHub("lan");
            await settle();
            finish();
            await pending;
            assert.equal(oldPanel.loads, 1);
            assert.equal(lastPanel.loads, 1);
        """)

    @unittest.skipUnless(shutil.which("node"), "Node.js is unavailable")
    def test_javascript_syntax(self):
        result = subprocess.run(["node", "--check", "web/app.js"], cwd=ROOT,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
