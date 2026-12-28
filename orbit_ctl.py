#!/usr/bin/env -S python3 -I
"""Local orbitd client. No direct database, transcript or harness access."""
from __future__ import annotations

import argparse
import http.client
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


def sibling(name):
    module = sys.modules.get(name) or sys.modules.get(f"orbit_lib.{name}")
    if module is not None:
        sys.modules.setdefault(name, module)
        return module
    here = Path(__file__).resolve().parent
    for path in (here / f"{name}.py", here / "orbit_lib" / f"{name}.py"):
        if path.is_file():
            spec = importlib.util.spec_from_file_location(name, path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            alias = f"orbit_lib.{name}" if path.parent.name == "orbit_lib" else None
            if alias:
                sys.modules.setdefault(alias, module)
            try:
                spec.loader.exec_module(module)
            except BaseException:
                sys.modules.pop(name, None)
                if alias and sys.modules.get(alias) is module:
                    sys.modules.pop(alias, None)
                raise
            return module
    raise FileNotFoundError(f"Orbit module not found: {name}")


groups = sibling("orbit_groups")
DEFAULT_URL = "http://127.0.0.1:4780"
_MAX_JSON_INPUT = 256 * 1024
_SETTING_FIELDS = (
    "forgejo_url", "forgejo_repos", "forgejo_provider", "forgejo_token_path",
    "use_mullvad_exclude", "lan_viewer_url", "default_harness", "default_codex_profile",
)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class DaemonError(RuntimeError):
    def __init__(self, error: urllib.error.HTTPError):
        self.status = error.code
        try:
            detail = json.loads(error.read(8192))["error"]["message"]
        except (ValueError, KeyError, TypeError):
            detail = "Request failed."
        super().__init__(f"HTTP {self.status}: {detail}")


class Client:
    """Use only a loopback origin, even in environments with HTTP proxies."""

    def __init__(self, url: str, token: str):
        match = re.fullmatch(r"https?://(?:127\.0\.0\.1|localhost|\[::1\])(?::([0-9]{1,5}))?/?", url)
        if not match or (match[1] and not 1 <= int(match[1]) <= 65535):
            raise ValueError("Expected a loopback HTTP(S) daemon URL.")
        if token and (not token.isascii() or not token.isprintable() or " " in token):
            raise ValueError("Invalid bearer token.")
        self.url = url.rstrip("/")
        self._token = token
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def request(self, path: str, body: dict | None = None, *, method: str | None = None,
                timeout: float = 15) -> dict:
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            limit = 9 * 1024 * 1024 if path == "import" else 1024 * 1024
            if len(data) > limit:
                label = "9 MiB" if limit > 1024 * 1024 else "1 MiB"
                raise ValueError(f"Request exceeds the {label} limit.")
        request = urllib.request.Request(self.url + "/api/" + path, data=data, method=method)
        if data is not None:
            request.add_header("Content-Type", "application/json; charset=utf-8")
        if self._token:
            request.add_unredirected_header("Authorization", "Bearer " + self._token)
        try:
            with self._opener.open(request, timeout=timeout) as response:
                if getattr(response, "status", None) == 204:
                    return {}
                result = json.load(response)
        except urllib.error.HTTPError as error:
            with error:
                raise DaemonError(error) from None
        if not isinstance(result, dict):
            raise ValueError("Expected a JSON object from orbitd.")
        return result


def _id(value: str) -> int:
    if not value.isascii() or not value.isdecimal() or not 0 < int(value) < 2**63:
        raise ValueError("Expected a positive integer ID.")
    return int(value)


def _env_id(name: str) -> int | None:
    value = os.environ.get(name)
    if not value:
        return None
    try:
        return _id(value)
    except ValueError:
        raise ValueError(f"{name} must be a positive integer.") from None


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse normally echoes unknown options and their values to stderr.
        if re.search(r"--[\w-]*(?:token|password|secret|api-key)[=\s]", message):
            message = "Keep credentials off the command line. Use --forgejo-token-path for settings."
        super().error(message)


def build_parser() -> argparse.ArgumentParser:
    # Suppressed defaults let explicit options work on either side of the verb.
    common = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS,
                                     allow_abbrev=False)
    common.add_argument("--url", "--daemon-url", help="loopback ORBIT_DAEMON_URL")
    common.add_argument("--profile", help="remote profile name from ~/.orbit-agy/remotes.json")
    common.add_argument("--group", type=_id, metavar="ID", help="override ORBIT_GROUP_ID")
    common.add_argument("--session", type=_id, metavar="ID", help="session ID or board author")
    common.add_argument("--json", action="store_true", help="write the daemon response as JSON")
    settings_options = argparse.ArgumentParser(add_help=False, parents=[common])
    settings_options.add_argument("--token", help=argparse.SUPPRESS, default=argparse.SUPPRESS)
    common.add_argument("--token", help="daemon bearer (prefer ORBIT_TOKEN)")
    parser = _ArgumentParser(prog="orbit-ctl", parents=[common], allow_abbrev=False, description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name, help_text, *, parent=commands, options=common, **kwargs):
        return parent.add_parser(name, parents=[options], allow_abbrev=False, help=help_text, **kwargs)

    spawn = command("spawn", "start an unmodified CLI in a project or group")
    spawn.add_argument("--harness", required=True, choices=("agy", "codex", "shell"))
    spawn.add_argument("--role", choices=("worker", "coordinator", "standalone"))
    spawn.add_argument("--mode", choices=("pty", "structured"), default="pty")
    spawn.add_argument("--project", type=_id, metavar="ID")
    for name in ("title", "prompt", "model", "effort"):
        spawn.add_argument("--" + name)
    spawn.add_argument("--codex-profile", metavar="PROFILE",
                       help="Codex config profile (-p) preserving the shared background server")
    location = spawn.add_mutually_exclusive_group()
    location.add_argument("--cwd")
    location.add_argument("--worktree", action="store_true", help="check out a fresh local branch")

    send = command("send", "send SESSION TEXT or --session ID/--target NAME --prompt TEXT")
    send.add_argument("session_id", nargs="?", type=_id)
    send.add_argument("text", nargs="?")
    send.add_argument("--target", choices=("all_workers", "coordinator"))
    send.add_argument("--prompt")
    send.add_argument("--no-submit", action="store_true")
    send.add_argument("--sender-session", type=_id, help="override ORBIT_SESSION_ID for dispatch")

    status = command("status", "list sessions or inspect a group")
    status.add_argument("--project", type=_id, metavar="ID")
    status.add_argument("--runtime", action="store_true", help="include live pid/seq/size per session")

    summary = command("summary", "show session runtime or group events")
    summary.add_argument("session_id", nargs="?", type=_id)
    summary.add_argument("--lines", type=_id, metavar="N", help="limit human-readable output")

    tail = command("tail", "read recent output from a session buffer")
    tail.add_argument("session_id", nargs="?", type=_id)
    tail.add_argument("--lines", type=_id, metavar="N", default=80, help="number of trailing lines (1-500)")
    tail.add_argument("--raw", action="store_true", help="preserve ANSI escape codes")

    kill = command("kill", "send a signal to a running session")
    kill.add_argument("session_id", nargs="?", type=_id)
    kill.add_argument("--signal", choices=("SIGTERM", "SIGINT", "SIGKILL"), default="SIGTERM")

    wait = command("wait", "wait for matching group events on the board")
    wait.add_argument("--kind", choices=("handoff", "summary", "board", "info", "dispatch", "state", "error", "any"),
                      default="handoff")
    wait.add_argument("--after-id", type=int, metavar="ID", default=0)
    wait.add_argument("--count", type=_id, metavar="N", default=1)
    wait.add_argument("--distinct-sessions", action="store_true", help="count distinct session authors")
    wait.add_argument("--timeout", type=float, default=120.0)
    wait.add_argument("--interval", type=float, default=2.0)

    board = command("board", "read group events or post a message")
    board.add_argument("message", nargs="?")
    board.add_argument("--post", metavar="TEXT")
    board.add_argument("--kind", choices=("board", "handoff", "summary", "info"), default="board")
    board.add_argument("--after-id", type=int, metavar="ID")

    worktrees = command("worktrees", "list Orbit worktrees for a project")
    worktrees.add_argument("--project", type=_id, metavar="ID")

    settings = command("settings", "show or update daemon settings", options=settings_options)
    settings_actions = settings.add_subparsers(dest="action")
    settings.set_defaults(action="show")
    command("show", "show effective settings and environment overrides (default)",
            parent=settings_actions, options=settings_options)
    update = command("set", "update only the supplied settings", parent=settings_actions, options=settings_options)
    update.add_argument("--forgejo-url", metavar="URL")
    update.add_argument("--forgejo-repos", metavar="LIST", help="comma-separated owner/repo names, empty clears")
    update.add_argument("--forgejo-provider", choices=("auto", "forgejo", "gitea", "git"))
    update.add_argument("--forgejo-token-path", metavar="PATH", help="absolute file path on the daemon host")
    vpn = update.add_mutually_exclusive_group()
    vpn.add_argument("--mullvad-exclude", dest="use_mullvad_exclude", action="store_true", default=None)
    vpn.add_argument("--no-mullvad-exclude", dest="use_mullvad_exclude", action="store_false")
    update.add_argument("--lan-viewer-url", metavar="URL")
    update.add_argument("--default-harness", choices=("agy", "codex", "shell"))
    update.add_argument("--default-codex-profile", metavar="PROFILE")

    git_remotes = command("git-remotes", "compare HEAD with locally tracked Git branches")
    git_remotes.add_argument("--project", type=_id, metavar="ID")
    git_remotes.add_argument("--remote", metavar="NAME")
    git_remotes.add_argument("--branch", metavar="NAME")

    files = command("files", "list project files or preview a file")
    file_actions = files.add_subparsers(dest="action")
    files.set_defaults(action="list")
    listing = command("list", "list a directory (default)", parent=file_actions,
                      argument_default=argparse.SUPPRESS)
    preview = command("preview", "read a bounded, redacted file preview", parent=file_actions,
                      argument_default=argparse.SUPPRESS)
    # Keep scope flags supplied before the action, including the implicit list.
    for sub in (files, listing, preview):
        sub.add_argument("--project", type=_id, metavar="ID")
        sub.add_argument("--worktree", metavar="NAME")
    for sub in (files, listing):
        sub.add_argument("--path", metavar="REL", help="directory relative to the selected root")
        sub.add_argument("--hidden", action="store_true", help="include hidden entries")
        sub.add_argument("--limit", type=_id, metavar="N", help="maximum entries (1-500)")
    preview.add_argument("rel_path", help="file relative to the selected root")
    preview.add_argument("--max-bytes", type=_id, default=None, metavar="N", help="byte limit (1-262144)")
    preview.add_argument("--max-lines", type=_id, default=None, metavar="N", help="line limit (1-2000)")

    forgejo = command("forgejo", "show cached read-only Forgejo CI and PR summary")
    forgejo.add_argument("--refresh", action="store_true", help="bypass cache TTL")

    lan = command("lan", "show cached read-only LAN status viewer summary")
    lan.add_argument("--refresh", action="store_true", help="bypass cache TTL")

    cloud = command("cloud-batch", "check cloud runner status or submit a group batch")
    cloud_actions = cloud.add_subparsers(dest="action", required=True)
    command("status", "show live runner availability and limits", parent=cloud_actions)
    batch = command("run", "submit a manifest to --group ID (dry run by default)", parent=cloud_actions,
                    description="Pass --group ID explicitly. Only --live requests billable execution.")
    batch.add_argument("--manifest", type=Path, required=True, metavar="FILE",
                       help="JSON task list or object with tasks (up to 256 KiB)")
    batch.add_argument("--bucket", choices=("free", "enterprise", "radar"), default="free")
    batch.add_argument("--budget-usd", type=float, default=0.05, help="total USD cap (default 0.05, max 1)")
    batch.add_argument("--max-gb", type=float, default=25.0, help="scan cap in GB (default 25, max 100)")
    batch.add_argument("--workers", type=int, default=3, help="parallel workers (1-8, default 3)")
    batch.add_argument("--live", action="store_true", help="request billable execution on an enabled host")
    batch.add_argument("--no-board", dest="post_board", action="store_false", help="skip the board summary")
    batch.add_argument("--publish-snapshot", action="store_true", help="publish telemetry on the daemon host")
    batch.add_argument("--snapshot-name", default="cloud_batch_telemetry", metavar="NAME")

    publish = commands.add_parser("hub-publish", allow_abbrev=False,
                                  help="atomically publish a local hub snapshot without contacting orbitd")
    publish.add_argument("--snapshot-dir", type=Path, required=True, metavar="DIR")
    publish.add_argument("--name", required=True, help="snapshot stem without the .json extension")
    publish.add_argument("--input", type=Path, metavar="FILE", help="JSON object (default stdin, up to 256 KiB)")
    publish.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                         help="print the snapshot name, path and byte count as JSON")

    snapshot = command("snapshot", "export a group handoff snapshot")
    snapshot.add_argument("--max-events", type=_id, metavar="N", default=50)

    restart = command("restart", "relaunch an exited session from its saved directory/worktree")
    restart.add_argument("session_id", nargs="?", type=_id)
    restart.add_argument("--no-resume", action="store_true")

    health = command("health", "summarize group session health and pending workers")

    digest = command("digest", "format a redacted digest of recent handoff/summary/error events")
    digest.add_argument("--since-id", type=int, metavar="ID", default=0)
    digest.add_argument("--limit", type=_id, metavar="N", default=20)

    doctor = command("doctor", "run read-only Orbit host diagnostics")
    doctor.add_argument("--network", action="store_true", help="include Forgejo and LAN viewer reachability")

    prune = command("prune", "preview or prune clean orphaned Orbit worktrees for a project")
    prune.add_argument("--project", type=_id, metavar="ID")
    prune.add_argument("--apply", action="store_true", help="remove clean orphaned worktrees (default dry-run)")

    search = command("search", "search projects, groups, sessions, and redacted board events")
    search.add_argument("query")
    search.add_argument("--project", type=_id, metavar="ID")
    search.add_argument("--kinds", help="comma-separated subset of projects,groups,sessions,events")
    search.add_argument("--limit", type=_id, metavar="N", default=50)

    log = command("log", "export a cleaned, redacted log from a session buffer")
    log.add_argument("session_id", nargs="?", type=_id)
    log.add_argument("--lines", type=_id, metavar="N", default=300)

    timeline = command("timeline", "show a chronological group timeline and handoff counts")
    timeline.add_argument("--limit", type=_id, metavar="N", default=100)

    export_cmd = command("export", "export a redacted portable schema-1 Orbit bundle")
    export_cmd.add_argument("--out", metavar="FILE", help="write bundle to FILE (0600, no symlinks)")
    export_cmd.add_argument("--no-events", action="store_true")
    export_cmd.add_argument("--no-sessions", action="store_true")
    export_cmd.add_argument("--include-conversations", action="store_true")
    export_cmd.add_argument("--include-host-paths", action="store_true")

    import_cmd = command("import", "preview or apply a portable schema-1 Orbit bundle")
    import_cmd.add_argument("bundle_file", nargs="?")
    import_cmd.add_argument("--file", dest="bundle_path", metavar="FILE")
    import_cmd.add_argument("--mode", choices=("merge", "replace"), default="merge")
    import_cmd.add_argument("--remap", action="append", default=[], metavar="OLD=NEW")
    import_cmd.add_argument("--apply", action="store_true", help="apply changes (default dry-run)")

    remotes = command("remotes", "manage local remote daemon profiles (~/.orbit-agy/remotes.json)")
    remotes.add_argument("action", choices=("list", "add", "remove", "tunnel"), nargs="?", default="list")
    remotes.add_argument("--name")
    remotes.add_argument("--remote-url")
    remotes.add_argument("--ssh-host")
    remotes.add_argument("--remote-port", type=_id, default=4780)
    remotes.add_argument("--local-port", type=_id)
    remotes.add_argument("--mullvad-exclude", action="store_true")
    remotes.add_argument("--notes", default="")

    shared_cmd = command("shared", "inspect or start shared Codex and AGY background servers")
    shared_cmd.add_argument("--start", choices=("codex", "agy"), help="start the shared server for a harness")

    fleet_cmd = command("fleet", "show multi-daemon fleet health and LAN status")
    fleet_cmd.add_argument("--refresh", action="store_true", help="bypass LAN viewer cache TTL")

    command("capabilities", "show daemon identity, version, and capability flags")

    command("context", "show a redacted coordinator briefing and next commands")

    install_kit = command("install-kit", "install or check orbit-ctl, orbit skill, and AGENTS.md trigger")
    install_kit.add_argument("--bin-dir", type=Path)
    install_kit.add_argument("--skill-dir", type=Path, action="append")
    install_kit.add_argument("--agents-md", type=Path, action="append")
    install_kit.add_argument("--no-agents-md", action="store_true")
    install_kit.add_argument("--status", action="store_true", help="check drift without writing files")
    install_kit.add_argument("--dry-run", action="store_true", help="preview changes without writing files")
    return parser


def _spawn(client: Client, args: argparse.Namespace, group_id: int | None) -> dict:
    project_id = args.project
    if args.harness == "shell" and args.mode != "pty":
        raise ValueError("The shell harness requires PTY mode.")
    if args.prompt is not None:
        groups.harnesses.validate_prompt(args.prompt)
    if args.cwd is not None:
        groups.harnesses.validate_cwd(args.cwd)
    if group_id is None and project_id is None:
        sid = getattr(args, "session", None) or _env_id("ORBIT_SESSION_ID")
        if not sid:
            raise ValueError("Specify --project or --group to spawn a session.")
        session = client.request(f"sessions/{sid}")["session"]
        project_id, group_id = session["project_id"], session["group_id"]

    role = args.role or ("worker" if group_id else "standalone")
    worktree = args.worktree
    if group_id is not None:
        group = client.request(f"groups/{group_id}")["group"]
        if project_id is not None and group["project_id"] != project_id:
            raise ValueError("Group belongs to another project.")
        if role == "coordinator" and group.get("coordinator_session_id") is not None:
            raise ValueError("Group already has a coordinator.")
        project_id = group["project_id"]
        if role == "worker" and group.get("use_worktrees"):
            worktree = True
    body = {"project_id": project_id, "group_id": group_id, "role": role,
            "mode": args.mode, "harness": args.harness}
    for key in ("title", "cwd", "prompt", "model", "effort"):
        if getattr(args, key) is not None:
            body[key] = getattr(args, key)
    if getattr(args, "codex_profile", None) is not None:
        body["profile"] = args.codex_profile
    if worktree:
        if args.cwd:
            raise ValueError("Cannot override the working directory for an isolated worker.")
        result = _isolated_spawn(client, body)
    else:
        result = client.request("sessions", body)
    if group_id is not None and role == "coordinator":
        # The two links live on different REST resources. Recheck after spawn
        # in case the daemon linked them or another coordinator took the slot.
        sid = result["session"]["id"]
        try:
            current = client.request(f"groups/{group_id}")["group"]["coordinator_session_id"]
            if current is None:
                client.request(f"groups/{group_id}", {"coordinator_session_id": sid}, method="PATCH")
            elif current != sid:
                raise ValueError("Group already has a coordinator.")
        except Exception as exc:
            raise RuntimeError(f"Session #{sid} started. Could not confirm coordinator link: {exc}") from exc
    return result


def _isolated_spawn(client: Client, body: dict) -> dict:
    # orbitd allocates the integer session ID only after accepting this request.
    # Supply a unique checkout key and set the real process cwd before launch.
    root = client.request(f"projects/{body['project_id']}")["project"]["root_path"]
    manager = groups.WorktreeManager()
    path = manager.create_worktree(root, "spawn-" + secrets.token_hex(12))
    body.update(cwd=path, worktree_path=path)
    try:
        return client.request("sessions", body)
    except Exception as exc:
        # A lost response can mean the process already runs in this directory.
        if isinstance(exc, DaemonError) and exc.status in (400, 401, 403, 404, 409, 413, 429):
            try:
                manager.remove_worktree(root, path)
            except (OSError, RuntimeError, ValueError) as cleanup:
                raise RuntimeError(f"{exc}. Could not remove {path}: {cleanup}") from exc
            raise
        raise RuntimeError(f"{exc}. Check session status before removing {path}.") from exc


def _one(positional, option):
    if positional is not None and option is not None:
        raise ValueError("Supply a positional value or its named option only once.")
    return option if positional is None else positional


def _group_events(client: Client, group_id: int) -> dict:
    # The REST cursor pages from oldest to newest. Include recent handoffs
    # even when the group has outgrown the default board page.
    path = f"groups/{group_id}/events?limit=1000"
    events = []
    cursor = 0
    while True:
        page = client.request(path + (f"&after_id={cursor}" if cursor else ""))["events"]
        events.extend(page)
        if len(page) < 1000:
            return {"events": events}
        if page[-1]["id"] <= cursor:
            raise ValueError("Invalid event cursor from orbitd.")
        cursor = page[-1]["id"]


def _attach_runtime(client: Client, data: dict) -> dict:
    sessions = data.get("sessions")
    if isinstance(sessions, list):
        for item in sessions:
            try:
                item["runtime"] = client.request(f"sessions/{item['id']}").get("runtime")
            except DaemonError:
                item["runtime"] = None
    return data


def _wait_for_events(client: Client, group_id: int, args: argparse.Namespace) -> dict:
    if args.after_id < 0:
        raise ValueError("--after-id must be non-negative.")
    if not (0 < args.timeout <= 3600):
        raise ValueError("--timeout must be between 0 and 3600 seconds.")
    if not (0.2 <= args.interval <= 30):
        raise ValueError("--interval must be between 0.2 and 30 seconds.")
    cursor = args.after_id
    matched = []
    authors = set()
    deadline = time.monotonic() + args.timeout
    while True:
        page = client.request(f"groups/{group_id}/events?after_id={cursor}&limit=100")["events"]
        for event in page:
            cursor = event["id"]
            if args.kind != "any" and event.get("kind") != args.kind:
                continue
            if args.distinct_sessions:
                author = event.get("session_id")
                if author is None or author in authors:
                    continue
                authors.add(author)
            matched.append(event)
            if len(matched) >= args.count:
                return {"group_id": group_id, "matched": matched, "timed_out": False, "last_id": cursor}
        if len(page) == 100:
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"group_id": group_id, "matched": matched, "timed_out": True, "last_id": cursor}
        time.sleep(min(args.interval, remaining))


def _settings(client: Client, args: argparse.Namespace) -> dict:
    if hasattr(args, "token"):
        raise ValueError("Keep credentials off the settings command line.")
    if args.action != "set":
        return client.request("settings")
    patch = {key: value for key, value in vars(args).items() if key in _SETTING_FIELDS and value is not None}
    if not patch:
        raise ValueError("Specify at least one option for settings set.")
    if "forgejo_repos" in patch:
        repos = patch["forgejo_repos"].strip()
        patch["forgejo_repos"] = [repo.strip() for repo in repos.split(",")] if repos else []
    # Reject credentials locally. The validator fills defaults, which must stay out of PATCH.
    sibling("orbit_settings").validate_settings(patch)
    return client.request("settings", patch, method="PATCH")


def _project_id(client: Client, args: argparse.Namespace) -> int:
    project_id = getattr(args, "project", None) or _env_id("ORBIT_PROJECT_ID")
    if not project_id:
        sid = getattr(args, "session", None) or _env_id("ORBIT_SESSION_ID")
        if sid:
            project_id = client.request(f"sessions/{sid}")["session"]["project_id"]
    if not project_id:
        raise ValueError("Specify --project or set ORBIT_PROJECT_ID.")
    return project_id


def _project_get(client: Client, args: argparse.Namespace, resource: str, **params) -> dict:
    path = f"projects/{_project_id(client, args)}/{resource}"
    query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    return client.request(f"{path}?{query}" if query else path)


def _files(client: Client, args: argparse.Namespace) -> dict:
    if args.action == "preview":
        if args.path is not None or args.hidden or args.limit is not None:
            raise ValueError("--path, --hidden and --limit are only valid for files list.")
        if not args.rel_path:
            raise ValueError("Specify a relative file path for files preview.")
        if args.max_bytes is not None and args.max_bytes > 262144:
            raise ValueError("--max-bytes must be between 1 and 262144.")
        if args.max_lines is not None and args.max_lines > 2000:
            raise ValueError("--max-lines must be between 1 and 2000.")
        return _project_get(client, args, "file-preview", path=args.rel_path, worktree=args.worktree,
                            max_bytes=args.max_bytes, max_lines=args.max_lines)
    if args.limit is not None and args.limit > 500:
        raise ValueError("--limit must be between 1 and 500.")
    return _project_get(client, args, "files", path=args.path, worktree=args.worktree,
                        include_hidden=1 if args.hidden else None, limit=args.limit)


def _read_json_input(path: Path | None):
    if path is None:
        raw = getattr(sys.stdin, "buffer", sys.stdin).read(_MAX_JSON_INPUT + 1)
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
    else:
        with path.open("rb") as stream:
            raw = stream.read(_MAX_JSON_INPUT + 1)
    if len(raw) > _MAX_JSON_INPUT:
        raise ValueError("JSON input exceeds 256 KiB.")

    def finite_number(text):
        value = float(text)
        if not math.isfinite(value):
            raise ValueError
        return value

    try:
        return json.loads(raw.decode("utf-8"), parse_float=finite_number, parse_constant=finite_number)
    except (ValueError, RecursionError):
        raise ValueError("Expected valid UTF-8 JSON input.") from None


def _cloud_batch(client: Client, args: argparse.Namespace) -> dict:
    if args.action == "status":
        return client.request("cloud-batch/status")
    if not getattr(args, "group", None):
        raise ValueError("Specify --group for cloud-batch run.")
    if not 0 < args.budget_usd <= 1:
        raise ValueError("--budget-usd must be positive and at most 1.")
    if not 0 < args.max_gb <= 100:
        raise ValueError("--max-gb must be positive and at most 100.")
    if not 1 <= args.workers <= 8:
        raise ValueError("--workers must be between 1 and 8.")

    # A manifest supplies tasks only. It cannot opt into spending or raise caps.
    manifest = _read_json_input(args.manifest)
    tasks = manifest.get("tasks") if isinstance(manifest, dict) else manifest
    if not isinstance(tasks, list) or not 1 <= len(tasks) <= 32:
        raise ValueError("Expected a manifest with 1 to 32 tasks.")
    for task in tasks:
        if not isinstance(task, dict) or not isinstance(task.get("prompt"), str) or not task["prompt"].strip():
            raise ValueError("Each task must be an object with a non-empty prompt.")
    return client.request(f"groups/{args.group}/cloud-batch", {
        "schema": 1, "provider": "cloud", "tasks": tasks, "bucket": args.bucket,
        "dry_run": not args.live, "total_budget_usd": args.budget_usd,
        "max_gb": args.max_gb, "workers": args.workers, "post_board": args.post_board,
        "publish_snapshot": args.publish_snapshot, "snapshot_name": args.snapshot_name,
    }, timeout=150)


def _hub_publish(args: argparse.Namespace, token: str) -> dict:
    payload = _read_json_input(args.input)
    if not isinstance(payload, dict):
        raise ValueError("Expected a snapshot object.")
    # Free-form summaries may contain assignments even under innocuous keys.
    clean = _safe_readout(payload, token)
    path = sibling("orbit_hub").write_snapshot_atomic(args.snapshot_dir, args.name, clean)
    return {"ok": True, "name": args.name, "path": str(path), "bytes": path.stat().st_size}


def run(client: Client, args: argparse.Namespace) -> dict:
    session = getattr(args, "session", None)
    group = getattr(args, "group", None)
    if args.command == "status":
        if args.project and group is None:
            result = client.request(f"sessions?project_id={args.project}")
        else:
            group = group or _env_id("ORBIT_GROUP_ID")
            if not group:
                result = client.request("sessions")
            else:
                result = client.request(f"groups/{group}")
                if args.project and result["group"]["project_id"] != args.project:
                    raise ValueError("Group belongs to another project.")
        return _attach_runtime(client, result) if args.runtime else result
    if args.command == "spawn":
        return _spawn(client, args, group or _env_id("ORBIT_GROUP_ID"))
    if args.command == "tail":
        destination = _one(args.session_id, session) or _env_id("ORBIT_SESSION_ID")
        if not destination:
            raise ValueError("Specify a session ID for tail.")
        if not 1 <= args.lines <= 500:
            raise ValueError("--lines must be between 1 and 500.")
        raw = 1 if args.raw else 0
        return client.request(f"sessions/{destination}/tail?lines={args.lines}&raw={raw}")
    if args.command == "kill":
        destination = _one(args.session_id, session) or _env_id("ORBIT_SESSION_ID")
        if not destination:
            raise ValueError("Specify a session ID for kill.")
        return client.request(f"sessions/{destination}/kill", {"signal": args.signal})
    if args.command == "wait":
        group = group or _env_id("ORBIT_GROUP_ID")
        if not group and session:
            group = client.request(f"sessions/{session}")["session"]["group_id"]
        if not group:
            raise ValueError("Specify --group or set ORBIT_GROUP_ID.")
        return _wait_for_events(client, group, args)
    if args.command == "forgejo":
        return client.request("forgejo/summary?refresh=1" if args.refresh else "forgejo/summary")
    if args.command == "lan":
        return client.request("lan-viewer/summary?refresh=1" if args.refresh else "lan-viewer/summary")
    if args.command == "cloud-batch":
        return _cloud_batch(client, args)
    if args.command == "snapshot":
        group = group or _env_id("ORBIT_GROUP_ID")
        if not group and session:
            group = client.request(f"sessions/{session}")["session"]["group_id"]
        if not group:
            raise ValueError("Specify --group or set ORBIT_GROUP_ID.")
        if not 1 <= args.max_events <= 200:
            raise ValueError("--max-events must be between 1 and 200.")
        return client.request(f"groups/{group}/snapshot?max_events={args.max_events}")
    if args.command == "restart":
        destination = _one(args.session_id, session) or _env_id("ORBIT_SESSION_ID")
        if not destination:
            raise ValueError("Specify a session ID for restart.")
        return client.request(f"sessions/{destination}/restart", {"resume": not args.no_resume})
    if args.command == "health":
        group = group or _env_id("ORBIT_GROUP_ID")
        if not group and session:
            group = client.request(f"sessions/{session}")["session"]["group_id"]
        if not group:
            raise ValueError("Specify --group or set ORBIT_GROUP_ID.")
        return client.request(f"groups/{group}/health")
    if args.command == "digest":
        group = group or _env_id("ORBIT_GROUP_ID")
        if not group and session:
            group = client.request(f"sessions/{session}")["session"]["group_id"]
        if not group:
            raise ValueError("Specify --group or set ORBIT_GROUP_ID.")
        if args.since_id < 0:
            raise ValueError("--since-id must be non-negative.")
        if not 1 <= args.limit <= 200:
            raise ValueError("--limit must be between 1 and 200.")
        events = _group_events(client, group)["events"]
        text = groups.sibling("orbit_batch").format_handoff_digest(
            events, since_id=args.since_id, max_items=args.limit
        )
        return {"group_id": group, "since_id": args.since_id, "digest": text}
    if args.command == "doctor":
        return client.request("doctor?network=1" if args.network else "doctor")
    if args.command == "settings":
        return _settings(client, args)
    if args.command == "git-remotes":
        return _project_get(client, args, "git-remotes", remote=args.remote, branch=args.branch)
    if args.command == "files":
        return _files(client, args)
    if args.command == "worktrees":
        return _project_get(client, args, "worktrees")
    if args.command == "prune":
        project_id = _project_id(client, args)
        return client.request(f"projects/{project_id}/worktrees/prune", {"dry_run": not args.apply})
    if args.command == "search":
        if not 1 <= args.limit <= 200:
            raise ValueError("--limit must be between 1 and 200.")
        params = [("q", args.query), ("limit", str(args.limit))]
        if args.project:
            params.append(("project_id", str(args.project)))
        if group:
            params.append(("group_id", str(group)))
        if args.kinds:
            params.append(("kinds", args.kinds))
        query = urllib.parse.urlencode(params)
        return client.request(f"search?{query}")
    if args.command == "log":
        destination = _one(args.session_id, session) or _env_id("ORBIT_SESSION_ID")
        if not destination:
            raise ValueError("Specify a session ID for log.")
        if not 1 <= args.lines <= 2000:
            raise ValueError("--lines must be between 1 and 2000.")
        return client.request(f"sessions/{destination}/log?lines={args.lines}")
    if args.command == "timeline":
        group = group or _env_id("ORBIT_GROUP_ID")
        if not group and session:
            group = client.request(f"sessions/{session}")["session"]["group_id"]
        if not group:
            raise ValueError("Specify --group or set ORBIT_GROUP_ID.")
        if not 1 <= args.limit <= 500:
            raise ValueError("--limit must be between 1 and 500.")
        return client.request(f"groups/{group}/timeline?limit={args.limit}")
    if args.command == "export":
        params = [
            ("include_events", "0" if args.no_events else "1"),
            ("include_sessions", "0" if args.no_sessions else "1"),
            ("include_conversations", "1" if args.include_conversations else "0"),
            ("include_host_paths", "1" if args.include_host_paths else "0"),
        ]
        bundle = client.request("export?" + urllib.parse.urlencode(params))
        if args.out:
            written = groups.sibling("orbit_portable").write_bundle_file(args.out, bundle)
            return {"exported": True, "path": str(written), "schema": bundle.get("schema", 1)}
        return bundle
    if args.command == "import":
        target_file = _one(args.bundle_file, args.bundle_path)
        if not target_file:
            raise ValueError("Specify a bundle file path (positional or --file).")
        remaps = []
        for entry in args.remap:
            old, sep, new = entry.partition("=")
            if not sep or not old or not new:
                raise ValueError("Each --remap must use OLD=NEW format.")
            remaps.append([old, new])
        bundle = groups.sibling("orbit_portable").read_bundle_file(target_file)
        return client.request("import", {
            "bundle": bundle, "mode": args.mode, "remaps": remaps, "dry_run": not args.apply,
        })
    if args.command == "remotes":
        rem = groups.sibling("orbit_remotes")
        if args.action == "list":
            return client.request("remotes")
        if args.action == "remove":
            if not args.name:
                raise ValueError("Specify --name for remotes remove.")
            client.request(f"remotes/{urllib.parse.quote(args.name, safe='')}", method="DELETE")
            return {"removed": args.name}
        if args.action == "tunnel":
            if not args.name:
                raise ValueError("Specify --name for remotes tunnel.")
            profile = rem.resolve_profile(args.name)
            return {"name": profile["name"], "command": rem.format_ssh_tunnel_command(profile)}
        if not args.name or not args.remote_url:
            raise ValueError("Specify --name and --remote-url for remotes add.")
        profile = {
            "name": args.name, "url": args.remote_url, "ssh_host": args.ssh_host,
            "remote_port": args.remote_port, "local_port": args.local_port,
            "use_mullvad_exclude": args.mullvad_exclude, "notes": args.notes,
        }
        return client.request("remotes", profile)
    if args.command == "shared":
        if args.start:
            return client.request("shared-servers/start", {"harness": args.start})
        return client.request("shared-servers")
    if args.command == "fleet":
        return client.request("fleet?refresh=1" if args.refresh else "fleet")
    if args.command == "capabilities":
        return client.request("capabilities")
    if args.command == "context":
        return _context(client, args, group or _env_id("ORBIT_GROUP_ID"))
    if args.command == "summary":
        session = _one(args.session_id, session)
        if session and group:
            raise ValueError("Choose --session or --group for summary.")
        if not session:
            group = group or _env_id("ORBIT_GROUP_ID")
            if group:
                return _group_events(client, group)
            session = _env_id("ORBIT_SESSION_ID")
        if not session:
            raise ValueError("Specify a session or group for summary.")
        return client.request(f"sessions/{session}")

    if args.command == "send":
        destination = _one(args.session_id, session)
        if bool(destination) == bool(args.target):
            raise ValueError("Specify exactly one destination, --session or --target.")
        prompt = groups.harnesses.validate_prompt(_one(args.text, args.prompt))
        if destination:
            return client.request(f"sessions/{destination}/input",
                                  {"text": prompt, "submit": not args.no_submit})
        session = args.sender_session

    session = session or _env_id("ORBIT_SESSION_ID")
    group = group or _env_id("ORBIT_GROUP_ID")
    if not group and session:
        # A running PTY may have been attached after env injection.
        group = client.request(f"sessions/{session}")["session"]["group_id"]
    if not group:
        raise ValueError("Specify --group or set ORBIT_GROUP_ID.")
    if args.command == "send":
        return client.request(f"groups/{group}/dispatch", {
            "target": args.target, "prompt": prompt, "submit": not args.no_submit,
            "kind": "dispatch", "sender_session_id": session,
        })

    path = f"groups/{group}/events"
    message = _one(args.message, args.post)
    if args.after_id is not None:
        if args.after_id < 0 or message is not None:
            raise ValueError("--after-id requires a non-negative ID and a board read.")
        path += f"?after_id={args.after_id}"
    if message is not None:
        return client.request(path, {"kind": args.kind, "summary": message, "session_id": session})
    return client.request(path)


def _safe_readout(data: dict | str, token: str) -> dict | str:
    """Protect both output modes from credentials in free-form text and nested data."""
    batch = sibling("orbit_batch")

    def clean(value, key=""):
        if key != "forgejo_token_path" and re.search(
                r"token|password|secret|authorization|(?:api|private)[_ -]?key|cookie|mnemonic|seed", key, re.I):
            return "[redacted]"
        if isinstance(value, dict):
            return {k: clean(v, k) for k, v in value.items()}
        if isinstance(value, list):
            return [clean(item) for item in value]
        if not isinstance(value, str):
            return value
        # Strip terminal escapes first: a color code can hide a word boundary.
        if "\x1b" in value:
            value = batch.strip_ansi(value)
        if token:
            value = value.replace(token, "[redacted]")
        if key in ("fetch_url", "push_url"):
            value = sibling("orbit_forgejo").sanitize_remote_url(value)
        if key in ("sha", "head_sha", "remote_sha"):
            return value
        value = re.sub(r"(://)[^/\s@]+@", r"\1[redacted]@", value)
        if re.search(r"""(?:api|private)[_ -]?key["']?\s*[:=]|-----BEGIN [^-]*PRIVATE KEY""", value, re.I):
            return "[redacted]"
        value = re.sub(r"\b(?:Bearer\s+\S+|(?:gh[pousr]_|github_pat_|glpat-|sk-)[\w-]{10,}|AIza[\w-]{20,})",
                       "[redacted]", value, flags=re.IGNORECASE)
        return batch.redact_summary(value)

    return clean(data)


def _display_settings(data: dict) -> str:
    def value(item):
        if isinstance(item, list):
            return ", ".join(item) or "(none)"
        if isinstance(item, bool):
            return "yes" if item else "no"
        return item or "(unset)"

    lines = ["Effective settings"]
    for key in _SETTING_FIELDS:
        if key in data["effective"]:
            line = f"  {key} = {value(data['effective'][key])}"
            if key in data.get("overrides", []):
                line += f"  (environment override, saved = {value(data['settings'].get(key))})"
            lines.append(line)
    return "\n".join(lines)


def _display_git_remotes(data: dict) -> str:
    branch = data.get("current_branch", data.get("branch")) or "(detached)"
    head = data.get("short_sha") or data.get("head_sha") or "(unborn)"
    lines = [f"Project #{data['project_id']} Git  branch={branch}  HEAD={head}"]
    if data.get("remote") and not data.get("upstream"):
        lines.append(f"  target={data['remote']}/{data.get('branch') or '?'} (no local tracking ref)")
    lines.append(f"  upstream={data.get('upstream') or '(none)'}  "
                 f"ahead={data.get('ahead', 0)}  behind={data.get('behind', 0)}")
    lines.append(f"Remotes ({len(data['remotes'])})")
    for remote in data["remotes"]:
        fetch, push = remote.get("fetch_url"), remote.get("push_url")
        line = f"  {remote['name']}  {fetch or '-'}"
        if push and push != fetch:
            line += f"  push={push}"
        lines.append(line)
    commits = data["unpushed_commits"]
    lines.append(f"Unpushed commits ({len(commits)} shown)")
    for commit in commits:
        sha = commit.get("short_sha") or commit.get("sha", "")
        lines.append(f"  {sha}  {commit.get('subject', '')}".rstrip())
    return "\n".join(lines)


def _display_files(data: dict) -> str:
    scope = f"Project #{data['project_id']}"
    if data.get("worktree"):
        scope += f"  worktree={data['worktree']}"
    header = f"{scope}  {data['path'] or '.'}"
    if data.get("truncated"):
        header += "  [truncated]"
    if "entries" in data:
        count = len(data["entries"])
        lines = [f"{header}  ({count} {'entry' if count == 1 else 'entries'})"]
        for entry in data["entries"]:
            status = entry.get("git_status") or ""
            size = f"{entry['size']} B" if entry["kind"] == "file" else ""
            lines.append(f"  {status:2}  {entry['kind']:7}  {size:>10}  {entry['name']}")
        return "\n".join(lines)
    if data["binary"]:
        return f"{header}  ({data['size']} B, binary file)"
    content = (data["content"] or "").removesuffix("\n")
    unit = "line" if data["lines"] == 1 else "lines"
    return f"{header}  ({data['size']} B, {data['lines']} {unit})\n{content}"


def _display(data: dict) -> str:
    if "runner_configured" in data and "enabled" in data:
        ready = data["enabled"] and data["runner_configured"]
        limits = data.get("limits", {})
        return (
            f"Cloud batch ({'live runner ready' if ready else 'dry-run only'})  "
            f"runner={data.get('runner_name') or '(unset)'}  "
            f"snapshot_dir_configured={data.get('snapshot_dir_configured', False)}\n"
            f"  Limits  USD {limits.get('max_budget_usd', '?')}  {limits.get('max_gb', '?')} GB  "
            f"{limits.get('max_tasks', '?')} tasks  {limits.get('max_workers', '?')} workers"
        )
    if data.get("provider") == "cloud" or "board_summary" in data:
        usage = data.get("usage", {})
        lines = [
            f"Cloud batch ({data.get('state', '?')})  group={data.get('group_id', '?')}  "
            f"bucket={data.get('bucket', '?')}  tasks={data.get('task_count', '?')}  "
            f"snapshot_published={data.get('snapshot_published', False)}",
            f"  Estimated USD {usage.get('estimated_usd', '?')}  spent USD {usage.get('spent_usd', '?')}  "
            f"scanned {usage.get('scanned_gb', '?')} GB",
        ]
        if data.get("board_summary"):
            lines.append(data["board_summary"])
        return "\n".join(lines)
    if data.get("ok") and "path" in data and "bytes" in data and "name" in data:
        return f"Published {data['path']} ({data['bytes']} bytes)"
    if "effective" in data and "settings" in data:
        return _display_settings(data)
    if "remotes" in data and "unpushed_commits" in data:
        return _display_git_remotes(data)
    if "project_id" in data and "path" in data and ("entries" in data or "binary" in data):
        return _display_files(data)
    if "summary" in data and "harness" in data and "result" in data:
        res = data["result"]
        state = "running" if res.get("running") else res.get("status", "unknown")
        header = f"Started {data['harness']} shared server ({state})"
        err = f"  error: {res['error']}" if res.get("error") else ""
        return header + err + "\n" + _display(data["summary"])
    if "codex" in data and "agy" in data and "capacity" in data:
        cap = data["capacity"]
        lines = [
            f"Shared servers: codex={data['codex'].get('status', 'unknown')}  "
            f"agy={data['agy'].get('status', 'unknown')}",
            f"  capacity ({cap.get('mode', 'unknown')}): "
            f"{cap.get('active_workers', 0)}/{cap.get('recommended_max_workers', 0)} workers "
            f"({cap.get('per_worker_mb', 0)} MiB/worker, {cap.get('mem_available_mb')} MiB avail)",
        ]
        default_cfg = data.get("default_config") or {}
        if default_cfg.get("model") or default_cfg.get("model_reasoning_effort"):
            lines.append(
                f"  default config: model={default_cfg.get('model')} "
                f"effort={default_cfg.get('model_reasoning_effort')}"
            )
        for p in data.get("profiles", []):
            lines.append(f"  profile -p {p['name']}: model={p.get('model')} effort={p.get('model_reasoning_effort')}")
        for w in data.get("warnings", []):
            lines.append(f"  warning: {w}")
        return "\n".join(lines)
    if "daemons" in data and "totals" in data:
        totals = data["totals"]
        lines = [
            f"Fleet: {totals.get('daemons_online', 0)}/{totals.get('daemons_total', 0)} online  "
            f"active_sessions={totals.get('active_sessions', 0)}"
        ]
        for d in data["daemons"]:
            state = "online" if d.get("reachable") else "offline"
            ver = f" v{d['version']}" if d.get("version") else ""
            lines.append(
                f"  {d.get('name', '?')} [{state}]{ver} "
                f"active={d.get('active_sessions', 0)} {d.get('url', '')}".rstrip()
            )
        return "\n".join(lines)
    if "schema" in data and "target" in data and "commands" in data:
        return groups.sibling("orbit_agent_kit").format_context(data)
    if "launcher" in data and "skills" in data:
        return groups.sibling("orbit_agent_kit")._display(data)
    if "daemon_id" in data and "bundle_schema" in data and "features" in data:
        return (
            f"Capabilities {data.get('daemon_id', '')} v{data.get('version', '')} "
            f"({data.get('bind_mode', '')}, {data.get('role', '')})\n"
            f"  active_sessions={data.get('active_sessions', 0)}  "
            f"features={','.join(data.get('features', []))}"
        )
    if data.get("exported") and "path" in data:
        return f"Exported schema-{data.get('schema', 1)} bundle to {data['path']}"
    if "removed" in data and len(data) == 1:
        return f"Removed remote profile {data['removed']}"
    if "command" in data and "name" in data:
        return data["command"]
    if "profiles" in data and "current_host" in data:
        lines = [f"Current host: {data['current_host']}  ({len(data['profiles'])} remote profile(s))"]
        for p in data["profiles"]:
            ssh = f"  ssh={p['ssh_host']}" if p.get("ssh_host") else ""
            lines.append(f"  {p['name']}: {p['url']}{ssh}")
        return "\n".join(lines)
    if "counts" in data and "warnings" in data and "dry_run" in data:
        mode = "dry-run" if data["dry_run"] else "applied"
        lines = [f"Import ({data.get('mode', 'merge')}, {mode}): ok={data.get('ok', False)}"]
        for section, vals in data["counts"].items():
            lines.append(f"  {section}: {vals}")
        for w in data["warnings"]:
            lines.append(f"  warning: {w}")
        return "\n".join(lines)
    if "entries" in data and "event_counts_by_kind" in data and "group" in data:
        grp = data["group"]
        lines = [
            f"Timeline #{grp['id']} {grp['name']}  active={data.get('active_count', 0)}  "
            f"counts={data['event_counts_by_kind']}  handoffs={data.get('handoffs_by_session', {})}"
        ]
        for entry in data["entries"]:
            if entry.get("type") == "session_started":
                lines.append(f"  [start #{entry.get('session_id')}] {entry.get('harness')} {entry.get('role')} {entry.get('title', '')}".rstrip())
            else:
                author = f" #{entry['session_id']}" if entry.get("session_id") else ""
                lines.append(f"  [{entry.get('id')} {entry.get('kind')}{author}] {entry.get('summary', '')}")
        return "\n".join(lines)
    if "query" in data and "total" in data and "events" in data:
        lines = [f"Search {data['query']!r}: {data['total']} match(es)"]
        for p in data.get("projects", []):
            lines.append(f"  [project #{p['id']}] {p['name']} ({p['root_path']})")
        for g in data.get("groups", []):
            lines.append(f"  [group #{g['id']}] {g['name']} ({g['status']})")
        for s in data.get("sessions", []):
            lines.append(f"  [session #{s['id']}] {s['harness']} {s['state']} {s.get('title', '')}".rstrip())
        for e in data.get("events", []):
            lines.append(f"  [event #{e['id']} {e['kind']}] {e['summary']}")
        return "\n".join(lines)
    if "truncated" in data and "text" in data and "session_id" in data:
        return data["text"] or "No output."
    if "checks" in data and "summary" in data and "ok" in data:
        return groups.sibling("orbit_doctor").format_doctor_report(data)
    if "candidates" in data and "skipped_dirty" in data and "dry_run" in data:
        mode = "dry-run" if data["dry_run"] else "applied"
        lines = [
            f"Project #{data['project_id']} worktree prune ({mode}): "
            f"candidates={len(data['candidates'])} removed={len(data['removed'])} "
            f"skipped_dirty={len(data['skipped_dirty'])}"
        ]
        for path in data["removed"] or data["candidates"]:
            lines.append(f"  {'removed' if not data['dry_run'] else 'candidate'}: {path}")
        for path in data["skipped_dirty"]:
            lines.append(f"  skipped_dirty: {path}")
        return "\n".join(lines)
    if "digest" in data and "group_id" in data:
        return data["digest"]
    if "pending_workers" in data and "counts" in data and "group_id" in data:
        counts = data["counts"]
        lines = [
            f"Group #{data['group_id']} {data.get('group_name', '')} ({data.get('status', '')}) "
            f"total={counts.get('total', 0)} running={counts.get('running', 0)} "
            f"exited={counts.get('exited', 0)} error={counts.get('error', 0)}",
            f"  dispatch={data.get('last_dispatch_id', 0)} "
            f"handoffs={data.get('handoffs_since_dispatch', 0)} "
            f"pending={data.get('pending_workers', [])}",
        ]
        for member in data.get("sessions", []):
            marker = " [handoff]" if member.get("has_handoff_since_dispatch") else ""
            seq = f" seq={member['seq']}" if member.get("seq") is not None else ""
            lines.append(
                f"  #{member['session_id']} {member['role']} {member['harness']} "
                f"{member['state']}{seq}{marker}  {member.get('title', '')}".rstrip()
            )
        return "\n".join(lines)
    if "markdown" in data and "handoffs" in data:
        return data["markdown"].rstrip()
    if "base_url" in data and "hosts" in data and "venues" in data:
        state = "reachable" if data.get("reachable") else "unreachable"
        lines = [f"LAN viewer {data['base_url']} ({state})"]
        for host in data["hosts"]:
            lines.append(f"  host {host['name']}: {host.get('state', 'unknown')}")
        for venue in data["venues"]:
            lines.append(f"  venue {venue['name']}: {venue.get('state', 'unknown')}")
        return "\n".join(lines)
    if "replaced_session_id" in data and "session" in data:
        fb = " (cwd fallback)" if data.get("cwd_fallback") else ""
        return f"Restarted #{data['replaced_session_id']} -> #{data['session']['id']}{fb}"
    if "worktrees" in data and "project_id" in data:
        items = data["worktrees"]
        if not items:
            return f"Project #{data['project_id']}: no Orbit worktrees."
        lines = [f"Project #{data['project_id']} worktrees ({len(items)})"]
        for wt in items:
            flags = []
            if wt.get("ahead"):
                flags.append(f"+{wt['ahead']}")
            if wt.get("behind"):
                flags.append(f"-{wt['behind']}")
            flags.append("dirty" if wt.get("dirty") else "clean")
            if wt.get("orphaned"):
                flags.append("orphaned")
            sid = f" #{wt['session_id']}({wt.get('session_state')})" if wt.get("session_id") else ""
            lines.append(f"  {wt.get('branch') or wt['short_sha']}  {wt['name']}  [{' '.join(flags)}]{sid}")
        return "\n".join(lines)
    if "base_url" in data and "repos" in data:
        if not data.get("configured"):
            return f"Forgejo {data['base_url']}: not configured."
        state = "reachable" if data.get("reachable") else "unreachable"
        lines = [f"Forgejo {data['base_url']} ({state})"]
        for repo in data["repos"]:
            head = repo.get("head") or {}
            sha = head.get("short_sha", "-")
            prs = len(repo.get("open_prs", ()))
            lines.append(f"  {repo['repo']}  ci={repo.get('ci_state', 'unknown')}  head={sha}  prs={prs}")
        return "\n".join(lines)
    if "text" in data and "session_id" in data:
        return data["text"] or "No output."
    if "matched" in data and "timed_out" in data:
        status = "timed out" if data["timed_out"] else "matched"
        lines = [f"Group #{data['group_id']} {status} ({len(data['matched'])} event(s), last_id={data['last_id']})"]
        for event in data["matched"]:
            author = f" #{event['session_id']}" if event.get("session_id") else ""
            lines.append(f"[{event['id']} {event['kind']}{author}] {event['summary']}")
        return "\n".join(lines)
    lines = []
    if "group" in data:
        group = data["group"]
        lines.append(f"Group #{group['id']} {group['name']} ({group['status']})")
    sessions = [data["session"]] if "session" in data else data.get("sessions", [])
    for session in sessions:
        lines.append(f"#{session['id']} {session['harness']} {session['role']} "
                     f"{session['state']}  {session['title']}".rstrip())
        if session.get("worktree_path"):
            lines.append(f"  {session['worktree_path']}")
        runtime = session.get("runtime")
        if isinstance(runtime, dict):
            lines.append(
                f"  pid={runtime.get('pid')} seq={runtime.get('seq')} "
                f"size={runtime.get('cols')}x{runtime.get('rows')}"
            )
    if data.get("runtime"):
        lines.extend(f"  {key} = {value}" for key, value in data["runtime"].items())
    if "bytes_written" in data:
        lines.append(f"#{data['session_id']} wrote {data['bytes_written']} bytes")
    elif "state" in data and "session_id" in data:
        lines.append(f"#{data['session_id']} {data['state']}")
    for result in data.get("results", []):
        lines.append(f"#{result['session_id']} {result['status']} {result.get('error', '')}".rstrip())
    events = [data["event"]] if "event" in data else data.get("events", [])
    for event in events:
        author = f" #{event['session_id']}" if event.get("session_id") else ""
        lines.append(f"[{event['id']} {event['kind']}{author}] {event['summary']}")
    return "\n".join(lines) or "No entries."


def _context(client: Client, args: argparse.Namespace, group_id: int | None) -> dict:
    kit = groups.sibling("orbit_agent_kit")
    profile = getattr(args, "profile", None)
    try:
        remotes = groups.sibling("orbit_remotes").load_profiles()
    except (OSError, ValueError):
        remotes = []
    capabilities = shared = group = None
    reachable = True
    error = None
    try:
        capabilities = client.request("capabilities")
    except (OSError, RuntimeError, ValueError, LookupError, TypeError, http.client.HTTPException) as exc:
        reachable = False
        error = str(exc)
    if reachable:
        try:
            shared = client.request("shared-servers")
        except (OSError, RuntimeError, ValueError, LookupError, TypeError, http.client.HTTPException):
            shared = None
        if group_id is not None:
            try:
                group = client.request(f"groups/{group_id}")
            except (OSError, RuntimeError, ValueError, LookupError, TypeError, http.client.HTTPException):
                group = None
    return kit.build_context(
        url=client.url, profile=profile, env=os.environ,
        capabilities=capabilities, shared=shared, group=group,
        remotes=remotes, reachable=reachable, error=error,
    )


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "install-kit":
        kit = groups.sibling("orbit_agent_kit")
        options = dict(
            bin_dir=args.bin_dir, skill_dirs=args.skill_dir,
            agents_md_paths=[] if args.no_agents_md else args.agents_md,
        )
        try:
            if args.status:
                data = kit.verify_agent_kit(**options)
            else:
                data = kit.install_agent_kit(
                    **options, update_agents_md=not args.no_agents_md, dry_run=args.dry_run,
                )
        except (OSError, ValueError) as exc:
            print(f"orbit-ctl: {exc}", file=sys.stderr)
            return 1
        if getattr(args, "json", False):
            print(json.dumps(data, ensure_ascii=False))
        else:
            print(_display(data))
        return int(not data.get("ok", True))
    token = getattr(args, "token", os.environ.get("ORBIT_TOKEN", ""))
    protect_output = args.command in ("settings", "git-remotes", "files", "cloud-batch", "hub-publish")
    try:
        if args.command == "hub-publish":
            data = _hub_publish(args, token)
        else:
            url = getattr(args, "url", None)
            if url is None and getattr(args, "profile", None):
                url = groups.sibling("orbit_remotes").resolve_profile(args.profile)["url"]
            url = url or os.environ.get("ORBIT_DAEMON_URL", DEFAULT_URL)
            data = run(Client(url, token), args)
        if protect_output:
            data = _safe_readout(data, token)
        if getattr(args, "json", False):
            print(json.dumps(data, ensure_ascii=False))
        else:
            output = _display(data)
            if protect_output:
                output = sibling("orbit_batch").strip_ansi(output)
            if getattr(args, "lines", None):
                lines = output.splitlines()
                output = "\n".join(lines[-args.lines:] if "events" in data else lines[:args.lines])
            print(output)
        if "timed_out" in data:
            return int(bool(data["timed_out"]))
        if args.command == "cloud-batch":
            return int(data.get("state") == "error" or any(
                isinstance(r, dict) and r.get("state") == "error" for r in data.get("results", [])
            ))
        return int(any(r["status"] == "error" for r in data.get("results", [])))
    except (OSError, RuntimeError, ValueError, LookupError, TypeError, http.client.HTTPException) as exc:
        message = str(exc)
        if protect_output:
            message = _safe_readout(message, token)
        elif token:
            message = message.replace(token, "[redacted]")
        print(f"orbit-ctl: {message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
