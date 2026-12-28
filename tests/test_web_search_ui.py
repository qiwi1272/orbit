"""Offline Wave 6 checks for workspace search, session logs, and group timelines."""
from pathlib import Path
import re
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "web/search_ui.js"
CSS = ROOT / "web/search_ui.css"
NODE = shutil.which("node")


class SearchAssets(unittest.TestCase):
    def test_assets_and_safety(self):
        for path in (JS, CSS):
            with self.subTest(asset=path.name):
                self.assertTrue(path.is_file())
                source = path.read_text(encoding="utf-8")
                self.assertTrue(source.strip())
                self.assertNotRegex(source, r"(?i)\b(?:(?:inner|outer)HTML|insertAdjacentHTML|"
                                            r"""document\s*(?:\??\.\s*|\[\s*['"])write(?:ln)?)\b""")
                self.assertNotRegex(source, r"(?i)\b(?:https?|wss?|ftp):|//[^\s/]|@import\b")

    @unittest.skipUnless(NODE, "Node.js is unavailable")
    def test_javascript_syntax(self):
        result = subprocess.run([NODE, "--check", "web/search_ui.js"], cwd=ROOT,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_exports_and_styles(self):
        js = JS.read_text(encoding="utf-8")
        css = CSS.read_text(encoding="utf-8")
        for factory in ("createSearchModal", "createLogExportDialog", "createTimelineView"):
            self.assertRegex(js, rf"\bexport\s+function\s+{factory}\s*\(")
        for selector in (".search-modal", ".log-export-panel", ".log-export-pre",
                         ".timeline-panel", ".timeline-entries"):
            self.assertIn(selector, css)

    def test_routes_match_daemon_contract(self):
        contract = (ROOT / "docs/orbitd-contract.md").read_text(encoding="utf-8")
        allowed = set(re.findall(r"`GET (/api/[^`\s?]+)`", contract))
        js = JS.read_text(encoding="utf-8")
        paths = re.findall(r"""/api/[^`'"\s?]+""", js)
        self.assertEqual(len(paths), js.count("/api/"))
        normalized = {re.sub(r"\$\{(?:session|group)Id\}", "<id>", path) for path in paths}
        self.assertTrue(normalized.issubset(allowed))
        self.assertEqual(normalized, {
            "/api/search",
            "/api/sessions/<id>/log",
            "/api/groups/<id>/timeline",
        })


@unittest.skipUnless(NODE, "Node.js is unavailable")
class SearchBehavior(unittest.TestCase):
    def run_module(self, script):
        helpers = r"""
            import assert from "node:assert/strict";
            import {createSearchModal, createLogExportDialog, createTimelineView} from "./web/search_ui.js";

            const calls = [], copies = [], downloads = [];
            let response;
            function request(path, data, method = data ? "POST" : "GET") {
              assert.equal(method, "GET");
              assert.equal(data, undefined);
              calls.push(path);
              if (response instanceof Error) throw response;
              return response;
            }
            function defer() {
              let resolve, reject;
              response = new Promise((ok, fail) => { resolve = ok; reject = fail; });
              return {resolve, reject};
            }
            function node(tag, className = "", text = "") {
              return {
                tag, className, value: "", children: [], disabled: false,
                append(...items) { this.children.push(...items); },
                replaceChildren(...items) { this.children = items; text = ""; },
                setAttribute(key, value) { this[key] = value; },
                get textContent() { return String(text) + this.children.map(el => el.textContent).join(""); },
                set textContent(value) { this.children = []; text = value; },
                focus() { this.focused = true; },
                click() { assert.equal(tag, "a"); downloads.push([this.href, this.download]); }
              };
            }
            const button = (label, onclick, cls, symbol, write) => {
              assert.ok(!write);
              return Object.assign(node("button", cls, label), {onclick, type: "button"});
            };
            const helpers = {node, button, icon: () => node("svg"), request};
            const all = el => [el, ...el.children.flatMap(all)];
            const tags = (el, tag) => all(el).filter(item => item.tag === tag);
            const action = (el, label) => tags(el, "button").find(item => item.textContent === label);
            const status = el => all(el).find(item => item.role === "status").textContent;
            const submit = el => el.onsubmit({preventDefault() {}});
            const empty = {total: 0, projects: [], groups: [], sessions: [], events: []};
            const log = {session_id: 7, lines: 3, truncated: true, text: "AB <b>\nother\nab + π\n"};
            const timeline = {
              group: {id: 4, name: "<team>"}, active_count: 2,
              event_counts_by_kind: {handoff: 3, board: 1}, handoffs_by_session: {"7": 1, "8": 2},
              entries: [
                {type: "session_started", session_id: 7, title: "Check", role: "worker",
                 harness: "codex", created_at: 100},
                {type: "event", kind: "handoff", session_id: 7, summary: "<b>ready</b>", created_at: 110},
                {type: "event", kind: "board", session_id: null, summary: "Done", created_at: 115}
              ]
            };
        """
        result = subprocess.run([NODE, "--input-type=module"], input=helpers + script, cwd=ROOT,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_search_query_categories_and_navigation(self):
        self.run_module("""
            const selected = [];
            const {element, focus} = createSearchModal({...helpers,
              onSelectProject: item => selected.push(["project", item]),
              onSelectGroup: item => selected.push(["group", item]),
              onSelectSession: item => selected.push(["session", item])
            });
            const [input] = tags(element, "input"), [kind] = tags(element, "select");
            assert.equal(element.className, "search-modal");
            assert.equal(action(element, "Search").type, "submit");
            assert.deepEqual(kind.children.map(o => o.value), ["all", "events", "sessions", "groups", "projects"]);
            focus();
            assert.ok(input.focused);
            const project = {id: 1, name: "<project>", root_path: "/code"};
            const group = {id: 4, name: "Team", status: "active"};
            const session = {id: 7, title: "Check", harness: "codex", state: "running"};
            const events = [
              {id: 90, kind: "handoff", session_id: 7, group_id: 4, summary: "<ready>"},
              {id: 91, kind: "board", session_id: null, group_id: 4, summary: "Done"}
            ];
            response = {total: 5, projects: [project], groups: [group], sessions: [session], events};
            input.value = "  α + #17&?  ";
            await submit(element);
            assert.deepEqual(calls, ["/api/search?q=%CE%B1%20%2B%20%2317%26%3F&limit=40"]);
            assert.match(status(element), /5 results/);
            assert.equal(tags(element, "section").length, 4);
            for (const label of ["<project>", "Team", "Check", "<ready>", "Done"]) {
              tags(element, "button").find(b => b.textContent.includes(label)).onclick();
            }
            assert.deepEqual(selected, [["project", project], ["group", group], ["session", session],
              ["session", {id: 7}], ["group", {id: 4}]]);
            input.value = "ready";
            kind.value = "events";
            kind.onchange();
            response = {...empty, total: 1, events: [events[0]]};
            await submit(element);
            assert.equal(calls[1], "/api/search?q=ready&limit=40&kinds=events");
            assert.equal(tags(element, "section").length, 1);
            assert.match(element.textContent, /<ready>/);
            assert.doesNotMatch(element.textContent, /<project>/);
        """)

    def test_search_blank_empty_error_and_stale_responses(self):
        self.run_module("""
            const {element} = createSearchModal(helpers);
            const [query] = tags(element, "input");
            const search = value => { query.value = value; return submit(element); };
            await search("   ");
            assert.equal(calls.length, 0);
            assert.match(status(element), /enter/i);
            const first = defer(), old = search("first");
            response = empty;
            await search("second");
            first.resolve({...empty, total: 1, groups: [{id: 5, name: "stale"}]});
            await old;
            assert.match(status(element), /no matches/i);
            assert.doesNotMatch(element.textContent, /stale/);
            const next = defer(), pending = search("test");
            query.value = "";
            query.oninput();
            next.reject(Error("private detail"));
            await pending;
            assert.equal(status(element), "");
            response = Error("private detail");
            await search("retry");
            assert.match(status(element), /failed/i);
            assert.doesNotMatch(element.textContent, /private detail/);
            assert.ok(!action(element, "Search").disabled);
        """)

    def test_log_filter_copy_download_and_refresh(self):
        self.run_module(r"""
            const {element, load} = createLogExportDialog({...helpers, copyText: text => copies.push(text)});
            const [filter] = tags(element, "input"), [pre] = tags(element, "pre");
            const copy = action(element, "Copy Log"), download = action(element, "Download .txt");
            assert.ok(copy.disabled && download.disabled);
            response = log;
            await load(7, "<session>");
            assert.equal(element.className, "log-export-panel");
            assert.match(element.textContent, /<session>.*3 lines.*Truncated/);
            assert.equal(pre.className, "log-export-pre");
            assert.equal(pre.textContent, log.text);
            assert.equal(pre.children.length, 0);
            await copy.onclick();
            filter.value = "Ab";
            filter.oninput();
            const visible = "AB <b>\nab + π";
            assert.equal(pre.textContent, visible);
            await copy.onclick();
            assert.deepEqual(copies, [log.text, visible]);
            assert.match(status(element), /copied/i);
            const revoked = [];
            let blob;
            URL.createObjectURL = value => { blob = value; return "blob:local"; };
            URL.revokeObjectURL = url => revoked.push(url);
            download.onclick();
            assert.equal(await blob.text(), visible);
            assert.match(blob.type, /^text\/plain/);
            assert.deepEqual(downloads, [["blob:local", "orbit-session-7.txt"]]);
            assert.deepEqual(revoked, ["blob:local"]);
            URL.createObjectURL = undefined;
            download.onclick();
            assert.equal(downloads.length, 1);
            filter.value = "missing";
            filter.oninput();
            assert.equal(pre.textContent, "");
            assert.ok(copy.disabled && download.disabled);
            filter.value = "";
            filter.oninput();
            assert.equal(pre.textContent, log.text);
            response = {...log, lines: 1, truncated: false, text: "next"};
            await action(element, "Refresh").onclick();
            assert.match(element.textContent, /<session>.*1 line/);
            assert.doesNotMatch(element.textContent, /Truncated/);
            assert.equal(pre.textContent, "next");
            assert.deepEqual(calls, Array(2).fill("/api/sessions/7/log?lines=300"));
        """)

    def test_log_clipboard_stale_load_and_copy(self):
        self.run_module("""
            const clipboard = {writeText: text => copies.push(text)};
            Object.defineProperty(globalThis, "navigator", {value: {clipboard}});
            const {element, load} = createLogExportDialog(helpers);
            const copy = action(element, "Copy Log"), refresh = action(element, "Refresh");
            const first = defer(), old = load(6, "Old");
            assert.ok(refresh.disabled && copy.disabled);
            response = log;
            await load(7);
            first.resolve({...log, session_id: 6, text: "stale"});
            await old;
            assert.match(element.textContent, /Session #7/);
            assert.doesNotMatch(element.textContent, /Old|stale/);
            await copy.onclick();
            assert.deepEqual(copies, [log.text]);
            clipboard.writeText = () => { throw Error("private detail"); };
            await copy.onclick();
            assert.match(status(element), /failed/i);
            assert.doesNotMatch(status(element), /private detail/);
            const pending = defer();
            clipboard.writeText = () => response;
            const copying = copy.onclick();
            response = Error("private detail");
            await load(8);
            pending.resolve();
            await copying;
            assert.ok(copy.disabled && action(element, "Download .txt").disabled && !refresh.disabled);
            assert.equal(tags(element, "pre")[0].textContent, "");
            assert.match(status(element), /retry/i);
            assert.doesNotMatch(element.textContent, /private detail|Truncated|copied/);
        """)

    def test_log_filter_changes_during_copy_and_refresh(self):
        self.run_module("""
            const {element, load} = createLogExportDialog({...helpers, copyText: () => response});
            const copy = action(element, "Copy Log"), refresh = action(element, "Refresh");
            const [filter] = tags(element, "input"), [pre] = tags(element, "pre");
            response = log;
            await load(7);
            const first = defer(), oldCopy = copy.onclick();
            filter.value = "other";
            filter.oninput();
            assert.equal(pre.textContent, "other");
            filter.value = "";
            filter.oninput();
            response = false;
            await copy.onclick();
            first.resolve();
            await oldCopy;
            assert.match(status(element), /failed/i);
            filter.value = "other";
            filter.oninput();
            response = {...log, text: "next\\nother update"};
            await refresh.onclick();
            assert.equal(pre.textContent, "other update");
            response = {...log, session_id: 8, lines: 0, text: "", truncated: false};
            await load(8);
            assert.equal(filter.value, "");
            assert.equal(pre.textContent, "");
            assert.ok(copy.disabled && action(element, "Download .txt").disabled);
            assert.match(status(element), /no log lines/i);
        """)

    def test_timeline_badges_entries_and_refresh(self):
        self.run_module("""
            const {element, load} = createTimelineView(helpers);
            response = timeline;
            await load(4);
            assert.equal(element.className, "timeline-panel");
            assert.match(element.textContent, /<team>/);
            const badges = tags(element, "span").map(el => el.textContent);
            for (const label of ["2 active sessions", "handoff · 3", "board · 1", "#7 · 1 handoff", "#8 · 2 handoffs"])
              assert.ok(badges.includes(label), label);
            const [list] = tags(element, "ol");
            assert.equal(list.className, "timeline-entries");
            assert.equal(list.children.length, 3);
            assert.equal(tags(list, "time").length, 3);
            assert.match(list.children[0].textContent, /Session started.*#7.*Check.*worker.*codex/);
            assert.match(list.children[1].textContent, /handoff.*#7.*<b>ready<\\/b>/);
            assert.match(list.children[2].textContent, /board.*Done/);
            assert.doesNotMatch(list.textContent, /null|undefined/);
            response = {...timeline, active_count: 0, entries: [], event_counts_by_kind: {}, handoffs_by_session: {}};
            await action(element, "Refresh").onclick();
            assert.equal(list.children.length, 0);
            assert.match(status(element), /no timeline entries/i);
            assert.match(element.textContent, /0 active sessions/);
            assert.doesNotMatch(element.textContent, /handoff/);
            assert.deepEqual(calls, Array(2).fill("/api/groups/4/timeline"));
        """)

    def test_timeline_stale_response_and_failure(self):
        self.run_module("""
            const {element, load} = createTimelineView(helpers);
            const refresh = action(element, "Refresh");
            const first = defer(), old = load(2);
            const second = defer(), current = load(4);
            first.reject(Error("private detail"));
            await old;
            assert.ok(refresh.disabled);
            assert.match(status(element), /loading/i);
            second.resolve(timeline);
            await current;
            assert.ok(!refresh.disabled);
            assert.match(element.textContent, /<team>/);
            response = Error("private detail");
            await refresh.onclick();
            assert.match(status(element), /retry/i);
            assert.doesNotMatch(element.textContent, /private detail|<team>|ready|handoff/);
            assert.ok(!refresh.disabled);
            assert.deepEqual(calls, [2, 4, 4].map(id => "/api/groups/" + id + "/timeline"));
        """)
