"""Offline settings panel checks with the Workspace DOM and request interfaces."""
from pathlib import Path
import re
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "web/settings_ui.js"
CSS = ROOT / "web/settings_ui.css"
NODE = shutil.which("node")


class SettingsAssets(unittest.TestCase):
    def test_assets_and_safety(self):
        for path in (JS, CSS):
            with self.subTest(asset=path.name):
                source = path.read_text(encoding="utf-8")
                self.assertTrue(source.strip())
                self.assertNotRegex(source, r"(?i)\b(?:(?:inner|outer)HTML|insertAdjacentHTML|document\s*\.\s*write(?:ln)?)\b")
                self.assertNotRegex(source, r"(?i)\b(?:https?|wss?|ftp):|//[^\s/]|@import\b")
                self.assertNotRegex(source, r"\b(?:fetch|XMLHttpRequest|localStorage|sessionStorage|console|eval)\b")

    def test_export_and_responsive_styles(self):
        self.assertRegex(JS.read_text(encoding="utf-8"), r"\bexport\s+function\s+createSettingsPanel\s*\(")
        css = CSS.read_text(encoding="utf-8")
        for rule in (".settings-panel", ".settings-override", ".settings-status", "@container", "var(--mint)"):
            self.assertIn(rule, css)

    def test_routes_match_daemon_contract(self):
        contract = (ROOT / "docs/orbitd-contract.md").read_text(encoding="utf-8")
        js = JS.read_text(encoding="utf-8")
        paths = re.findall(r"""/api/[^'"\s]+""", js)
        self.assertEqual(len(paths), js.count("/api/"))
        self.assertEqual(set(paths), {"/api/settings"})
        for method in ("GET", "PATCH"):
            self.assertIn(f"`{method} /api/settings`", contract)

    @unittest.skipUnless(NODE, "Node.js is unavailable")
    def test_javascript_syntax(self):
        result = subprocess.run([NODE, "--check", "web/settings_ui.js"], cwd=ROOT,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)


@unittest.skipUnless(NODE, "Node.js is unavailable")
class SettingsBehavior(unittest.TestCase):
    def run_module(self, script):
        helpers = r"""
            import assert from "node:assert/strict";
            import {createSettingsPanel} from "./web/settings_ui.js";

            function node(tag, className = "", textContent = "") {
              return {
                tag, className, textContent, value: "", disabled: false, children: [], dataset: {},
                append(...items) { this.children.push(...items); },
                setAttribute(key, value) { this[key] = value; }
              };
            }
            const button = (label, onclick, cls, symbol, write) =>
              Object.assign(node("button", cls, label), {onclick, type: "button", dataset: write ? {write: ""} : {}});
            const saved = {
              forgejo_url: "http://localhost:3000", forgejo_provider: "gitea",
              forgejo_repos: ["team/first", "team/second"], forgejo_token_path: "/run/orbit/forgejo.token",
              use_mullvad_exclude: true, lan_viewer_url: "http://localhost:8080",
              default_harness: "codex", default_codex_profile: "dev_1.0"
            };
            const settings = (values = saved, env = {}) => ({
              schema: 1, settings: values, effective: {...values, ...env}, overrides: Object.keys(env),
              path: "/home/user/.orbit-agy/settings.json"
            });
            const calls = [], completed = [];
            const get = ["GET", "/api/settings", undefined];
            let response = settings(), controller = true;
            function request(path, data, method = data ? "POST" : "GET") {
              calls.push([method, path, data]);
              if (response instanceof Error) throw response;
              return response;
            }
            const {element, refresh} = createSettingsPanel({
              node, button, icon: () => node("svg"), request, writable: () => controller,
              onSaved: result => completed.push(result)
            });
            const all = el => [el, ...el.children.flatMap(all)];
            const tags = tag => all(element).filter(el => el.tag === tag);
            const text = el => all(el).map(child => child.textContent).join(" ");
            const fields = all(element).filter(el => ["input", "select", "textarea"].includes(el.tag));
            const field = name => fields.find(el => el.name === name);
            const label = name => tags("label").find(el => all(el).includes(field(name)));
            const badge = name => all(label(name)).find(el => el.className === "settings-override");
            const save = tags("button").find(el => el.textContent === "Save");
            const reload = tags("button").find(el => el.textContent === "Refresh");
            const status = all(element).find(el => el.role === "status");
            const writes = [...fields, save];
            async function submit() {
              let prevented = false;
              await element.onsubmit({preventDefault() { prevented = true; }});
              assert.ok(prevented);
            }
        """
        result = subprocess.run([NODE, "--input-type=module"], cwd=ROOT, input=helpers + script,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_form_fields_and_saved_values(self):
        self.run_module(r"""
            assert.equal(element.tag, "form");
            assert.equal(save.type, "submit");
            assert.equal(reload.type, "button");
            assert.ok(writes.every(el => el.disabled));
            await submit();
            assert.deepEqual(calls, []);
            await refresh();
            assert.deepEqual(calls, [get]);
            assert.ok(writes.every(el => !el.disabled && "write" in el.dataset));
            assert.ok(text(element).includes(response.path));
            assert.deepEqual(fields.map(el => el.name).sort(), Object.keys(saved).sort());
            for (const [name, value] of Object.entries(saved)) {
              assert.ok(label(name));
              const control = field(name);
              assert.equal(control.autocomplete, "off");
              if (name === "use_mullvad_exclude") {
                assert.equal(control.type, "checkbox");
                assert.equal(control.checked, true);
              } else {
                assert.equal(control.value, Array.isArray(value) ? value.join("\n") : value);
                if (control.tag === "input") assert.equal(control.type, "text");
              }
            }
            assert.equal(tags("textarea")[0].name, "forgejo_repos");
            assert.deepEqual(tags("select").map(el => el.children.map(opt => opt.value)),
              [["auto", "forgejo", "gitea", "git"], ["shell", "codex", "agy"]]);
            assert.match(text(label("forgejo_token_path")), /PATs.*private.*0600.*never.*settings\.json/);
            assert.doesNotMatch(text(element), /Env override/);
        """)

    def test_overrides_are_plain_text_and_never_saved_as_defaults(self):
        self.run_module(r"""
            const env = {forgejo_url: "", forgejo_provider: "git", forgejo_repos: ["other/a", "other/b"],
                         use_mullvad_exclude: false, forgejo_token_path: "/run/<b>file</b>",
                         lan_viewer_url: "http://localhost:9000"};
            response = {...settings(saved, env), path: "/<i>host</i>/settings.json"};
            await refresh();
            assert.equal(tags("code")[0].textContent, response.path);
            assert.equal(tags("code")[0].children.length, 0);
            for (const [name, value] of Object.entries(env)) {
              const display = Array.isArray(value) ? value.join(", ") : String(value);
              assert.equal(badge(name).textContent, "Env override: " + (display || "(empty)"));
              assert.equal(badge(name).children.length, 0);
            }
            assert.equal(field("use_mullvad_exclude").checked, true);
            assert.equal(field("forgejo_repos").value, "team/first\nteam/second");
            field("default_harness").value = "agy";
            const changed = {...saved, default_harness: "agy"};
            response = settings(changed, env);
            await submit();
            assert.deepEqual(calls, [get, ["PATCH", "/api/settings", {default_harness: "agy"}]]);
            assert.equal(badge("use_mullvad_exclude").textContent, "Env override: false");
            assert.match(status.textContent, /saved.*overrides/);
            response = settings(changed);
            await reload.onclick();
            assert.doesNotMatch(text(element), /Env override|<i>|<b>/);
            assert.deepEqual(completed, [settings(changed, env)]);
        """)

    def test_single_field_patch_preserves_another_tabs_changes(self):
        self.run_module("""
            await refresh();
            field("use_mullvad_exclude").checked = false;
            // A different tab already changed the profile on the daemon.
            response = settings({...saved, default_codex_profile: "other", use_mullvad_exclude: false});
            await submit();
            assert.deepEqual(calls, [get, ["PATCH", "/api/settings", {use_mullvad_exclude: false}]]);
            assert.equal(field("default_codex_profile").value, "other");
            assert.deepEqual(completed, [response]);

            const repos = ["team/second", "team/first"];
            field("forgejo_repos").value = repos.join(", ");
            response = settings({...response.settings, forgejo_repos: repos});
            await submit();
            assert.deepEqual(calls.at(-1), ["PATCH", "/api/settings", {forgejo_repos: repos}]);
        """)

    def test_unchanged_or_equivalent_values_skip_patch(self):
        self.run_module(r"""
            await refresh();
            await submit();
            assert.equal(status.textContent, "No changes to save.");
            field("forgejo_repos").value = " team/first, \r\nteam/second, ";
            field("default_codex_profile").value = " " + saved.default_codex_profile + " ";
            element.oninput();
            await submit();
            assert.equal(status.textContent, "No changes to save.");
            assert.deepEqual(calls, [get]);
            assert.deepEqual(completed, []);
        """)

    def test_patch_only_known_fields_and_apply_normalized_response(self):
        self.run_module(r"""
            response = settings({...saved, unknown: "ignored"});
            await refresh();
            field("forgejo_url").value = " http://localhost:4321/ ";
            field("forgejo_provider").value = "forgejo";
            field("forgejo_repos").value = " a/one, , b/two\r\n\n c/three , a/one, ";
            field("forgejo_token_path").value = "/run/new file ";
            field("use_mullvad_exclude").checked = false;
            field("lan_viewer_url").value = "   ";
            field("default_harness").value = "shell";
            field("default_codex_profile").value = " work ";
            element.oninput();
            assert.match(status.textContent, /Unsaved/);
            const payload = {
              forgejo_url: "http://localhost:4321/", forgejo_provider: "forgejo",
              forgejo_repos: ["a/one", "b/two", "c/three", "a/one"], forgejo_token_path: "/run/new file ",
              use_mullvad_exclude: false, lan_viewer_url: "", default_harness: "shell", default_codex_profile: "work"
            };
            response = settings({...payload, forgejo_url: "http://localhost:4321",
                                 forgejo_repos: ["a/one", "b/two", "c/three"]});
            await submit();
            assert.deepEqual(calls, [get, ["PATCH", "/api/settings", payload]]);
            assert.deepEqual(completed, [response]);
            assert.match(status.textContent, /saved/i);
            assert.equal(field("forgejo_url").value, response.settings.forgejo_url);
            assert.equal(field("forgejo_repos").value, "a/one\nb/two\nc/three");
            await submit();
            assert.equal(status.textContent, "No changes to save.");
            assert.equal(calls.length, 2);
            for (const el of fields) if (el.tag !== "select") el.value = "";
            field("forgejo_provider").value = "auto";
            const defaults = {forgejo_url: "", forgejo_provider: "auto", forgejo_repos: [], forgejo_token_path: "",
                              use_mullvad_exclude: false, lan_viewer_url: "", default_harness: "shell",
                              default_codex_profile: ""};
            response = settings(defaults);
            await submit();
            assert.deepEqual(calls.at(-1), ["PATCH", "/api/settings", {
              forgejo_url: "", forgejo_provider: "auto", forgejo_repos: [], forgejo_token_path: "",
              default_codex_profile: ""
            }]);
        """)

    def test_observer_and_role_changes(self):
        self.run_module("""
            controller = false;
            await refresh();
            assert.match(status.textContent, /read-only/i);
            assert.ok(writes.every(el => el.disabled));
            assert.ok(!reload.disabled);
            assert.equal(field("forgejo_provider").value, saved.forgejo_provider);
            await submit();
            controller = true;
            await reload.onclick();
            assert.ok(writes.every(el => !el.disabled));
            controller = false;
            await submit();
            assert.ok(writes.every(el => el.disabled));
            assert.match(status.textContent, /read-only/i);
            assert.deepEqual(calls, [get, get]);
            assert.deepEqual(completed, []);
        """)

    def test_pending_requests_exclude_repeated_submissions_and_recheck_role(self):
        self.run_module("""
            let finish;
            for (const run of [refresh, submit]) {
              if (run === submit) field("default_harness").value = "shell";
              response = new Promise(resolve => finish = resolve);
              const pending = run();
              assert.ok(reload.disabled && writes.every(el => el.disabled && !("write" in el.dataset)));
              assert.match(status.textContent, run === refresh ? /Loading/ : /Saving/);
              await submit();
              await refresh();
              if (run === submit) controller = false;
              finish(run === refresh ? settings() : settings({...saved, default_harness: "shell"}));
              await pending;
              assert.ok(!reload.disabled);
              assert.ok(writes.every(el => el.disabled === !controller));
            }
            assert.deepEqual(calls, [get, ["PATCH", "/api/settings", {default_harness: "shell"}]]);
            assert.deepEqual(completed, [settings({...saved, default_harness: "shell"})]);
        """)

    def test_invalid_fields_block_submission(self):
        self.run_module(r"""
            await refresh();
            for (const [name, value, hint] of [
              ["forgejo_token_path", "fictional", /path/i],
              ["forgejo_token_path", "/run/../file", /path/i],
              ["forgejo_token_path", "/run/bad\u0000file", /path/i],
              ["forgejo_token_path", "/run/" + "a1".repeat(20), /credentials/],
              ["forgejo_token_path", "/run/Bearer fictional", /credentials/],
              ["default_codex_profile", "ghp_" + "fictional".repeat(2), /credentials/],
              ["forgejo_repos", "team/" + "A2".repeat(32), /credentials/],
              ["forgejo_url", "http://user:fictional@localhost", /URL/],
              ["lan_viewer_url", "http://localhost/?key=fictional", /URL/],
              ["forgejo_repos", "no-owner", /owner\/repo/],
              ["forgejo_repos", "owner/..", /owner\/repo/],
              ["forgejo_repos", Array(33).fill("a/b").join(","), /32/],
              ["default_codex_profile", "-bad", /profile/]
            ]) {
              const control = field(name), original = control.value;
              control.value = value;
              await submit();
              assert.match(status.textContent, hint);
              assert.doesNotMatch(text(element), /fictional/);
              control.value = original;
            }
            assert.deepEqual(calls, [get]);
            assert.deepEqual(completed, []);
        """)

    def test_failed_or_malformed_reads_lock_writes_until_recovery(self):
        self.run_module("""
            await refresh();
            for (response of [Error("private detail"), null, {...settings(), schema: 2},
                              settings({...saved, forgejo_repos: "invalid"}),
                              settings({...saved, use_mullvad_exclude: "false"}),
                              {...settings(), overrides: null}, {...settings(), effective: null}]) {
              await refresh();
              assert.match(status.textContent, /could not load/i);
              assert.doesNotMatch(text(element), /private detail/);
              assert.ok(!reload.disabled && writes.every(el => el.disabled));
              await submit();
            }
            assert.ok(calls.every(([method]) => method === "GET"));
            response = settings();
            await reload.onclick();
            assert.ok(writes.every(el => !el.disabled));
        """)

    def test_failed_save_preserves_edits_and_does_not_echo_errors(self):
        self.run_module("""
            await refresh();
            field("default_codex_profile").value = "edited";
            for (response of [Error("private detail"), {error: "private detail"}]) {
              await submit();
              assert.match(status.textContent, /could not save/i);
              assert.doesNotMatch(text(element), /private detail/);
              assert.equal(field("default_codex_profile").value, "edited");
              assert.ok(!save.disabled && !reload.disabled);
              assert.deepEqual(completed, []);
            }
            response = settings({...saved, default_codex_profile: "edited"});
            await submit();
            assert.deepEqual(completed, [response]);
        """)


if __name__ == "__main__":
    unittest.main()
