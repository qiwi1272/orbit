"""Offline DOM and asset checks for the workspace operations tabs."""
import os
from pathlib import Path
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "web/ops_hub.js"
CSS = ROOT / "web/ops_hub.css"
NODE = shutil.which("node")
NODE_ENV = os.environ.copy()
if not NODE:
    # Use VSCodium's Node runtime without starting the editor.
    launcher = Path(shutil.which("codium") or "/usr/share/codium/bin/codium").resolve()
    binary = launcher.parent.parent / "codium"
    if binary.is_file() and os.access(binary, os.X_OK):
        NODE = str(binary)
        NODE_ENV["ELECTRON_RUN_AS_NODE"] = "1"


class OpsHubAssets(unittest.TestCase):
    def test_self_contained_assets_and_safe_dom(self):
        for asset in (JS, CSS):
            with self.subTest(asset=asset.name):
                source = asset.read_text(encoding="utf-8")
                self.assertNotRegex(source, r"(?i)\b(?:innerHTML|outerHTML|insertAdjacentHTML|"
                                            r"""document\s*(?:\??\.\s*|\[\s*['"])write(?:ln)?|srcdoc)\b""")
                self.assertNotRegex(source, r"(?i)[a-z][a-z\d+.-]*://|//[^\s/]|@import\b|url\s*\(")

    def test_responsive_tab_strip(self):
        css = CSS.read_text(encoding="utf-8")
        for name in ("bg", "panel", "control", "mint", "line", "muted"):
            self.assertIn(f"var(--{name})", css)
        for token in (".ops-hub", "overflow-x: auto", ":focus-visible", "aria-selected",
                      "@media (max-width: 610px)"):
            self.assertIn(token, css)


HARNESS = r"""
    import assert from "node:assert/strict";
    import {createOpsHub, createTabbedPanel} from "./web/ops_hub.js";

    const loads = [], refreshes = [], changes = [], scrolled = [];
    let focused;
    function node(tag, className = "", text = "") {
      return {
        tag, className, children: [],
        get firstChild() { return this.children[0] ?? null; },
        get textContent() { return text + this.children.map(child => child.textContent).join(""); },
        set textContent(value) { this.children = []; text = String(value); },
        setAttribute(key, value) { this[key] = String(value); },
        append(...items) { this.children.push(...items); },
        replaceChildren(...items) { text = ""; this.children = items; },
        focus() { focused = this; },
        scrollIntoView(options) { scrolled.push([this, options.inline]); },
      };
    }
    const helpers = {node, icon: name => Object.assign(node("svg"), {name}),
      onTabChange: id => changes.push(id)};
    const all = el => [el, ...el.children.flatMap(all)];
    const role = (ui, name) => all(ui.element).find(el => el.role === name);
    const buttons = ui => all(ui.element).filter(el => el.role === "tab");
    const panel = ui => role(ui, "tabpanel");
    const retry = ui => all(panel(ui)).find(el => el.tag === "button" && el.textContent === "Retry");
    function instance(id) {
      return {element: node("article", "", id), refresh() { refreshes.push(id); }};
    }
    function tab(id, load = async () => instance(id)) {
      return {id, label: id, load() { loads.push(id); return load(); }};
    }
    function deferred() {
      let resolve, reject;
      const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
      return {promise, resolve, reject};
    }
    function checkSelection(ui, index) {
      const tabs = buttons(ui), body = panel(ui);
      assert.ok(body.id && tabs[index].id);
      assert.equal(body["aria-labelledby"], tabs[index].id);
      for (const [i, button] of tabs.entries()) {
        assert.equal(button.type, "button");
        assert.equal(button["aria-controls"], body.id);
        assert.equal(button["aria-selected"], String(i === index));
        assert.equal(button.tabIndex, i === index ? 0 : -1);
      }
    }
"""


@unittest.skipUnless(NODE, "Node.js or VSCodium is required")
class OpsHubBehavior(unittest.TestCase):
    def run_module(self, script):
        result = subprocess.run([NODE, "--input-type=module"], input=HARNESS + script, cwd=ROOT,
                                env=NODE_ENV, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_initial_selection_lazy_mount_and_cached_refresh(self):
        self.run_module(r"""
            const pending = deferred(), files = instance("files");
            const tabs = [tab("fleet"), {...tab("files", () => pending.promise), icon: "folder",
              label: "Files <img>"}, tab("settings")];
            const ui = createOpsHub({...helpers, tabs, initialTab: "files"});
            const strip = role(ui, "tablist");
            assert.ok(ui.element.className.split(" ").includes("ops-hub"));
            assert.equal(strip["aria-label"], "Workspace operations");
            assert.equal(buttons(ui)[1].textContent, "Files <img>");
            assert.equal(buttons(ui)[1].firstChild.name, "folder");
            assert.equal(ui.activeTab(), "files");
            assert.equal(ui.activeInstance(), null);
            assert.deepEqual(loads, ["files"]);
            assert.deepEqual(refreshes, []);
            assert.equal(role(ui, "status").textContent, "Loading…");
            checkSelection(ui, 1);
            const ready = ui.select("files");
            pending.resolve(files);
            await ready;
            assert.equal(ui.activeInstance(), files);
            assert.equal(panel(ui).firstChild, files.element);
            await buttons(ui)[0].onclick();
            checkSelection(ui, 0);
            assert.equal(panel(ui).textContent, "fleet");
            await ui.select("files");
            assert.equal(panel(ui).firstChild, files.element);
            await ui.select("files");
            await ui.select("unknown");
            assert.deepEqual(refreshes, ["files", "fleet", "files"]);
            await ui.refreshActive();
            await ui.select("files", {forceRefresh: true});
            assert.deepEqual(refreshes, ["files", "fleet", "files", "files", "files"]);
            assert.deepEqual(changes, ["files", "fleet", "files"]);
            assert.deepEqual(loads, ["files", "fleet"]);
        """)

    def test_tablist_labels_unique_ids_and_optional_refresh(self):
        self.run_module(r"""
            const tabs = [tab("a", () => ({element: node("div", "", "static")})), tab("b")];
            const first = createTabbedPanel({node, tabs, initialTab: "missing"});
            const second = createTabbedPanel({node, tabs, ariaLabel: "Tools"});
            assert.equal(role(first, "tablist")["aria-label"], "Sections");
            assert.equal(role(second, "tablist")["aria-label"], "Tools");
            const ids = [first, second].flatMap(ui => [...buttons(ui), panel(ui)].map(el => el.id));
            assert.equal(new Set(ids).size, 6);
            await first.refreshActive();
            assert.equal(first.activeTab(), "a");
            assert.equal(panel(first).textContent, "static");
            assert.throws(() => createTabbedPanel({node, tabs: []}), TypeError);
            assert.throws(() => createTabbedPanel({node, tabs: [tabs[0], tabs[0]]}), TypeError);
            assert.throws(() => createTabbedPanel({node, tabs: [{id: "a"}]}), TypeError);
        """)

    def test_keyboard_wrap_focus_and_scroll_on_narrow_strip(self):
        self.run_module(r"""
            const tabs = [tab("a"), tab("b"), tab("c")];
            const ui = createTabbedPanel({...helpers, tabs, initialTab: "c"});
            Object.assign(role(ui, "tablist"), {scrollWidth: 640, clientWidth: 320});
            await ui.select("c");
            const items = buttons(ui);
            assert.deepEqual(scrolled, [[items[2], "nearest"]]);
            assert.equal(focused, undefined);
            for (const [key, index] of [
              ["ArrowRight", 0], ["ArrowLeft", 2], ["Home", 0], ["ArrowRight", 1], ["End", 2],
            ]) {
              let prevented = false;
              const current = items.find(el => el.tabIndex === 0);
              await current.onkeydown({key, preventDefault() { prevented = true; }});
              assert.ok(prevented);
              checkSelection(ui, index);
              assert.equal(focused, items[index]);
              assert.equal(ui.activeTab(), tabs[index].id);
              assert.equal(panel(ui).textContent, tabs[index].id);
            }
            for (const event of [{key: "Tab"}, {key: "ArrowDown"}, {key: "ArrowLeft", altKey: true}]) {
              items[2].onkeydown({...event, preventDefault: assert.fail});
            }
            assert.deepEqual(changes, ["c", "a", "c", "a", "b", "c"]);
        """)

    def test_switching_back_joins_one_pending_load_and_refreshes_once(self):
        self.run_module(r"""
            const pending = deferred();
            const tabs = [tab("a", () => pending.promise), tab("b")];
            const ui = createOpsHub({...helpers, tabs});
            const first = ui.select("a");
            await ui.select("b");
            const back = ui.select("a"), refresh = ui.refreshActive();
            assert.equal(panel(ui).textContent, "Loading…");
            assert.equal(ui.activeInstance(), null);
            pending.resolve(instance("a"));
            await Promise.all([first, back, refresh]);
            assert.deepEqual(loads, ["a", "b"]);
            assert.deepEqual(refreshes, ["b", "a"]);
            assert.equal(panel(ui).textContent, "a");
            checkSelection(ui, 0);
        """)

    def test_inactive_load_completion_is_cached_and_failure_is_retryable(self):
        self.run_module(r"""
            const slow = deferred(), failed = deferred(), a = instance("a");
            let attempts = 0;
            const tabs = [tab("a", () => slow.promise),
              tab("b", () => ++attempts === 1 ? failed.promise : instance("b")), tab("c")];
            const ui = createOpsHub({...helpers, tabs});
            const first = ui.select("a"), second = ui.select("b");
            await ui.select("c");
            slow.resolve(a);
            failed.reject(Error("outdated"));
            await Promise.all([first, second]);
            assert.equal(panel(ui).textContent, "c");
            assert.deepEqual(refreshes, ["c"]);
            assert.equal(ui.activeInstance().element, panel(ui).firstChild);
            await ui.select("a");
            assert.equal(ui.activeInstance(), a);
            await ui.select("b");
            assert.equal(panel(ui).textContent, "b");
            assert.deepEqual(loads, ["a", "b", "c", "b"]);
        """)

    def test_load_error_is_plain_text_and_only_current_retry_can_act(self):
        self.run_module(r"""
            let attempts = 0;
            const tabs = [tab("a", async () => {
              if (++attempts === 1) throw Error("Unavailable <b>offline</b>");
              return instance("a");
            }), tab("b")];
            const ui = createOpsHub({...helpers, tabs});
            await ui.select("a");
            assert.equal(ui.activeInstance(), null);
            const alert = role(ui, "alert"), button = retry(ui);
            assert.equal(alert.textContent, "Unavailable <b>offline</b>");
            assert.equal(alert.children.length, 0);
            assert.equal(button.type, "button");
            await button.onclick();
            assert.equal(panel(ui).textContent, "a");
            assert.equal(retry(ui), undefined);
            assert.equal(focused, buttons(ui)[0]);
            await ui.select("b");
            await button.onclick();
            assert.equal(panel(ui).textContent, "b");
            assert.deepEqual(loads, ["a", "a", "b"]);
            assert.deepEqual(refreshes, ["a", "b"]);
            assert.deepEqual(changes, ["a", "b"]);
        """)

    def test_retry_recovers_from_invalid_result_and_keeps_instance_on_refresh_error(self):
        self.run_module(r"""
            let attempts = 0, calls = 0;
            const view = {element: node("article", "", "recovered"), refresh() {
              if (++calls === 1) throw Error("Refresh failed");
            }};
            const ui = createTabbedPanel({node, tabs: [tab("a", () => ++attempts === 1 ? {} : view)]});
            await ui.select("a");
            assert.equal(ui.activeInstance(), null);
            await retry(ui).onclick();
            assert.match(panel(ui).textContent, /Refresh failed/);
            await retry(ui).onclick();
            assert.equal(ui.activeInstance(), view);
            assert.equal(panel(ui).firstChild, view.element);
            assert.equal(calls, 2);
            assert.deepEqual(loads, ["a", "a"]);
        """)

    def test_late_refresh_failures_do_not_replace_current_content(self):
        self.run_module(r"""
            const started = deferred(), old = deferred(), next = deferred();
            const view = instance("a");
            let calls = 0;
            view.refresh = () => {
              started.resolve();
              return [old.promise, next.promise][calls++];
            };
            const ui = createTabbedPanel({node, tabs: [tab("a", () => view), tab("b")]});
            const first = ui.select("a");
            await started.promise;
            assert.equal(panel(ui).firstChild, view.element);
            await ui.select("b");
            old.reject(Error("obsolete"));
            await first;
            assert.equal(panel(ui).textContent, "b");
            const back = ui.select("a");
            const refresh = ui.refreshActive();
            assert.equal(calls, 2, "refresh calls on the same instance must not overlap");
            next.reject(Error("superseded"));
            await Promise.all([back, refresh]);
            assert.equal(calls, 3);
            assert.equal(panel(ui).firstChild, view.element);
            assert.deepEqual(loads, ["a", "b"]);
        """)


if __name__ == "__main__":
    unittest.main()
