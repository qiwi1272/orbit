"""Offline Wave 5 workspace controls, using Orbit's DOM and request interfaces."""
from pathlib import Path
import re
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "web/workspace_ops.js"
CSS = ROOT / "web/workspace_ops.css"
NODE = shutil.which("node")


class WorkspaceAssets(unittest.TestCase):
    def test_assets_and_safety(self):
        for path in (JS, CSS):
            with self.subTest(asset=path.name):
                self.assertTrue(path.is_file())
                source = path.read_text(encoding="utf-8")
                self.assertTrue(source.strip())
                self.assertNotRegex(source, r"(?i)\b(?:(?:inner|outer)HTML|insertAdjacentHTML|document\s*\.\s*write(?:ln)?)\b")
                self.assertNotRegex(source, r"(?i)\b(?:https?|wss?|ftp):|//[^\s/]|@import\b")

    @unittest.skipUnless(NODE, "Node.js is unavailable")
    def test_javascript_syntax(self):
        result = subprocess.run([NODE, "--check", "web/workspace_ops.js"], cwd=ROOT,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_exports_and_styles(self):
        js = JS.read_text(encoding="utf-8")
        css = CSS.read_text(encoding="utf-8")
        for factory in ("createHealthBar", "createBatchModal", "createDoctorModal", "createWorktreePruneBar"):
            self.assertRegex(js, rf"\bexport\s+function\s+{factory}\s*\(")
        for selector in (".health-bar", ".batch-modal", ".doctor-modal", ".prune-bar"):
            self.assertIn(selector, css)

    def test_routes_match_daemon_contract(self):
        contract = (ROOT / "docs/orbitd-contract.md").read_text(encoding="utf-8")
        allowed = set(re.findall(r"`(?:GET|POST) (/api/[^`\s?]+)`", contract))
        js = JS.read_text(encoding="utf-8")
        paths = re.findall(r"""/api/[^`'"\s]+""", js)
        self.assertEqual(len(paths), js.count("/api/"))
        normalized = {re.sub(r"\$\{[^}]+\}", "<id>", p.split("?", 1)[0]) for p in paths}
        self.assertTrue(normalized.issubset(allowed))
        self.assertEqual(normalized, {
            "/api/doctor",
            "/api/groups/<id>/batch",
            "/api/groups/<id>/health",
            "/api/projects/<id>/worktrees/prune",
        })


@unittest.skipUnless(NODE, "Node.js is unavailable")
class WorkspaceBehavior(unittest.TestCase):
    def run_module(self, script):
        helpers = """
            import assert from "node:assert/strict";
            import {createHealthBar, createBatchModal, createDoctorModal, createWorktreePruneBar}
              from "./web/workspace_ops.js";

            function node(tag, className = "", textContent = "") {
              return {
                tag, className, textContent, value: "", disabled: false, children: [], dataset: {},
                append(...items) { this.children.push(...items); },
                replaceChildren(...items) { this.children = items; this.textContent = ""; },
                setAttribute(key, value) { this[key] = value; },
                get lastElementChild() { return this.children.at(-1); }
              };
            }
            const button = (label, onclick, cls, symbol, write) =>
              Object.assign(node("button", cls, label), {onclick, type: "button", dataset: write ? {write: ""} : {}});
            const all = el => [el, ...el.children.flatMap(all)];
            const tags = (el, tag) => all(el).filter(item => item.tag === tag);
            const action = (el, label) => tags(el, "button").find(item => item.textContent === label);
            const field = (el, name) => all(el).find(item => item.name === name);
            const text = el => all(el).map(item => item.textContent).join(" ");
            const calls = [], completed = [];
            let response, controller = true;
            function request(path, data, method = data ? "POST" : "GET") {
              calls.push([method, path, data]);
              if (response instanceof Error) throw response;
              return response;
            }
            const helpers = {node, button, icon: () => node("svg"), request, writable: () => controller};
            const batch = () => createBatchModal({...helpers, group: {id: 7},
              onComplete: data => completed.push(data)}).element;
            const submit = el => el.onsubmit({preventDefault() {}});
            const prune = () => createWorktreePruneBar({...helpers, projectId: 8,
              onPruned: data => completed.push(data)});
        """
        result = subprocess.run([NODE, "--input-type=module"], cwd=ROOT, input=helpers + script,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_health_refresh_and_clear(self):
        self.run_module("""
            const {element, refresh, clear} = createHealthBar(helpers);
            const reload = action(element, "Refresh");
            const health = {counts: {running: 3, exited: 4, error: 1},
                            handoffs_since_dispatch: 5, pending_workers: [12, 17]};
            assert.equal(element.className, "health-bar");
            let finish;
            response = new Promise(resolve => finish = resolve);
            const old = refresh(1);
            assert.ok(reload.disabled);
            response = health;
            await refresh(2);
            finish({...health, pending_workers: [99]});
            await old;
            for (const part of ["3 running", "4 exited", "1 error", "5 handoffs", "2 pending", "#12", "#17"])
              assert.ok(text(element).includes(part), part);
            assert.doesNotMatch(text(element), /#99/);
            response = {...health, pending_workers: []};
            await reload.onclick();
            assert.match(text(element), /0 pending/);
            assert.deepEqual(calls, [1, 2, 2].map(id => ["GET", "/api/groups/" + id + "/health", undefined]));
            response = new Promise(resolve => finish = resolve);
            const pending = refresh(2);
            clear();
            finish(health);
            await pending;
            assert.ok(element.hidden && reload.disabled);
            assert.doesNotMatch(text(element), /running|pending/);
            response = Error("private detail");
            await refresh(3);
            assert.ok(!element.hidden && !reload.disabled);
            assert.doesNotMatch(text(element), /private detail/);
        """)

    def test_batch_row_limits_and_efforts(self):
        self.run_module("""
            const form = batch(), rows = () => tags(form, "fieldset");
            const add = action(form, "Add task"), remove = () => action(form, "Remove");
            assert.equal(form.className, "batch-modal");
            assert.equal(action(form, "Run batch").type, "submit");
            assert.ok(remove().disabled);
            remove().onclick();
            assert.equal(rows().length, 1);
            const harness = field(form, "harness"), effort = field(form, "effort");
            assert.deepEqual(harness.children.map(opt => opt.value), ["codex", "agy"]);
            assert.deepEqual(effort.children.map(opt => opt.value), ["", "medium", "high", "xhigh", "max", "ultra"]);
            effort.value = "ultra";
            harness.value = "agy";
            harness.onchange();
            assert.ok(effort.lastElementChild.disabled);
            assert.equal(effort.value, "");
            harness.value = "codex";
            harness.onchange();
            assert.ok(!effort.lastElementChild.disabled);
            for (let i = 0; i < 12; i++) add.onclick();
            assert.equal(rows().length, 12);
            assert.ok(add.disabled && !remove().disabled);
            field(rows()[11], "title").value = "last";
            for (let i = 0; i < 11; i++) remove().onclick();
            assert.equal(rows().length, 1);
            assert.equal(field(form, "title").value, "last");
            assert.ok(!add.disabled && remove().disabled);
        """)

    def test_batch_request_pending_and_results(self):
        self.run_module(r"""
            const form = batch(), add = action(form, "Add task");
            add.onclick();
            const [one, two] = tags(form, "fieldset");
            field(one, "prompt").value = "Review\nchanges";
            field(one, "title").value = "Review";
            field(one, "effort").value = "ultra";
            field(two, "harness").value = "agy";
            field(two, "prompt").value = "Run tests";
            let finish;
            response = new Promise(resolve => finish = resolve);
            const pending = submit(form);
            assert.ok(tags(form, "button").every(item => item.disabled));
            assert.equal(tags(form, "article").length, 2);
            assert.match(text(form), /Pending/);
            await submit(form);
            assert.deepEqual(calls, [["POST", "/api/groups/7/batch", {
              tasks: [
                {harness: "codex", title: "Review", prompt: "Review\nchanges", effort: "ultra"},
                {harness: "agy", title: "", prompt: "Run tests"}
              ], max_concurrency: 3, post_board: true
            }]]);
            const data = {group_id: 7, results: [
              {session_id: 42, state: "done", exit_code: 0, summary: "<b>done</b> token=[redacted]"},
              {session_id: 43, state: "error", exit_code: 1, summary: "Failed"}
            ]};
            finish(data);
            await pending;
            assert.deepEqual(completed, [data]);
            assert.ok(!add.disabled);
            const [first, second] = tags(form, "article");
            assert.match(text(first), /done.*#42.*Exit code 0/);
            assert.match(text(second), /error.*#43.*Exit code 1.*Failed/);
            assert.equal(tags(first, "pre")[0].textContent, data.results[0].summary);
            assert.equal(tags(first, "pre")[0].children.length, 0);
        """)

    def test_batch_validation_and_failed_request(self):
        self.run_module("""
            const form = batch(), limit = field(form, "max_concurrency");
            field(form, "prompt").value = "   ";
            await submit(form);
            field(form, "prompt").value = "Review";
            for (const value of ["0", "1.5", "5", "invalid"]) {
              limit.value = value;
              await submit(form);
            }
            assert.equal(calls.length, 0);
            limit.value = "4";
            field(form, "post_board").checked = false;
            field(form, "effort").value = "max";
            response = Error("private detail");
            await submit(form);
            assert.equal(calls[0][2].max_concurrency, 4);
            assert.equal(calls[0][2].post_board, false);
            assert.equal(calls[0][2].tasks[0].effort, "max");
            assert.equal(completed.length, 0);
            assert.equal(tags(form, "article").length, 0);
            assert.doesNotMatch(text(form), /private detail/);
            assert.ok(!action(form, "Run batch").disabled);
        """)

    def test_observer_cannot_submit_or_prune(self):
        self.run_module("""
            controller = false;
            const form = batch(), bar = prune();
            for (const root of [form, bar.element])
              assert.ok(tags(root, "button").every(item => item.disabled));
            action(form, "Add task").onclick();
            assert.equal(tags(form, "fieldset").length, 1);
            field(form, "prompt").value = "Review";
            await submit(form);
            await bar.preview();
            await action(bar.element, "Prune clean orphans").onclick();
            assert.deepEqual(calls, []);
            controller = true;
            const open = batch();
            action(open, "Add task").onclick();
            for (const prompt of tags(open, "textarea")) prompt.value = "Review";
            controller = false;
            action(open, "Remove").onclick();
            await submit(open);
            assert.equal(tags(open, "fieldset").length, 2);
            assert.deepEqual(calls, []);
        """)

    def test_doctor_categories_and_network_opt_in(self):
        self.run_module("""
            controller = false;
            const {element, refresh} = createDoctorModal(helpers);
            assert.equal(element.className, "doctor-modal");
            const reload = action(element, "Refresh"), network = action(element, "Check Network");
            response = {ok: false, summary: {ok: 1, warn: 1, fail: 1, total: 3}, checks: [
              {id: "db_integrity", category: "database", status: "ok", message: "Healthy", remediation: null},
              {id: "stale_sessions", category: "sessions", status: "warn", message: "Stale session"},
              {id: "db_permissions", category: "database", status: "fail", message: "Bad mode",
               remediation: "Check <path>"}
            ]};
            await refresh();
            assert.deepEqual(tags(element, "h3").map(h => h.textContent), ["database", "sessions"]);
            for (const part of ["1 ok", "1 warn", "1 fail", "Healthy", "Stale session", "Bad mode", "Check <path>"])
              assert.ok(text(element).includes(part), part);
            assert.match(text(element), /db_integrity.*db_permissions.*stale_sessions/);
            assert.doesNotMatch(text(element), /null|undefined/);
            await network.onclick();
            response = Error("private detail");
            await reload.onclick();
            assert.deepEqual(calls, ["/api/doctor", "/api/doctor?network=1", "/api/doctor"]
              .map(path => ["GET", path, undefined]));
            assert.ok(!reload.disabled && !network.disabled);
            assert.doesNotMatch(text(element), /private detail|Healthy/);
        """)

    def test_prune_preview_apply_and_repeated_clicks(self):
        self.run_module("""
            const {element, preview} = prune();
            assert.equal(element.className, "prune-bar");
            const inspect = action(element, "Preview prune"), apply = action(element, "Prune clean orphans");
            const data = {project_id: 8, dry_run: true, candidates: ["/a", "/b"],
                          removed: [], skipped_dirty: ["/busy"]};
            assert.ok(apply.disabled);
            assert.ok(!("write" in apply.dataset));
            await apply.onclick();
            response = {...data, candidates: []};
            await preview();
            assert.ok(apply.disabled);
            await apply.onclick();
            response = data;
            await inspect.onclick();
            assert.ok(!apply.disabled);
            assert.ok("write" in apply.dataset);
            assert.match(text(element), /2 candidates.*1 dirty skipped/);
            assert.ok(text(element).includes("/busy"));
            assert.deepEqual(completed, []);
            let finish;
            response = new Promise(resolve => finish = resolve);
            const pruning = apply.onclick();
            assert.ok(inspect.disabled && apply.disabled);
            await apply.onclick();
            await preview();
            const result = {...data, dry_run: false, removed: ["/a"], skipped_dirty: ["/busy", "/b"]};
            finish(result);
            await pruning;
            assert.ok(!inspect.disabled && apply.disabled);
            assert.ok(!("write" in apply.dataset));
            assert.match(text(element), /1 removed.*2 dirty skipped/);
            assert.deepEqual(completed, [result]);
            await apply.onclick();
            assert.deepEqual(calls, [true, true, false].map(dry_run =>
              ["POST", "/api/projects/8/worktrees/prune", {dry_run}]));
        """)

    def test_prune_rechecks_role_and_invalidates_stale_preview(self):
        self.run_module(r"""
            const {element, preview} = prune();
            const apply = action(element, "Prune clean orphans");
            response = {project_id: 8, dry_run: true, candidates: ["/one"], skipped_dirty: []};
            await preview();
            controller = false;
            await apply.onclick();
            assert.ok(apply.disabled);
            assert.equal(calls.length, 1);
            controller = true;
            await preview();
            response = Error("private detail");
            await preview();
            assert.ok(apply.disabled);
            await apply.onclick();
            assert.equal(calls.length, 3);
            assert.deepEqual(completed, []);
            assert.doesNotMatch(text(element), /private detail|\/one/);
        """)

    def test_prune_rejects_mismatched_responses(self):
        self.run_module("""
            const {element, preview} = prune();
            const apply = action(element, "Prune clean orphans");
            const data = {project_id: 8, dry_run: true, candidates: ["/one"], skipped_dirty: []};
            for (const unexpected of [{project_id: 9}, {dry_run: false}]) {
              response = {...data, ...unexpected};
              await preview();
              assert.ok(apply.disabled);
              await apply.onclick();
            }
            assert.deepEqual(calls.map(call => call[2]), [{dry_run: true}, {dry_run: true}]);
            assert.deepEqual(completed, []);
        """)
