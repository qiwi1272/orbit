"""Offline Wave 7 checks for portable bundles and remote profiles."""
from pathlib import Path
import re
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "web/portable_ui.js"
CSS = ROOT / "web/portable_ui.css"
NODE = shutil.which("node")


class PortableAssets(unittest.TestCase):
    def test_assets_and_safety(self):
        for path in (JS, CSS):
            with self.subTest(asset=path.name):
                self.assertTrue(path.is_file())
                source = path.read_text(encoding="utf-8")
                self.assertTrue(source.strip())
                self.assertNotRegex(source, r"(?i)\b(?:(?:inner|outer|insertAdjacent)HTML|"
                                            r"""document\s*(?:\??\.\s*|\[\s*['"])write(?:ln)?)\b""")
                self.assertNotRegex(source, r"(?i)\b(?:https?|wss?|ftp):|//[^\s/]|@import\b")

    @unittest.skipUnless(NODE, "Node.js is unavailable")
    def test_javascript_syntax(self):
        result = subprocess.run([NODE, "--check", "web/portable_ui.js"], cwd=ROOT,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_exports_and_styles(self):
        js = JS.read_text(encoding="utf-8")
        css = CSS.read_text(encoding="utf-8")
        for factory in ("createPortableModal", "createRemotesPanel"):
            self.assertRegex(js, rf"\bexport\s+function\s+{factory}\s*\(")
        for selector in (".portable-modal", ".remotes-panel", ".remap-row", ".import-preview"):
            self.assertIn(selector, css)

    def test_routes_match_daemon_contract(self):
        contract = (ROOT / "docs/orbitd-contract.md").read_text(encoding="utf-8")
        allowed = set(re.findall(r"`(?:GET|POST|DELETE) (/api/[^`\s?]+)`", contract))
        js = JS.read_text(encoding="utf-8")
        paths = re.findall(r"""/api/[^`'"\s?]+""", js)
        self.assertEqual(len(paths), js.count("/api/"))
        normalized = {re.sub(r"\$\{encodeURIComponent\([^)]+\)\}", "<name>", p) for p in paths}
        self.assertTrue(normalized.issubset(allowed))
        self.assertEqual(normalized, {
            "/api/export",
            "/api/import",
            "/api/remotes",
            "/api/remotes/<name>",
        })


@unittest.skipUnless(NODE, "Node.js is unavailable")
class PortableBehavior(unittest.TestCase):
    def run_module(self, script):
        helpers = r"""
            import assert from "node:assert/strict";
            import {createPortableModal, createRemotesPanel} from "./web/portable_ui.js";

            const calls = [], copies = [], downloads = [], imported = [];
            let response, controller = true;
            function request(path, data, method = data ? "POST" : "GET") {
              calls.push([method, path, data]);
              if (response instanceof Error) throw response;
              return response;
            }
            function node(tag, className = "", text = "") {
              return {
                tag, className, value: "", children: [], disabled: false, checked: false, dataset: {},
                append(...items) { this.children.push(...items); },
                replaceChildren(...items) { this.children = items; text = ""; },
                setAttribute(key, value) { this[key] = value; },
                get textContent() { return String(text) + this.children.map(el => el.textContent).join(""); },
                set textContent(value) { this.children = []; text = value; },
                focus() {}, select() {}, reset() {},
                click() { assert.equal(tag, "a"); downloads.push([this.href, this.download]); }
              };
            }
            const button = (label, onclick, cls, symbol, write) =>
              Object.assign(node("button", cls, label), {onclick, type: "button",
                disabled: !!write && !controller, dataset: write ? {write: ""} : {}});
            const helpers = {node, button, icon: () => node("svg"), request, writable: () => controller,
              onImported: data => imported.push(data), copyText: text => copies.push(text)};
            const all = el => [el, ...el.children.flatMap(all)];
            const tags = (el, tag) => all(el).filter(item => item.tag === tag);
            const byClass = (el, cls) => all(el).filter(item => item.className.split(/\s+/).includes(cls));
            const field = (el, name) => all(el).find(item => item.name === name);
            const action = (el, label) => tags(el, "button").find(item => item.textContent === label);
            const submit = form => form.onsubmit({preventDefault() {}});
            const bundle = {schema: 1, accounts: [], projects: [], preferences: {}, groups: [],
              sessions: [], events: [], conversations: []};
            const preview = {ok: true, mode: "merge", dry_run: true,
              counts: {projects: {added: 3, matched: 2}, preferences: {set: 7}}, warnings: ["<missing path>"]};
            function modal() {
              const {element} = createPortableModal(helpers);
              return {element, input: field(element, "bundle"), mode: field(element, "mode"),
                file: tags(element, "input").find(item => item.type === "file"),
                inspect: action(element, "Preview import"), apply: action(element, "Apply import"),
                add: action(element, "Add remap"), rows: () => byClass(element, "remap-row")};
            }
            const profile = {name: "dev-1", url: "127.0.0.1:4781", ssh_host: "user@dev",
              remote_port: 4780, local_port: 4781, use_mullvad_exclude: true, notes: "<lab>"};
            const tunnel = "ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:4781:127.0.0.1:4780 -- user@dev";
        """
        result = subprocess.run([NODE, "--input-type=module"], input=helpers + script, cwd=ROOT,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_observer_guards_and_role_change(self):
        self.run_module("""
            controller = false;
            const {element, input, inspect, apply} = modal();
            assert.equal(element.className, "portable-modal");
            input.value = JSON.stringify(bundle);
            for (const control of [action(element, "Export JSON"), inspect, apply]) {
              assert.ok(control.disabled);
              await control.onclick();
            }
            assert.deepEqual(calls, []);
            controller = true;
            const active = modal();
            active.input.value = input.value;
            response = preview;
            await active.inspect.onclick();
            assert.ok(!active.apply.disabled);
            controller = false;
            await active.apply.onclick();
            await active.inspect.onclick();
            await action(active.element, "Export JSON").onclick();
            assert.equal(calls.length, 1);
            assert.deepEqual(imported, []);
        """)

    def test_export_flags_download_and_fallback(self):
        self.run_module("""
            const {element} = modal();
            const download = action(element, "Export JSON"), revoked = [];
            let blob;
            URL.createObjectURL = value => { blob = value; return "blob:local"; };
            URL.revokeObjectURL = url => revoked.push(url);
            response = bundle;
            const names = ["include_events", "include_sessions", "include_conversations"];
            const flags = names.map(name => field(element, name));
            assert.deepEqual(flags.map(f => f.checked), [true, true, false]);
            await download.onclick();
            assert.deepEqual(JSON.parse(await blob.text()), bundle);
            assert.match(blob.type, /^application\\/json/);
            assert.equal(downloads[0][0], "blob:local");
            assert.ok(downloads[0][1].endsWith(".json"));
            assert.deepEqual(revoked, ["blob:local"]);
            flags.forEach(f => f.checked = !f.checked);
            URL.createObjectURL = undefined;
            await download.onclick();
            assert.equal(downloads.length, 1);
            const fallback = tags(element, "textarea").find(item => item.readOnly && !item.hidden);
            assert.deepEqual(JSON.parse(fallback.value), bundle);
            for (const [index, [method, path, data]] of calls.entries()) {
              const [base, query] = path.split("?");
              assert.deepEqual([method, base, data], ["GET", "/api/export", undefined]);
              const params = new URLSearchParams(query);
              assert.deepEqual(names.map(name => params.get(name)), index ? ["0","0","1"] : ["1","1","0"]);
            }
            assert.equal(calls.length, 2);
        """)

    def test_invalid_json_failed_preview_and_apply(self):
        self.run_module("""
            const {element, input, inspect, apply} = modal();
            assert.ok(apply.disabled);
            input.value = "{";
            await inspect.onclick();
            assert.match(element.textContent, /valid JSON object/i);
            assert.equal(calls.length, 0);
            input.value = JSON.stringify(bundle);
            const failures = [Error("private detail"), {...preview, ok: false},
              {...preview, dry_run: false}, {...preview, mode: "replace"},
              {...preview, counts: {projects: {added: "invalid"}}}, {...preview, warnings: null}];
            for (response of failures) {
              await inspect.onclick();
              assert.ok(apply.disabled);
              await apply.onclick();
            }
            assert.equal(calls.length, failures.length);
            response = preview;
            await inspect.onclick();
            response = Error("private detail");
            await apply.onclick();
            assert.ok(apply.disabled);
            assert.deepEqual(imported, []);
            assert.doesNotMatch(element.textContent, /private detail/);
        """)

    def test_remaps_preview_apply_and_no_replay(self):
        self.run_module("""
            const {element, input, mode, add, rows, inspect, apply} = modal();
            assert.equal(mode.value, "merge");
            assert.deepEqual(mode.children.map(opt => opt.value), ["merge", "replace"]);
            mode.value = "replace";
            mode.onchange();
            input.value = JSON.stringify(bundle);
            add.onclick();
            add.onclick();
            assert.equal(rows().length, 2);
            const [old, next] = tags(rows()[1], "input");
            old.value = "/old";
            next.value = "/new";
            action(rows()[0], "Remove").onclick();
            assert.equal(rows().length, 1);
            response = {...preview, mode: "replace"};
            await inspect.onclick();
            const body = {bundle, mode: "replace", remaps: [["/old", "/new"]]};
            assert.deepEqual(calls, [["POST", "/api/import", {...body, dry_run: true}]]);
            const output = byClass(element, "import-preview")[0].textContent.toLowerCase();
            for (const part of ["projects", "added", "3", "matched", "2", "preferences", "7", "<missing path>"])
              assert.ok(output.includes(part), part);
            assert.ok(!apply.disabled);
            let finish;
            response = new Promise(resolve => finish = resolve);
            const pending = apply.onclick();
            assert.ok(apply.disabled);
            await apply.onclick();
            const result = {...preview, mode: "replace", dry_run: false};
            finish(result);
            await pending;
            await apply.onclick();
            assert.ok(apply.disabled);
            assert.deepEqual(calls.slice(1), [["POST", "/api/import", {...body, dry_run: false}]]);
            assert.deepEqual(imported, [result]);
        """)

    def test_edit_and_late_preview_invalidation(self):
        self.run_module("""
            const {input, mode, add, rows, inspect, apply} = modal();
            input.value = JSON.stringify(bundle);
            let finish;
            response = new Promise(resolve => finish = resolve);
            const pending = inspect.onclick();
            input.value += " ";
            input.oninput();
            finish(preview);
            await pending;
            assert.ok(apply.disabled);
            async function check(edit) {
              response = {...preview, mode: mode.value};
              await inspect.onclick();
              assert.ok(!apply.disabled);
              edit();
              assert.ok(apply.disabled);
              await apply.onclick();
            }
            await check(() => { input.value += " "; input.oninput(); });
            await check(() => { mode.value = "replace"; mode.onchange(); });
            await check(() => add.onclick());
            const before = calls.length;
            await inspect.onclick();
            assert.equal(calls.length, before);
            const [old, next] = tags(rows()[0], "input");
            old.value = "/a";
            next.value = "/b";
            for (const prefix of [old, next]) await check(() => { prefix.value += "x"; prefix.oninput(); });
            await check(() => action(rows()[0], "Remove").onclick());
            assert.ok(calls.every(([, , body]) => body.dry_run === true));
        """)

    def test_unannounced_change_and_old_preview_during_apply(self):
        self.run_module("""
            const {input, mode, add, inspect, apply} = modal();
            input.value = JSON.stringify(bundle);
            response = preview;
            await inspect.onclick();
            mode.value = "replace";
            await apply.onclick();
            assert.ok(apply.disabled);
            assert.equal(calls.length, 1);

            mode.value = "merge";
            let finishPreview, finishApply;
            response = new Promise(resolve => finishPreview = resolve);
            const stale = inspect.onclick();
            input.value += " ";
            input.oninput();
            response = preview;
            await inspect.onclick();
            response = new Promise(resolve => finishApply = resolve);
            const pending = apply.onclick();
            finishPreview(preview);
            await stale;
            add.onclick();
            assert.ok(inspect.disabled && apply.disabled && input.disabled);
            const result = {...preview, dry_run: false};
            finishApply(result);
            await pending;
            assert.deepEqual(imported, [result]);
            assert.ok(!inspect.disabled && !input.disabled && apply.disabled);
        """)

    def test_file_load_invalidates_preview_and_preserves_newer_edits(self):
        self.run_module("""
            const {file, input, inspect, apply} = modal();
            assert.equal(file.accept, ".json,application/json");
            file.files = [{text: async () => JSON.stringify(bundle)}];
            await file.onchange();
            assert.deepEqual(JSON.parse(input.value), bundle);
            response = preview;
            await inspect.onclick();
            assert.ok(!apply.disabled);
            let finish;
            file.files = [{text: () => new Promise(resolve => finish = resolve)}];
            const pending = file.onchange();
            assert.ok(apply.disabled);
            input.value = "newer edit";
            input.oninput();
            finish("older file");
            await pending;
            assert.equal(input.value, "newer edit");
            assert.ok(apply.disabled);
            let reads = 0;
            file.files = [{size: 8 * 1024 * 1024 + 1, text: () => reads++}];
            await file.onchange();
            assert.equal(reads, 0);
            assert.ok(!inspect.disabled && apply.disabled);
        """)

    def test_observer_lists_and_copies_valid_tunnels_only(self):
        self.run_module("""
            controller = false;
            const {element, refresh} = createRemotesPanel(helpers);
            assert.equal(element.className, "remotes-panel");
            response = {current_host: "desk", profiles: [profile,
              {...profile, name: "direct", local_port: null}, {...profile, name: "bad", ssh_host: "-bad"}]};
            await refresh();
            assert.deepEqual(calls, [["GET", "/api/remotes", undefined]]);
            for (const part of ["desk", profile.name, profile.url, profile.notes, "mullvad-exclude " + tunnel])
              assert.ok(element.textContent.includes(part), part);
            assert.equal(tags(element, "form").length, 0);
            assert.ok(!action(element, "Delete"));
            const copy = tags(element, "button").filter(item => item.textContent === "Copy");
            assert.equal(copy.length, 1);
            await copy[0].onclick();
            assert.deepEqual(copies, ["mullvad-exclude " + tunnel]);
        """)

    def test_remote_add_copy_delete_and_role_change(self):
        self.run_module("""
            const {element, refresh} = createRemotesPanel(helpers);
            response = {current_host: "desk", profiles: []};
            await refresh();
            const [form] = tags(element, "form");
            assert.equal(action(form, "Add Profile").type, "submit");
            const added = {...profile, use_mullvad_exclude: false};
            for (const [key, value] of Object.entries(added)) {
              const input = field(form, key);
              if (typeof value === "boolean") input.checked = value;
              else input.value = String(value);
            }
            response = {profile: added, profiles: [added]};
            await submit(form);
            assert.deepEqual(calls[1], ["POST", "/api/remotes", added]);
            assert.ok(element.textContent.includes(added.name));
            await action(element, "Copy").onclick();
            assert.deepEqual(copies, [tunnel]);
            const remove = action(element, "Delete");
            controller = false;
            await submit(form);
            await remove.onclick();
            assert.equal(calls.length, 2);
            controller = true;
            response = null;
            await remove.onclick();
            assert.deepEqual(calls.slice(2), [["DELETE", "/api/remotes/dev-1", null]]);
            assert.ok(!element.textContent.includes(added.name));
            assert.ok(!action(element, "Delete"));
        """)

    def test_remote_defaults_errors_and_pending_mutations(self):
        self.run_module("""
            const {element, refresh} = createRemotesPanel({...helpers, copyText: () => false});
            const [form] = tags(element, "form");
            response = {current_host: "desk", profiles: [profile]};
            await refresh();
            await action(element, "Copy").onclick();
            assert.match(element.textContent, /copy failed/i);
            field(form, "name").value = "desk";
            field(form, "url").value = profile.url;
            field(form, "local_port").value = "65536";
            await submit(form);
            assert.equal(calls.length, 1);
            field(form, "local_port").value = "";
            let fail;
            response = new Promise((resolve, reject) => fail = reject);
            const pending = submit(form);
            await submit(form);
            await action(element, "Delete").onclick();
            assert.deepEqual(calls.slice(1), [["POST", "/api/remotes", {
              name: "desk", url: profile.url, ssh_host: null, remote_port: 4780,
              local_port: null, use_mullvad_exclude: false, notes: ""
            }]]);
            fail(Error("private detail"));
            await pending;
            assert.match(element.textContent, /could not save/i);
            response = Error("private detail");
            await action(element, "Delete").onclick();
            assert.ok(element.textContent.includes(profile.name));
            assert.match(element.textContent, /could not delete/i);
            assert.doesNotMatch(element.textContent, /private detail/);
            assert.ok(!action(element, "Refresh").disabled);
        """)
