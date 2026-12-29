#!/usr/bin/env python3
"""Seed, serve or capture screenshots of a disposable Atlas workspace. Requires Git."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import ExitStack
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time


def sibling(name):
    """Load the checkout's daemon even when invoked outside the repo with -I."""
    path = Path(__file__).resolve().parents[1] / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


orbitd = sibling("orbitd")
store = orbitd.store
WorktreeManager = orbitd.sibling("orbit_groups").WorktreeManager

TRAILS = """\
def nearby(trails, limit=10):
    return [name for name, km in trails if km < limit]
"""
TESTS = """\
import unittest

from trails import nearby


class TrailSearch(unittest.TestCase):
    def test_custom_limit(self):
        trails = [("Willow Creek", 3.8), ("Blue Lake", 6.2)]
        self.assertEqual(nearby(trails, limit=5), ["Willow Creek"])
"""
BOUNDARY_TEST = """
    def test_exact_limit(self):
        trails = [("Juniper Ridge", 10), ("Pine Pass", 10.1)]
        self.assertEqual(nearby(trails), ["Juniper Ridge"])
"""


def _init_repo(root: Path) -> None:
    # WorktreeManager strips inherited Git config, hooks and environment.
    git = WorktreeManager._git
    git(root, "init", "--template=", "-b", "main")
    git(root, "config", "user.name", "Atlas")
    git(root, "config", "user.email", "atlas@example.invalid")
    (root / ".gitignore").write_text(".orbit-worktrees/\n__pycache__/\n", encoding="utf-8")
    (root / "trails.py").write_text(TRAILS, encoding="utf-8")
    git(root, "add", ".gitignore", "trails.py")
    git(root, "commit", "-m", "Filter nearby trails by distance")
    (root / "test_trails.py").write_text(TESTS, encoding="utf-8")
    git(root, "add", "test_trails.py")
    git(root, "commit", "-m", "Cover custom search distances")


def seed_demo_workspace(base_dir: str | Path) -> dict:
    """Create a private directory and real registered checkouts. Return JSON-ready metadata."""
    base = Path(base_dir).resolve()
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    root = base / "atlas"
    db_path = base / ".orbit-agy" / "accounts.sqlite3"
    manager = WorktreeManager()
    with ExitStack() as rollback:
        # Never reuse an existing repo, database directory or symlink.
        for directory in (root, db_path.parent):
            directory.mkdir(mode=0o700)
            rollback.callback(shutil.rmtree, directory)
        _init_repo(root)
        start = int(time.time()) - 240
        with store.open_directory(db_path) as db:
            pid = store.create_project(db, "Atlas", str(root), default_harness="shell",
                                       notes="Find nearby trails by distance.", created_at=start)["id"]
            gid = store.create_group(db, pid, "Trail search", use_worktrees=True, created_at=start)["id"]
            lead = store.create_session(db, pid, group_id=gid, role="coordinator", harness="shell",
                                        title="Coordinator", state="exited", created_at=start)["id"]
            store.update_group(db, gid, coordinator_session_id=lead)
            workers, paths = [], []
            for title, filename, contents in (
                ("Field notes", "trails.py", TRAILS.replace("km < limit", "km <= limit")),
                ("Map tiles", "test_trails.py", TESTS + BOUNDARY_TEST),
            ):
                sid = store.create_session(db, pid, group_id=gid, role="worker", harness="shell",
                                           title=title, state="exited", created_at=start)["id"]
                path = manager.create_worktree(root, sid)
                (Path(path) / filename).write_text(contents, encoding="utf-8")
                store.update_session(db, sid, cwd=path, worktree_path=path)
                workers.append(sid)
                paths.append(path)

            events = (
                (lead, "dispatch", "Include trails exactly 10 km away and test the boundary."),
                (workers[0], "handoff", "Changed trails.py to include the distance limit."),
                (workers[1], "handoff", "Added a regression test for 10 km and 10.1 km."),
                (lead, "summary", "Juniper Ridge is back in range. Both changes are ready for review."),
            )
            for index, (author, kind, message) in enumerate(events, 1):
                store.add_group_event(db, gid, kind, message, session_id=author,
                                      created_at=start + 60 * index)
        rollback.pop_all()
    return {"db_path": str(db_path), "project_path": str(root), "project_id": pid,
            "group_id": gid, "session_ids": [lead, *workers], "worktree_paths": paths}


class DemoReplay:
    """Read-only terminal snapshots for orbitd. No harnesses or PTYs are started."""

    def __init__(self, demo):
        git = WorktreeManager._git
        root = Path(demo["project_path"])
        lead, field, tiles = demo["session_ids"]
        prompt = "\x1b[1;36matlas\x1b[0m \x1b[32m›\x1b[0m "
        self.output = {
            lead: (
                prompt + "git log --oneline -2\n"
                + git(root, "log", "--color=always", "--oneline", "-2")
                + "\n" + prompt + "git branch --list\n"
                + git(root, "branch", "--color=always", "--list")
                + "\n\x1b[1;36mATLAS   /   Trail search\x1b[0m\n"
                "Review the 10 km search radius\n\n"
                "  Willow Creek       3.8 km\n"
                "  Blue Lake          6.2 km\n"
                "  Juniper Ridge     10.0 km   \x1b[32minclude\x1b[0m\n"
                "  Pine Pass         10.1 km   outside radius\n"
            )
        }
        for sid, path in zip((field, tiles), demo["worktree_paths"]):
            self.output[sid] = prompt + "git diff\n" + git(Path(path), "diff", "--color=always")

    def snapshot(self, session_id):
        data = self.output[session_id].replace("\n", "\r\n").encode()
        return {"session_id": session_id, "pid": None, "state": "exited", "exit_code": 0,
                "cols": 80, "rows": 24, "seq": 1, "buffer": data}


class DemoDaemon(orbitd.OrbitDaemon):
    """Expose the seeded catalog and its files only, never host services or mutations."""

    ENDPOINTS = {"/api/health", "/api/auth/me", "/api/accounts", "/api/search"}
    RESOURCES = (orbitd.RESOURCE, orbitd.WORKTREE, orbitd.PROJECT_GIT, orbitd.PROJECT_FILES)

    def __init__(self, demo, port):
        super().__init__(host="127.0.0.1", port=port, db_path=demo["db_path"], backend=DemoReplay(demo))

    async def _route(self, request, peer):
        path = request.path
        if request.method != "GET":
            raise PermissionError("The Atlas demo is read-only.")
        if (path.startswith("/api/") and path not in self.ENDPOINTS
                and not any(pattern.fullmatch(path) for pattern in self.RESOURCES)):
            raise LookupError("Host services are unavailable in the Atlas demo.")
        response = await super()._route(request, peer)
        if path == "/api/health":
            response.data["harnesses"] = {}
        return response


# Exercise the actual Workspace controls. Headless Firefox takes its screenshot
# at page load, so a hidden image holds that event until the UI is ready.
CAPTURE_JS = b"""
(async () => {
  const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
  async function until(find) {
    while (!find()) await wait(40);
    return find();
  }
  await until(() => document.querySelector(".board li b") &&
    document.querySelectorAll(".screen .xterm, .screen pre").length === 3);
  if (location.hash === "#worktrees") {
    const buttons = document.querySelectorAll("#context button");
    Array.from(buttons).find(b => b.textContent === "Repo" || b.textContent === "Worktrees").click();
    const inspect = await until(() => document.querySelector(".panel-worktree button[aria-expanded]"));
    inspect.click();
    const patch = await until(() => document.querySelector(".panel-worktree details"));
    patch.open = true;
  }
  await document.fonts.ready;
  await wait(200);
  await fetch("/capture-ready");
})();
"""


class CaptureDaemon(DemoDaemon):
    async def _route(self, request, peer):
        if request.method != "GET":
            return await super()._route(request, peer)
        if request.path == "/capture.js":
            return orbitd.Response(200, CAPTURE_JS, media_type="text/javascript")
        if request.path == "/capture-ready":
            self.ready.set()
            return orbitd.Response(204)
        if request.path == "/capture-wait":
            await asyncio.wait_for(self.ready.wait(), 15)
            return orbitd.Response(204)
        response = await super()._route(request, peer)
        if request.path == "/" and response.status == 200:
            assets = b'<img hidden alt="" src="/capture-wait"><script src="/capture.js"></script>'
            html = response.data.replace(b"</body>", assets + b"</body>")
            return orbitd.Response(200, html, media_type=response.media_type)
        return response


BROWSERS = ("firefox", "chromium", "chromium-browser", "google-chrome")
SHOTS = {"workspace": "1920,1120", "worktrees": "1500,1024"}


def _browser_command(browser, profile, output, size, url):
    if Path(browser).name == "firefox":
        return [browser, "--headless", "--no-remote", "--profile", str(profile),
                "--window-size", size, "--screenshot", str(output), url]
    return [browser, "--headless", "--no-first-run", "--disable-background-networking",
            "--no-default-browser-check", f"--user-data-dir={profile}",
            f"--window-size={size}", f"--screenshot={output}", url]


async def _take_shot(daemon, browser, home, view, size):
    profile = home / view
    profile.mkdir(mode=0o700)
    output = home / f"{view}.png"
    url = f"http://127.0.0.1:{daemon.port}/#{view}"
    argv = _browser_command(browser, profile, output, size, url)
    env = {"HOME": str(home), "PATH": os.environ.get("PATH", os.defpath), "LANG": "C.UTF-8"}
    daemon.ready.clear()
    await asyncio.to_thread(
        subprocess.run, argv, cwd=home, env=env, timeout=40, check=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    if not daemon.ready.is_set():
        raise RuntimeError("Workspace did not finish rendering.")
    with output.open("rb") as png:
        if png.read(8) != b"\x89PNG\r\n\x1a\n":
            raise RuntimeError("Browser did not produce a PNG.")


async def _capture(daemon, browsers, destination):
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    daemon.ready = asyncio.Event()
    await daemon.start()
    try:
        for browser in browsers:
            # Snap browsers have a private /tmp and cannot see hidden directories.
            name = Path(browser).name
            snap = Path("/snap/bin") / name.removesuffix("-browser")
            parent = Path.home() if snap.exists() else destination
            try:
                with tempfile.TemporaryDirectory(prefix="orbit-browser-", dir=parent) as tmp:
                    home = Path(tmp).resolve()
                    for view, size in SHOTS.items():
                        await _take_shot(daemon, browser, home, view, size)
                    # Publish only after both views rendered, even across filesystems.
                    with tempfile.TemporaryDirectory(dir=destination) as stage:
                        for view in SHOTS:
                            filename = f"{view}.png"
                            staged = Path(stage) / filename
                            shutil.copyfile(home / filename, staged)
                            staged.replace(destination / filename)
                            print(destination / filename)
                    return
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                print(f"Capture with {name} failed ({type(exc).__name__}).", file=sys.stderr)
        raise RuntimeError("Capture failed. Check that a supported browser can run headless "
                           "and write to the output directory.")
    finally:
        await daemon.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--seed-only", type=Path, metavar="DIR",
                       help="create atlas/ and .orbit-agy/ in DIR and print JSON metadata. "
                            "Use a new directory without spaces for Orbit worktrees")
    modes.add_argument("--capture", type=Path, metavar="DIR",
                       help="save workspace.png and worktrees.png in DIR using Firefox, Chromium or Chrome")
    parser.add_argument("--port", type=int, default=0, metavar="PORT",
                        help="serve a read-only demo on loopback until Ctrl+C (default 0 picks a free port)")
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("port must be between 0 and 65535")
    try:
        if args.seed_only:
            print(json.dumps(seed_demo_workspace(args.seed_only), indent=2))
            return 0
        if args.capture:
            browsers = [os.path.abspath(path) for name in BROWSERS if (path := shutil.which(name))]
            if not browsers:
                print("No supported browser found on PATH. Install Firefox, Chromium or Google Chrome "
                      "to capture PNGs, or use --port for a manual preview.", file=sys.stderr)
                return 1
        with tempfile.TemporaryDirectory(prefix="orbit-demo-", dir="/tmp") as tmp:
            demo = seed_demo_workspace(tmp)
            if args.capture:
                asyncio.run(_capture(CaptureDaemon(demo, args.port), browsers, args.capture))
            else:
                asyncio.run(orbitd.run(DemoDaemon(demo, args.port)))
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        print(f"Atlas demo failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
