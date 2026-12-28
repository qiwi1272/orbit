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
        self.assertIn("prepareInitialReplay", js)
        self.assertIn("AGY_RECOVER", js)
        self.assertIn("CODEX_RECOVER", js)
        self.assertIn("CLEAR_HOME_J", js)
        self.assertIn("autoRepaintPending", js)
        match = re.search(r"scrollback:\s*(\d+)", js)
        self.assertIsNotNone(match)
        self.assertGreaterEqual(int(match.group(1)), 10000)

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
        self.assertIn('href="/static/panels.css"', html)
        self.assertIn('id="forgejo"', html)
        self.assertIn('from "/static/panels.js"', js)
        self.assertIn("createForgejoPanel", js)
        self.assertIn("createWorktreesPanel", js)
        self.assertIn("function openWorktrees(", js)

    def test_wave3_board_tools_and_lan_panel_wired(self):
        html = (WEB / "index.html").read_text(encoding="utf-8")
        js = (WEB / "app.js").read_text(encoding="utf-8")
        self.assertIn('href="/static/board_tools.css"', html)
        self.assertIn('id="lan-status"', html)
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
        self.assertIn('id="doctor"', html)
        self.assertIn('from "/static/workspace_ops.js"', js)
        for symbol in ("createHealthBar", "createBatchModal", "createDoctorModal",
                       "createWorktreePruneBar", "function openBatch("):
            self.assertIn(symbol, js)

    def test_wave6_search_ui_and_effort_wired(self):
        html = (WEB / "index.html").read_text(encoding="utf-8")
        js = (WEB / "app.js").read_text(encoding="utf-8")
        self.assertIn('href="/static/search_ui.css"', html)
        self.assertIn('id="search-all"', html)
        self.assertIn('from "/static/search_ui.js"', js)
        for symbol in ("createSearchModal", "createLogExportDialog", "createTimelineView",
                       "function openTimeline(", "function openLog(", "function chooseEffort("):
            self.assertIn(symbol, js)

    def test_wave7_portable_and_remotes_wired(self):
        html = (WEB / "index.html").read_text(encoding="utf-8")
        js = (WEB / "app.js").read_text(encoding="utf-8")
        self.assertIn('href="/static/portable_ui.css"', html)
        self.assertIn('id="portable"', html)
        self.assertIn('from "/static/portable_ui.js"', js)
        for symbol in ("createPortableModal", "createRemotesPanel", "shared background server"):
            self.assertIn(symbol, js)

    def test_wave8_fleet_and_shared_servers_wired(self):
        html = (WEB / "index.html").read_text(encoding="utf-8")
        js = (WEB / "app.js").read_text(encoding="utf-8")
        self.assertIn('href="/static/fleet_ui.css"', html)
        self.assertIn('id="fleet"', html)
        self.assertIn('from "/static/fleet_ui.js"', js)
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

    @unittest.skipUnless(shutil.which("node"), "Node.js is unavailable")
    def test_javascript_syntax(self):
        result = subprocess.run(["node", "--check", "web/app.js"], cwd=ROOT,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
