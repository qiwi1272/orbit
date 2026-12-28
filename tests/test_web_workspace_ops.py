"""Offline workspace controls, using Orbit's DOM and request interfaces."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "web/workspace_ops.js"
CSS = ROOT / "web/workspace_ops.css"
NODE = shutil.which("node")
NODE_ENV = os.environ.copy()
if not NODE:
    codium = Path(shutil.which("codium") or "/usr/share/codium/bin/codium").resolve()
    binary = codium.parent.parent / "codium"
    if binary.is_file() and os.access(binary, os.X_OK):
        NODE = str(binary)
        NODE_ENV["ELECTRON_RUN_AS_NODE"] = "1"


class WorkspaceAssets(unittest.TestCase):
    def test_assets_and_safety(self):
        for path in (JS, CSS):
            with self.subTest(asset=path.name):
                self.assertTrue(path.is_file())
                source = path.read_text(encoding="utf-8")
                self.assertTrue(source.strip())
                self.assertNotRegex(source, r"(?i)\b(?:(?:inner|outer)HTML|insertAdjacentHTML|"
                                            r"""document\s*(?:\??\.\s*|\[\s*['"])write(?:ln)?|srcdoc)\b""")
                self.assertNotRegex(source, r"(?i)\b(?:https?|wss?|ftp):|//[^\s/]|@import\b")

    @unittest.skipUnless(NODE, "Node.js is unavailable")
    def test_javascript_syntax(self):
        result = subprocess.run([NODE, "--check", "web/workspace_ops.js"], cwd=ROOT, env=NODE_ENV,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_exports_and_styles(self):
        js = JS.read_text(encoding="utf-8")
        css = CSS.read_text(encoding="utf-8")
        for factory in ("createHealthBar", "createBatchModal", "createDoctorModal", "createWorktreePruneBar"):
            self.assertRegex(js, rf"\bexport\s+function\s+{factory}\s*\(")
        for selector in (".health-bar", ".batch-modal", ".batch-capacity.ops-warn", ".batch-cloud",
                         ".batch-cloud-summary", ".doctor-modal", ".prune-bar"):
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
            "/api/cloud-batch/status",
            "/api/doctor",
            "/api/groups/<id>/batch",
            "/api/groups/<id>/health",
            "/api/projects/<id>/worktrees/prune",
            "/api/shared-servers",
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
                tag, className, textContent, value: "", disabled: false, children: [], dataset: {}, style: {},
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
            const sharedCall = ["GET", "/api/shared-servers", undefined];
            let response, sharedResponse, controller = true;
            function request(path, data, method = data ? "POST" : "GET") {
              calls.push([method, path, data]);
              const result = path === "/api/shared-servers" ? sharedResponse : response;
              if (result instanceof Error) throw result;
              return result;
            }
            const helpers = {node, button, icon: () => node("svg"), request, writable: () => controller};
            const batch = () => createBatchModal({...helpers, group: {id: 7},
              onComplete: data => completed.push(data)}).element;
            const cloudCall = ["GET", "/api/cloud-batch/status", undefined];
            const switchProvider = (form, value) => {
              const provider = field(form, "provider");
              provider.value = value;
              return provider.onchange();
            };
            const ready = {enabled: true, runner_configured: true, snapshot_dir_configured: true};
            const cloudResult = {
              provider: "cloud", state: "dry_run", dry_run: true, bucket: "free",
              usage: {spent_usd: 0, scanned_gb: 0, estimated_usd: 0.003},
              caps: {total_budget_usd: 0.05, max_gb: 25},
              board_summary: "<b>Board summary</b>",
              results: [{id: "<i>one</i>", state: "dry_run", summary: "<strong>Planned</strong>"}]
            };
            const submit = el => el.onsubmit({preventDefault() {}});
            const prune = () => createWorktreePruneBar({...helpers, projectId: 8,
              onPruned: data => completed.push(data)});
        """
        result = subprocess.run([NODE, "--input-type=module"], cwd=ROOT, env=NODE_ENV, input=helpers + script,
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
            for (let i = 0; i < 64; i++) add.onclick();
            assert.equal(rows().length, 64);
            assert.equal(tags(form, "small")[0].textContent, "64 / 64");
            assert.ok(add.disabled && !remove().disabled);
            field(rows()[63], "title").value = "last";
            for (let i = 0; i < 63; i++) remove().onclick();
            assert.equal(rows().length, 1);
            assert.equal(tags(form, "small")[0].textContent, "1 / 64");
            assert.equal(field(form, "title").value, "last");
            assert.ok(!add.disabled && remove().disabled);
        """)

    def test_batch_capacity_and_full_size_requests(self):
        self.run_module("""
            sharedResponse = {capacity: {headroom_workers: 21, mode: "shared", mem_available_mb: 6656}};
            const form = batch(), limit = field(form, "max_concurrency");
            assert.deepEqual([limit.type, limit.min, limit.max, limit.required], ["number", 1, 32, false]);
            assert.deepEqual([limit.value, limit.placeholder], ["", "Auto"]);
            await Promise.resolve();
            const hint = all(form).find(el => el.className === "batch-capacity");
            assert.equal(hint.textContent, "Host headroom: 21 workers (shared · 6.5 GiB avail)");
            assert.deepEqual([limit.value, limit.placeholder], ["", "Auto (16)"]);
            assert.deepEqual(calls, [sharedCall]);

            const add = action(form, "Add task");
            for (let i = 1; i < 64; i++) add.onclick();
            for (const prompt of tags(form, "textarea")) prompt.value = "Review";
            response = {results: Array(64).fill({state: "done"})};
            await submit(form);
            assert.ok(!("max_concurrency" in calls[1][2]));
            limit.value = "32";
            limit.oninput();
            assert.match(hint.className, /ops-warn/);
            assert.match(hint.textContent, /exceeds headroom/);
            assert.ok(!action(form, "Run batch").disabled);
            await submit(form);
            assert.deepEqual(calls.slice(1).map(([method, path, body]) =>
              [method, path, body.tasks.length, body.max_concurrency]), [
                ["POST", "/api/groups/7/batch", 64, undefined],
                ["POST", "/api/groups/7/batch", 64, 32]
              ]);
            assert.equal(completed.length, 2);
            limit.value = "21";
            limit.oninput();
            assert.doesNotMatch(hint.className, /ops-warn/);
            assert.doesNotMatch(hint.textContent, /exceeds headroom/);
        """)

    def test_batch_capacity_arrives_during_submit(self):
        self.run_module("""
            for (const value of ["", "7"]) {
              let capacityReady, batchDone;
              sharedResponse = new Promise(resolve => capacityReady = resolve);
              response = new Promise(resolve => batchDone = resolve);
              const form = batch(), limit = field(form, "max_concurrency");
              field(form, "prompt").value = "Review";
              if (value) {
                limit.value = value;
                limit.oninput();
              }
              const pending = submit(form);
              const payload = {tasks: [{harness: "codex", title: "", prompt: "Review"}], post_board: true};
              if (value) payload.max_concurrency = 7;
              assert.deepEqual(calls.at(-1), ["POST", "/api/groups/7/batch", payload]);
              capacityReady({capacity: {headroom_workers: 2}});
              await sharedResponse;
              assert.ok(limit.disabled);
              assert.deepEqual([limit.value, limit.placeholder], [value, "Auto (2)"]);
              const hint = all(form).find(el => el.className.includes("batch-capacity"));
              assert.equal(hint.className, value ? "batch-capacity ops-warn" : "batch-capacity");
              assert.equal(hint.textContent, "Host headroom: 2 workers" + (value ? " · Limit exceeds headroom" : ""));
              batchDone({results: [{state: "done"}]});
              await pending;
              assert.ok(!limit.disabled);
              assert.equal(limit.value, value);
            }
        """)

    def test_batch_auto_omits_large_suggestion_for_legacy_daemon(self):
        self.run_module("""
            // Version 0.15.0 defaults to 3 and rejects explicit limits above 4.
            sharedResponse = {capacity: {headroom_workers: 12}};
            const form = batch(), limit = field(form, "max_concurrency");
            await Promise.resolve();
            assert.equal(limit.placeholder, "Auto (12)");
            field(form, "prompt").value = "Review";
            response = {results: [{state: "done"}]};
            await submit(form);
            assert.ok(!("max_concurrency" in calls.at(-1)[2]));
        """)

    def test_batch_capacity_preserves_edits_and_renders_plain_text(self):
        self.run_module("""
            let finish;
            sharedResponse = new Promise(resolve => finish = resolve);
            const form = batch(), limit = field(form, "max_concurrency");
            for (const value of ["10", "8"]) {
              limit.value = value;
              limit.oninput();
            }
            finish({capacity: {headroom_workers: 3, mode: "<b>embedded</b>", mem_available_mb: null}});
            await sharedResponse;
            assert.equal(limit.value, "8");
            const hint = all(form).find(el => el.className.includes("batch-capacity"));
            assert.ok(hint.textContent.includes("Host headroom: 3 workers (<b>embedded</b>)"));
            assert.equal(hint.children.length, 0);
            assert.match(hint.className, /ops-warn/);
        """)

    def test_batch_low_headroom_keeps_submit_enabled(self):
        self.run_module("""
            sharedResponse = {capacity: {headroom_workers: 0, mode: "embedded"}};
            const form = batch(), limit = field(form, "max_concurrency");
            await Promise.resolve();
            assert.deepEqual([limit.value, limit.placeholder], ["", "Auto (1)"]);
            const hint = all(form).find(el => el.className === "batch-capacity");
            assert.equal(hint.textContent, "Host headroom: 0 workers (embedded)");
            limit.value = "1";
            limit.oninput();
            assert.match(hint.textContent, /Limit exceeds headroom/);
            limit.value = "";
            limit.oninput();
            assert.equal(hint.className, "batch-capacity");
            assert.equal(hint.textContent, "Host headroom: 0 workers (embedded)");
            assert.ok(!action(form, "Run batch").disabled);
            field(form, "prompt").value = "Review";
            response = {results: [{state: "done"}]};
            await submit(form);
            assert.ok(!("max_concurrency" in calls.at(-1)[2]));
        """)

    def test_batch_capacity_unavailable(self):
        self.run_module("""
            for (const unavailable of [Error("unsupported"), Promise.reject(Error("offline")),
                                       Error("Unknown route."), undefined, {capacity: {headroom_workers: null}}]) {
              sharedResponse = unavailable;
              response = Error("offline");
              const form = batch();
              await Promise.resolve();
              const limit = field(form, "max_concurrency");
              assert.deepEqual([limit.value, limit.placeholder], ["", "Auto"]);
              assert.doesNotMatch(text(form), /unsupported|offline|headroom/);
              field(form, "prompt").value = "Review";
              response = {results: [{state: "done"}]};
              await submit(form);
              assert.ok(!("max_concurrency" in calls.at(-1)[2]));
              assert.match(text(form), /Batch complete/);
            }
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
            assert.deepEqual(calls, [sharedCall, ["POST", "/api/groups/7/batch", {
              tasks: [
                {harness: "codex", title: "Review", prompt: "Review\nchanges", effort: "ultra"},
                {harness: "agy", title: "", prompt: "Run tests"}
              ], post_board: true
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
        self.run_module(r"""
            const form = batch(), limit = field(form, "max_concurrency");
            field(form, "prompt").value = "   ";
            await submit(form);
            field(form, "prompt").value = "Review";
            for (const value of ["0", "1.5", "33", "invalid"]) {
              limit.value = value;
              await submit(form);
              assert.ok(text(form).includes("Choose a concurrency limit from 1 to 32."));
            }
            assert.deepEqual(calls, [sharedCall]);
            limit.value = "32";
            field(form, "post_board").checked = false;
            field(form, "effort").value = "max";
            response = Promise.reject(Error("  HTTP 413:\n  <b>Too large</b>\t" + "x".repeat(200)));
            await submit(form);
            assert.equal(calls[1][2].max_concurrency, 32);
            assert.equal(calls[1][2].post_board, false);
            assert.equal(calls[1][2].tasks[0].effort, "max");
            assert.equal(completed.length, 0);
            assert.equal(tags(form, "article").length, 0);
            const info = all(form).find(el => el.className === "ops-status");
            const detail = "HTTP 413: <b>Too large</b> ".padEnd(140, "x");
            assert.equal(info.textContent, "Batch failed: " + detail + " · Check group activity before retrying.");
            assert.equal(info.children.length, 0);
            response = Error("   ");
            await submit(form);
            assert.equal(info.textContent, "Batch results unavailable. Check group activity before retrying.");
            assert.ok(!action(form, "Run batch").disabled);
        """)

    def test_batch_provider_defaults_and_cloud_dry_run(self):
        self.run_module(r"""
            const form = batch(), provider = field(form, "provider");
            const cloud = all(form).find(el => el.className === "batch-cloud");
            const hint = all(form).find(el => el.className === "batch-cloud-status");
            const limit = field(form, "max_concurrency");
            assert.equal(provider.value, "local");
            assert.deepEqual(provider.children.map(opt => [opt.value, opt.textContent]),
              [["local", "Local CLI"], ["cloud", "Cloud batch"]]);
            assert.ok(cloud.hidden && hint.hidden && !form.noValidate);
            assert.ok(tags(cloud, "input").every(el => el.disabled));
            assert.deepEqual(calls, [sharedCall]);
            field(form, "title").value = "  Review  ";
            field(form, "prompt").value = "Check\nchanges";
            field(form, "effort").value = "high";
            limit.value = "7";
            response = {enabled: false, runner_configured: false, snapshot_dir_configured: false};
            await switchProvider(form, "cloud");
            assert.deepEqual(calls, [sharedCall, cloudCall]);
            assert.ok(!cloud.hidden && !hint.hidden && limit.disabled && form.noValidate);
            assert.ok(all(form).find(el => el.className === "batch-capacity").hidden);
            assert.match(text(hint), /Dry-run only.*\$1\.00 USD \/ 100 GB/);
            for (const name of ["harness", "effort", "max_concurrency"]) {
              const control = field(form, name);
              assert.ok(control.disabled && tags(form, "label").find(el => el.children.includes(control)).hidden);
            }
            const bucket = field(form, "bucket");
            assert.equal(bucket.value, "free");
            assert.deepEqual(bucket.children.map(opt => opt.value), ["free", "enterprise", "radar"]);
            for (const [name, ...expected] of [
              ["total_budget_usd", "0.05", 0.001, 1, 0.01],
              ["max_gb", "25", 0.1, 100, 0.5], ["workers", "3", 1, 8, 1]
            ]) {
              const input = field(form, name);
              assert.deepEqual([input.value, input.min, input.max, input.step], expected);
              assert.ok(!input.disabled);
            }
            const dry = field(form, "dry_run"), publish = field(form, "publish_snapshot");
            assert.ok(dry.checked && dry.disabled && !publish.checked && publish.disabled);
            response = cloudResult;
            await submit(form);
            assert.deepEqual(calls[2], ["POST", "/api/groups/7/batch", {
              provider: "cloud", schema: 1, bucket: "free", tasks: [{title: "Review", prompt: "Check\nchanges"}],
              dry_run: true, total_budget_usd: 0.05, max_gb: 25, workers: 3, post_board: true, publish_snapshot: false
            }]);
            assert.deepEqual(completed, [cloudResult]);
            const results = all(form).find(el => el.className === "batch-results");
            assert.match(text(results), /Dry run.*Bucket free.*Spend \$0\.00 \/ \$0\.05.*Scan 0 \/ 25 GB.*Estimate \$0\.003/);
            assert.doesNotMatch(text(results), /Session|Exit code/);
            assert.equal(tags(results, "article").length, 1);
            assert.equal(tags(results, "code")[0].textContent, cloudResult.results[0].id);
            assert.deepEqual(tags(results, "pre").map(el => el.textContent),
              [cloudResult.board_summary, cloudResult.results[0].summary]);
            assert.ok(tags(results, "pre").every(el => el.children.length === 0));

            await switchProvider(form, "local");
            assert.ok(cloud.hidden && hint.hidden && !form.noValidate && !limit.disabled);
            assert.equal(results.children.length, 0);
            assert.ok(!field(form, "effort").disabled);
            response = {results: [{state: "done"}]};
            await submit(form);
            assert.deepEqual(calls.slice(3), [["POST", "/api/groups/7/batch", {
              tasks: [{harness: "codex", title: "Review", prompt: "Check\nchanges", effort: "high"}],
              max_concurrency: 7, post_board: true
            }]]);
        """)

    def test_cloud_status_unavailable_or_disabled_forces_dry_run(self):
        self.run_module("""
            for (const status of [Error("404 private detail"), Promise.reject(Error("private detail")),
                                  undefined, {...ready, enabled: false, snapshot_dir_configured: false},
                                  {enabled: "true", runner_configured: true}, {enabled: true, runner_configured: false}]) {
              const form = batch();
              response = status;
              await switchProvider(form, "cloud");
              assert.match(text(form), /Dry-run only/);
              assert.doesNotMatch(text(form), /private detail/);
              const dry = field(form, "dry_run"), publish = field(form, "publish_snapshot");
              assert.ok(dry.disabled && dry.checked && publish.disabled);
              dry.checked = false;
              publish.checked = true;
              field(form, "prompt").value = "Check";
              response = cloudResult;
              await submit(form);
              assert.equal(calls.at(-1)[2].dry_run, true);
              assert.equal(calls.at(-1)[2].publish_snapshot, false);
              assert.match(text(form), /Dry run complete/);
            }
        """)

    def test_cloud_caps_and_live_submission(self):
        self.run_module(r"""
            const form = batch();
            response = ready;
            await switchProvider(form, "cloud");
            assert.match(text(form), /Live runner ready/);
            const dry = field(form, "dry_run"), publish = field(form, "publish_snapshot");
            assert.ok(dry.checked && !dry.disabled && !publish.checked && !publish.disabled);
            field(form, "prompt").value = "  ";
            await submit(form);
            assert.match(text(form), /Enter a prompt/);
            field(form, "prompt").value = "Review";
            for (const [name, invalid, max] of [
              ["bucket", ["unknown"], "enterprise"],
              ["total_budget_usd", ["", "NaN", "0", "0.0001", "1.001"], "1.00"],
              ["max_gb", ["", "0", "0.01", "100.01", "Infinity"], "100"],
              ["workers", ["", "0", "1.5", "9"], "8"]
            ]) {
              for (const value of invalid) {
                field(form, name).value = value;
                await submit(form);
                assert.match(text(form), /Choose a/);
              }
              field(form, name).value = max;
            }
            assert.deepEqual(calls, [sharedCall, cloudCall]);
            dry.checked = false;
            dry.onchange();
            assert.equal(action(form, "Run live batch").type, "submit");
            publish.checked = true;
            field(form, "post_board").checked = false;
            let finish;
            response = new Promise(resolve => finish = resolve);
            const pending = submit(form);
            assert.deepEqual(calls.at(-1), ["POST", "/api/groups/7/batch", {
              provider: "cloud", schema: 1, bucket: "enterprise", tasks: [{title: "", prompt: "Review"}],
              dry_run: false, total_budget_usd: 1, max_gb: 100, workers: 8, post_board: false, publish_snapshot: true
            }]);
            for (const name of ["provider", "bucket", "workers", "dry_run", "publish_snapshot"])
              assert.ok(field(form, name).disabled);
            await submit(form);
            assert.equal(calls.length, 3);
            finish({...cloudResult, dry_run: false, state: "error", bucket: "enterprise",
              caps: {total_budget_usd: 1, max_gb: 100}, usage: {spent_usd: 0.12, scanned_gb: 1.5},
              snapshot_published: true, results: [{id: "review", state: "error", summary: "Failed"}]});
            await pending;
            assert.match(text(form), /Cloud batch failed.*Live.*Bucket enterprise.*Spend \$0\.12 \/ \$1\.00.*Scan 1\.5 \/ 100 GB/);
            assert.match(text(form), /Telemetry published.*error.*review.*Failed/);
            assert.ok(!dry.disabled && !publish.disabled);
            controller = false;
            await submit(form);
            assert.equal(calls.length, 3);
        """)

    def test_cloud_task_cap_preserves_local_drafts(self):
        self.run_module("""
            const form = batch(), add = action(form, "Add task"), run = action(form, "Run batch");
            for (let i = 1; i < 33; i++) add.onclick();
            tags(form, "textarea").forEach((input, i) => input.value = "Task " + i);
            response = ready;
            await switchProvider(form, "cloud");
            assert.ok(add.disabled && run.disabled);
            assert.match(text(form), /33 \\/ 32.*Remove/);
            await submit(form);
            assert.deepEqual(calls, [sharedCall, cloudCall]);
            await switchProvider(form, "local");
            assert.ok(!add.disabled && !run.disabled);
            assert.equal(tags(form, "textarea")[32].value, "Task 32");
            await switchProvider(form, "cloud");
            action(form, "Remove").onclick();
            action(form, "Remove").onclick();
            assert.ok(!add.disabled);
            add.onclick();
            add.onclick();
            assert.equal(tags(form, "fieldset").length, 32);
            assert.ok(add.disabled && !run.disabled);
            assert.ok(field(tags(form, "fieldset")[31], "harness").disabled);
            tags(form, "textarea")[31].value = "Last";
            response = {...cloudResult, results: Array(32).fill(cloudResult.results[0])};
            await submit(form);
            const tasks = calls.at(-1)[2].tasks;
            assert.equal(tasks.length, 32);
            assert.deepEqual(tasks[31], {title: "", prompt: "Last"});
            assert.equal(tags(form, "article").length, 32);
        """)

    def test_cloud_status_race_and_reentry_reset_live_opt_in(self):
        self.run_module("""
            const form = batch(), dry = field(form, "dry_run"), publish = field(form, "publish_snapshot");
            let resolve;
            response = new Promise(done => resolve = done);
            const stale = switchProvider(form, "cloud");
            assert.ok(dry.checked && dry.disabled && publish.disabled);
            await switchProvider(form, "local");
            response = {enabled: false, snapshot_dir_configured: true};
            await switchProvider(form, "cloud");
            resolve(ready);
            await stale;
            assert.ok(dry.checked && dry.disabled && !publish.disabled);
            await switchProvider(form, "local");
            response = ready;
            await switchProvider(form, "cloud");
            dry.checked = false;
            publish.checked = true;
            await switchProvider(form, "local");
            await switchProvider(form, "cloud");
            assert.ok(dry.checked && !publish.checked);
        """)

    def test_cloud_status_arrives_during_dry_run_at_lower_limits(self):
        self.run_module("""
            const form = batch();
            let statusReady, batchDone;
            response = new Promise(resolve => statusReady = resolve);
            const checking = switchProvider(form, "cloud");
            field(form, "bucket").value = "radar";
            field(form, "prompt").value = "Check";
            field(form, "total_budget_usd").value = "0.001";
            field(form, "max_gb").value = "0.1";
            field(form, "workers").value = "1";
            response = new Promise(resolve => batchDone = resolve);
            const pending = submit(form);
            statusReady(ready);
            await checking;
            assert.ok(field(form, "dry_run").disabled && field(form, "publish_snapshot").disabled);
            assert.deepEqual(calls.at(-1), ["POST", "/api/groups/7/batch", {
              provider: "cloud", schema: 1, bucket: "radar", tasks: [{title: "", prompt: "Check"}],
              dry_run: true, total_budget_usd: 0.001, max_gb: 0.1, workers: 1, post_board: true, publish_snapshot: false
            }]);
            batchDone({...cloudResult, bucket: "radar", caps: {total_budget_usd: 0.001, max_gb: 0.1}});
            await pending;
            assert.ok(!field(form, "dry_run").disabled && field(form, "dry_run").checked);
            assert.ok(text(form).includes("Spend $0.00 / $0.001"));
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
            assert.deepEqual(calls, [sharedCall]);
            controller = true;
            const open = batch();
            action(open, "Add task").onclick();
            for (const prompt of tags(open, "textarea")) prompt.value = "Review";
            controller = false;
            action(open, "Remove").onclick();
            await submit(open);
            assert.equal(tags(open, "fieldset").length, 2);
            assert.deepEqual(calls, [sharedCall, sharedCall]);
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
