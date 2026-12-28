"""Offline contract and behavior checks for the Wave 4 deck controls."""
from pathlib import Path
import re
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "web/deck_ux.js"
CSS = ROOT / "web/deck_ux.css"
NODE = shutil.which("node")


class DeckAssets(unittest.TestCase):
    def test_assets(self):
        for path in (JS, CSS):
            with self.subTest(asset=path.name):
                self.assertTrue(path.is_file())
                self.assertTrue(path.read_text(encoding="utf-8").strip())

    @unittest.skipUnless(NODE, "Node.js is unavailable")
    def test_javascript_syntax(self):
        result = subprocess.run([NODE, "--check", "web/deck_ux.js"], cwd=ROOT,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_no_html_injection_sinks_or_external_urls(self):
        for path in (JS, CSS):
            with self.subTest(asset=path.name):
                source = path.read_text(encoding="utf-8")
                self.assertNotRegex(source, r"\b(?:innerHTML|outerHTML|insertAdjacentHTML|document\s*\.\s*write(?:ln)?)\b")
                self.assertNotRegex(source, r"(?i)\b(?:https?|wss?|ftp):|//[^\s/]|@import\b")

    def test_routes_match_daemon_contract(self):
        contract = (ROOT / "docs/orbitd-contract.md").read_text(encoding="utf-8")
        allowed = set(re.findall(r"`GET (/api/[^`\s?]+)`", contract))
        source = JS.read_text(encoding="utf-8")
        paths = re.findall(r"""/api/[^`'"\s]+""", source)
        self.assertEqual(len(paths), source.count("/api/"))
        self.assertIn("/api/groups/${groupId}/snapshot", paths)
        for path in paths:
            self.assertIn(path.replace("${groupId}", "<id>"), allowed)

    def test_exports_and_styles(self):
        source = JS.read_text(encoding="utf-8")
        for name in ("createActivityPulse", "createShortcutManager", "createSnapshotDialog"):
            self.assertRegex(source, rf"\bexport\s+function\s+{name}\s*\(")
        css = CSS.read_text(encoding="utf-8")
        for state in ("active", "recent", "idle"):
            self.assertIn(f'.activity-dot[data-activity="{state}"]', css)
        for selector in (".snapshot-panel", ".snapshot-bar", ".snapshot-md"):
            self.assertIn(selector, css)


@unittest.skipUnless(NODE, "Node.js is unavailable")
class DeckBehavior(unittest.TestCase):
    def run_module(self, script):
        imports = """
            import assert from "node:assert/strict";
            import {createActivityPulse, createShortcutManager, createSnapshotDialog} from "./web/deck_ux.js";
        """
        result = subprocess.run([NODE, "--input-type=module"], input=imports + script,
                                cwd=ROOT, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_activity_ages_only_from_advancing_sequences(self):
        self.run_module("""
            const pulse = createActivityPulse();
            assert.equal(pulse.status(1, 0), "idle");
            for (const seq of [null, -1, 0]) pulse.noteSeq(1, seq, 0);
            assert.equal(pulse.status(1, 0), "idle");
            pulse.noteSeq(1, 5, 0);
            pulse.noteSeq(1, 5, 4000);
            pulse.noteSeq(1, 2, 4500);
            pulse.noteSeq(1, 4, 4900);
            assert.equal(pulse.status(1, 5000), "active");
            assert.equal(pulse.status(1, 5001), "recent");
            assert.equal(pulse.status(1, 30000), "recent");
            assert.equal(pulse.status(1, 30001), "idle");
            pulse.noteSeq(1, 6, 31000);
            pulse.noteSeq(2, 1, 31000);
            assert.equal(pulse.status(1, 31000), "active");
            pulse.clear(1);
            assert.equal(pulse.status(1, 31000), "idle");
            assert.equal(pulse.status(2, 31000), "active");
            pulse.clear();
            assert.equal(pulse.status(2, 31000), "idle");
        """)

    def test_activity_badge_and_custom_intervals(self):
        self.run_module("""
            const pulse = createActivityPulse({activeMs: 0, recentMs: 1});
            const badge = {dataset: {}, setAttribute(key, value) { this[key] = value; }};
            pulse.noteSeq(3, 1, 100);
            for (const [time, state] of [[100, "active"], [101, "recent"], [102, "idle"]]) {
              assert.equal(pulse.status(3, time), state);
              pulse.applyBadge(badge, state);
              assert.equal(badge.dataset.activity, state);
              assert.ok(badge["aria-label"].includes(state));
            }
        """)

    def test_shortcuts_and_listener_lifecycle(self):
        self.run_module("""
            const target = new EventTarget(), actions = [];
            let modal = false, editing = false;
            const shortcuts = createShortcutManager({
              target, isModalOpen: () => modal, isEditable: el => editing && el === target,
              onSelectIndex: i => actions.push(i), onFocusComposer: () => actions.push("focus"),
              onOpenSnapshot: () => actions.push("snapshot")
            });
            function press(key, modifiers = {}) {
              const event = new Event("keydown", {cancelable: true});
              Object.assign(event, {key, altKey: true}, modifiers);
              target.dispatchEvent(event);
              return event.defaultPrevented;
            }
            assert.equal(press("1"), false);
            shortcuts.attach();
            shortcuts.attach();
            for (const key of "123456789dDsS") assert.ok(press(key));
            assert.deepEqual(actions.splice(0), [0, 1, 2, 3, 4, 5, 6, 7, 8, "focus", "focus", "snapshot", "snapshot"]);
            for (const key of ["0", "10", "x", "ArrowUp"]) assert.equal(press(key), false);
            for (const key of "2ds") {
              for (const mods of [{altKey: false}, {shiftKey: true}, {ctrlKey: true}, {metaKey: true}])
                assert.equal(press(key, mods), false);
              modal = true;
              assert.equal(press(key), false);
              modal = false;
              editing = true;
              assert.equal(press(key), false);
              editing = false;
            }
            shortcuts.detach();
            assert.equal(press("D"), false);
            assert.deepEqual(actions, []);
            const event = {key: "9", altKey: true, preventDefault() { this.defaultPrevented = true; }};
            shortcuts.handleKeydown(event);
            assert.ok(event.defaultPrevented);
            assert.deepEqual(actions, [8]);
        """)

    # Model the Orbit helpers without a browser or external DOM packages.
    helpers = r"""
        function node(tag, className, textContent = "") {
          return {
            tag, className, textContent, children: [],
            append(...items) { this.children.push(...items); },
            setAttribute(key, value) { this[key] = value; }
          };
        }
        const icon = () => node("svg");
        const button = (label, onclick) => Object.assign(node("button", "", label), {onclick});
        function all(el) { return [el, ...el.children.flatMap(all)]; }
        const snapshot = {group: {name: "<test>"}, sessions: [{}, {}], handoffs: [{}],
                          markdown: "# <test>\n\n    <b>ready</b>\n"};
        const paths = [], copies = [];
        let response = snapshot;
        function request(path) {
          paths.push(path);
          if (response instanceof Error) throw response;
          return response;
        }
        function dialog(copyText) {
          const {element, load} = createSnapshotDialog({node, icon, button, request, copyText});
          const items = all(element);
          return {
            load, items, pre: items.find(el => el.tag === "pre"),
            status: items.find(el => el.role === "status"),
            copy: items.find(el => el.textContent === "Copy Markdown"),
            refresh: items.find(el => el.textContent === "Refresh")
          };
        }
    """

    def test_snapshot_text_copy_and_refresh(self):
        self.run_module(self.helpers + """
            const {load, items, pre, status, copy, refresh} = dialog(text => copies.push(text));
            assert.ok(copy.disabled);
            await load(8);
            assert.ok(items.some(el => el.textContent === "<test>"));
            assert.ok(items.some(el => el.textContent === "2 sessions · 1 handoff"));
            assert.equal(pre.className, "snapshot-md");
            assert.equal(pre.textContent, snapshot.markdown);
            assert.equal(pre.children.length, 0);
            await copy.onclick();
            assert.deepEqual(copies, [snapshot.markdown]);
            assert.match(status.textContent, /copied/i);
            response = Error("raw failure");
            await refresh.onclick();
            assert.equal(pre.textContent, "");
            assert.ok(copy.disabled && !refresh.disabled);
            assert.match(status.textContent, /retry/i);
            assert.ok(!status.textContent.includes("raw failure"));
            response = {...snapshot, sessions: [], handoffs: [], markdown: "Updated"};
            await refresh.onclick();
            assert.deepEqual(paths, Array(3).fill("/api/groups/8/snapshot"));
            assert.ok(items.some(el => el.textContent === "0 sessions · 0 handoffs"));
            await copy.onclick();
            assert.equal(copies[1], "Updated");
        """)

    def test_snapshot_clipboard_and_stale_load(self):
        self.run_module(self.helpers + """
            const clipboard = {async writeText(text) { copies.push(text); }};
            Object.defineProperty(globalThis, "navigator", {value: {clipboard}});
            const {load, pre, status, copy, refresh} = dialog();
            let finish;
            response = new Promise(resolve => finish = resolve);
            const first = load(1);
            assert.ok(refresh.disabled && copy.disabled);
            response = snapshot;
            await load(2);
            finish({...snapshot, markdown: "Old group"});
            await first;
            assert.equal(pre.textContent, snapshot.markdown);
            await copy.onclick();
            assert.deepEqual(copies, [snapshot.markdown]);
            clipboard.writeText = async () => { throw Error("denied"); };
            await copy.onclick();
            assert.match(status.textContent, /failed/i);
            assert.ok(!copy.disabled);
            assert.equal(pre.textContent, snapshot.markdown);
        """)

    def test_stale_copy_cannot_enable_copy_after_failed_load(self):
        self.run_module(self.helpers + """
            let finish;
            const {load, status, copy} = dialog(() => new Promise(resolve => finish = resolve));
            await load(1);
            const pending = copy.onclick();
            assert.ok(copy.disabled);
            response = Error("offline");
            await load(2);
            finish();
            await pending;
            assert.ok(copy.disabled);
            assert.match(status.textContent, /retry/i);
        """)
