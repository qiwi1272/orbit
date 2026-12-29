"""Offline browser tests using only temporary projects and local Git checkouts."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from orbit_lib import orbit_files as files
from orbit_lib.orbit_groups import WorktreeManager


class ProjectCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "project"
        self.root.mkdir()
        self.outside = self.root.parent / "outside"
        self.outside.mkdir()

    def write(self, name, text="example\n"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path


class ScopeTests(ProjectCase):
    readers = (files.resolve_scoped_path, files.list_directory, files.read_file_preview)

    def test_root_and_normalized_relative_paths(self):
        target = self.write("source files/sub/hello world")
        self.assertEqual(files.resolve_scoped_root(str(self.root)), self.root)
        for rel in ("", ".", "./"):
            self.assertEqual(files.resolve_scoped_path(self.root, rel), self.root)
        self.assertEqual(files.resolve_scoped_path(
            self.root, "./source files//sub/./hello world"), target)
        with self.assertRaises(FileNotFoundError):
            files.resolve_scoped_path(self.root, "missing")

    def test_reject_bad_roots_including_symlinked_ancestors(self):
        alias = self.root.parent / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        child = self.write("dir/file")
        for root in ("", "relative", None, str(self.root) + "\0", self.root / "missing",
                     child, self.root / "dir" / "..", alias, alias / "dir"):
            with self.subTest(root=root), self.assertRaises(ValueError):
                files.resolve_scoped_root(root)
            with self.subTest(root=root), self.assertRaises(ValueError):
                files.list_directory(root)

    def test_reject_traversal_and_git_metadata_in_every_reader(self):
        self.write("dir/.git/config")
        self.write(".git/config")
        for path in (str(self.outside), "//absolute", "C:/absolute", "..", "./../outside", "dir/../dir",
                     "dir/../../outside", "dir\0/file", r"..\outside", ".git", "./.git/config",
                     "dir//.git/config", None, 1):
            for reader in self.readers:
                with self.subTest(path=path, reader=reader.__name__), self.assertRaises(ValueError):
                    reader(self.root, path)
        with self.assertRaises(ValueError):
            files.resolve_scoped_root(self.root / ".git")

    def test_never_follow_links_even_within_project(self):
        local = self.write("dir/file")
        (self.outside / "file").write_text("outside")
        for name, target in (("internal", local), ("external", self.outside / "file"),
                             ("alias", local.parent), ("escape", self.outside),
                             ("broken", self.outside / "absent"), ("loop", self.root / "loop")):
            (self.root / name).symlink_to(target)
        for path in ("internal", "external", "alias", "alias/file", "escape", "escape/file",
                     "broken", "loop"):
            for reader in self.readers:
                with self.subTest(path=path, reader=reader.__name__), self.assertRaises(ValueError):
                    reader(self.root, path)

    def test_parent_swap_during_preview_uses_pinned_directory(self):
        target = self.write("dir/file", "inside")
        (self.outside / "file").write_text("outside")
        real_open = os.open

        def swap(name, flags, *, dir_fd=None):
            if name == "file":
                target.parent.rename(self.root / "original")
                target.parent.symlink_to(self.outside)
            return real_open(name, flags, dir_fd=dir_fd)

        with patch.object(os, "open", side_effect=swap):
            result = files.read_file_preview(self.root, "dir/file")
        self.assertTrue(target.parent.is_symlink())
        self.assertEqual(result["content"], "inside")

    def test_leaf_swap_rechecks_type_and_never_blocks(self):
        real_open = os.open
        for kind in ("symlink", "fifo"):
            target = self.write(kind)

            def swap(name, flags, *, dir_fd=None):
                if name == kind:
                    self.assertEqual(flags & os.O_ACCMODE, os.O_RDONLY)
                    self.assertTrue(flags & os.O_NOFOLLOW)
                    self.assertTrue(flags & os.O_NONBLOCK)
                    target.unlink()
                    if kind == "fifo":
                        os.mkfifo(target)
                    else:
                        target.symlink_to(self.write("other"))
                return real_open(name, flags, dir_fd=dir_fd)

            with self.subTest(kind=kind), patch.object(os, "open", side_effect=swap):
                with self.assertRaises(ValueError):
                    files.read_file_preview(self.root, kind)
                self.assertTrue(target.is_symlink() if kind == "symlink" else target.is_fifo())


class DirectoryTests(ProjectCase):
    def test_sorted_metadata_including_links_but_no_special_files(self):
        target = self.write("src/b.txt", "abc")
        self.write("src/Alpha")
        self.write("src/z-dir/child")
        self.write("src/.hidden")
        link = self.root / "src" / "link"
        link.symlink_to(self.outside)
        os.mkfifo(self.root / "src" / "pipe")
        result = files.list_directory(str(self.root), "./src//.")
        self.assertEqual(result["root"], str(self.root))
        self.assertEqual(result["path"], "src")
        self.assertFalse(result["truncated"])
        rows = result["entries"]
        self.assertEqual([(r["name"], r["kind"]) for r in rows], [
            ("z-dir", "dir"), ("Alpha", "file"), ("b.txt", "file"), ("link", "symlink"),
        ])
        self.assertEqual(rows[2], {"name": "b.txt", "path": "src/b.txt", "kind": "file",
                                   "size": 3, "mtime": target.stat().st_mtime, "git_status": None})
        self.assertEqual(rows[-1]["size"], link.lstat().st_size)

    def test_hidden_entries_are_opt_in_and_git_contents_remain_inaccessible(self):
        self.write(".git/config")
        self.write(".hidden")
        self.write("visible")
        result = files.list_directory(self.root)
        self.assertEqual(result["path"], "")
        self.assertEqual([r["name"] for r in result["entries"]], ["visible"])
        rows = files.list_directory(self.root, include_hidden=True)["entries"]
        self.assertEqual([r["name"] for r in rows], [".git", ".hidden", "visible"])
        with self.assertRaises(ValueError):
            files.list_directory(self.root, ".git", include_hidden=True)

    def test_limit_applies_after_sorting_and_filtering(self):
        self.assertEqual(files.list_directory(self.root, limit=0), {
            "root": str(self.root), "path": "", "entries": [], "truncated": False,
        })
        self.write(".hidden")
        for i in reversed(range(200)):
            self.write(f"{i:03}")
        self.assertFalse(files.list_directory(self.root)["truncated"])
        (self.root / "z").mkdir()
        result = files.list_directory(self.root)
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["entries"]), 200)
        self.assertEqual(result["entries"][-1]["name"], "198")
        self.assertEqual(files.list_directory(self.root, limit=1)["entries"][0]["name"], "z")
        self.assertTrue(files.list_directory(self.root, limit=0)["truncated"])

    def test_invalid_options(self):
        self.write("file")
        (self.root / "pic.gif").write_bytes(b"GIF89a")
        for bad in (True, -1, 1.5, "1", None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                files.list_directory(self.root, limit=bad)
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                files.read_file_image(self.root, "pic.gif", max_bytes=bad)
            for key in ("max_bytes", "max_lines"):
                with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                    files.read_file_preview(self.root, "file", **{key: bad})
        with self.assertRaises(ValueError):
            files.list_directory(self.root, include_hidden=1)
        with self.assertRaises(ValueError):
            files.read_file_preview(self.root, "file", redact=0)


class PreviewTests(ProjectCase):
    def test_sensitive_basenames_blocked_even_without_redaction(self):
        for name in (".env", ".env.local", ".env.production.example", "server.pem", "test.key",
                     "test.p12", "test.pfx", "test.token", "id_rsa", "id_ed25519",
                     "credentials.json", "gcp-sa.json", "google.env", ".git-credentials",
                     ".ENV.DEV", "CREDENTIALS.JSON", "PRIVATE.KEY"):
            rel = f"sub/{name}"
            self.write(rel)
            with self.subTest(name=name), self.assertRaisesRegex(
                PermissionError, r"^Sensitive file preview blocked\.$"
            ):
                files.read_file_preview(self.root, rel, redact=False)
            with self.subTest(name=name), self.assertRaises(PermissionError):
                files.read_file_image(self.root, rel)
        for name in (".environment", "id_rsa.pub", "key.txt", "a.token.example"):
            self.write(name)
            self.assertEqual(files.read_file_preview(self.root, name)["content"], "example\n")

    def test_redaction_and_explicit_opt_out(self):
        text = ('service_token=sample\nPassword: "two words"\n'
                'Authorization: Bearer sample\nkeep=ok\n')
        self.write("sub/notes", text)
        result = files.read_file_preview(str(self.root), "./sub//notes")
        self.assertEqual(result, {
            "path": "sub/notes", "binary": False, "image": False,
            "size": len(text), "truncated": False,
            "lines": 4, "content": "service_token=[redacted]\nPassword: [redacted]\n"
                                    "Authorization: [redacted]\nkeep=ok\n",
        })
        raw = files.read_file_preview(self.root, "sub/notes", redact=False)
        self.assertEqual(raw["content"], text)
        self.assertEqual((self.root / "sub/notes").read_text(), text)

    def test_cutoff_during_quoted_escape_does_not_expose_the_second_word(self):
        prefix = 'password="first second\\'
        self.write("notes", prefix + '"rest"\n')
        result = files.read_file_preview(self.root, "notes", max_bytes=len(prefix))
        self.assertEqual(result["content"], "password=[redacted]")
        self.assertTrue(result["truncated"])
        self.write("notes", "keep this space and slash \\")
        result = files.read_file_preview(self.root, "notes")
        self.assertEqual(result["content"], "keep this space and slash \\")

    def test_binary_empty_and_nonregular(self):
        self.write("empty", "")
        self.assertEqual(files.read_file_preview(self.root, "empty"), {
            "path": "empty", "size": 0, "lines": 0, "truncated": False,
            "binary": False, "image": False, "content": "",
        })
        (self.root / "binary").write_bytes(b"text\n\0data")
        self.assertEqual(files.read_file_preview(self.root, "binary", max_lines=1), {
            "path": "binary", "size": 10, "lines": 0, "truncated": False,
            "binary": True, "image": False, "content": None,
        })
        os.mkfifo(self.root / "pipe")
        for path in ("", "pipe"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                files.read_file_preview(self.root, path)

    def test_default_byte_and_line_limits_and_exact_boundaries(self):
        self.write("large", "x" * 65537)
        result = files.read_file_preview(self.root, "large")
        self.assertEqual(result["content"], "x" * 65536)
        self.assertEqual(result["size"], 65537)
        self.assertTrue(result["truncated"])
        self.write("lines", "line\n" * 401)
        result = files.read_file_preview(self.root, "lines")
        self.assertEqual((result["lines"], result["content"]), (400, "line\n" * 400))
        self.assertTrue(result["truncated"])
        self.write("short", "a\r\n\nb")
        for size, count, expected in ((5, 3, "a\r\n\nb"), (5, 2, "a\r\n\n"),
                                      (1, 3, "a"), (0, 3, ""), (5, 0, "")):
            with self.subTest(size=size, count=count):
                result = files.read_file_preview(
                    self.root, "short", max_bytes=size, max_lines=count)
                self.assertEqual(result["content"], expected)
                self.assertEqual(result["lines"], len(expected.splitlines()))
                self.assertEqual(result["truncated"], len(expected) < 5)

    def test_byte_boundary_preserves_utf8_and_bounds_expanding_replacements(self):
        self.write("text", "a🪐b")
        for cap in (2, 3, 4):
            result = files.read_file_preview(self.root, "text", max_bytes=cap)
            self.assertEqual(result["content"], "a")
            self.assertTrue(result["truncated"])
        (self.root / "text").write_bytes(b"a\xffb")
        self.assertEqual(files.read_file_preview(self.root, "text")["content"], "a\ufffdb")
        self.write("text", "password=example")
        result = files.read_file_preview(self.root, "text", max_bytes=12)
        self.assertTrue(result["truncated"])
        self.assertNotIn("exa", result["content"])
        self.assertLessEqual(len(result["content"].encode()), 12)

    def test_isolated_module_load_and_preview(self):
        self.write("sample", "token=sample")
        code = """
import runpy, sys
before = sys.path[:]
browser = runpy.run_path(sys.argv[1])
assert browser['read_file_preview'](sys.argv[2], 'sample')['content'] == 'token=[redacted]'
assert sys.path == before
"""
        subprocess.run([sys.executable, "-I", "-B", "-c", code, files.__file__, str(self.root)],
                       check=True, cwd=self.outside, timeout=5)


class ImageTests(ProjectCase):
    png = b"\x89PNG\r\n\x1a\n"

    def test_matching_raster_headers_and_normalized_raw_response(self):
        (self.root / "images").mkdir()
        for name, header, media_type in (
            ("pic.png", self.png, "image/png"),
            ("pic.PNG", self.png, "image/png"),
            ("pic.jpg", b"\xff\xd8\xff\xe0", "image/jpeg"),
            ("pic.jpeg", b"\xff\xd8\xff\xe1", "image/jpeg"),
            ("pic.webp", b"RIFF\x08\x00\x00\x00WEBP", "image/webp"),
            ("old.gif", b"GIF87a", "image/gif"),
            ("pic.gif", b"GIF89a", "image/gif"),
        ):
            with self.subTest(name=name):
                data = header + b"\x00\x01\x02\xff"
                (self.root / "images" / name).write_bytes(data)
                rel = f"./images//{name}"
                self.assertEqual(files.read_file_image(str(self.root), rel), {
                    "path": f"images/{name}", "size": len(data), "media_type": media_type,
                    "data": data,
                })
                self.assertIs(files.read_file_preview(self.root, rel)["image"], True)

    def test_header_check_does_not_expand_preview_content(self):
        (self.root / "pic.webp").write_bytes(b"RIFF\x04\x00\x00\x00WEBP")
        self.assertEqual(files.read_file_preview(self.root, "pic.webp", max_bytes=1), {
            "path": "pic.webp", "size": 12, "binary": False, "image": True,
            "content": "R", "lines": 1, "truncated": True,
        })

    def test_disallowed_suffixes_even_with_valid_magic(self):
        for name in ("pic.svg", "pic.html", "pic.pdf", "pic.txt", "pic.png.bin", "pic"):
            with self.subTest(name=name):
                (self.root / name).write_bytes(self.png)
                self.assertIs(files.read_file_preview(self.root, name)["image"], False)
                with self.assertRaises(ValueError):
                    files.read_file_image(self.root, name)

    def test_spoofed_truncated_and_mismatched_headers(self):
        for name, data in (
            ("pic.png", b"<svg/>"), ("pic.png", self.png[:-1]), ("pic.png", b""),
            ("pic.jpg", self.png), ("pic.jpeg", b"\xff\xd8\x00"),
            ("pic.webp", b"RIFF1234WAVE"), ("pic.webp", b"FAKE1234WEBP"),
            ("pic.gif", b"GIF88a"), ("pic.gif", b" GIF89a"),
        ):
            with self.subTest(name=name, data=data):
                (self.root / name).write_bytes(data)
                self.assertIs(files.read_file_preview(self.root, name)["image"], False)
                with self.assertRaisesRegex(ValueError, r"^Unsupported or invalid image file\.$"):
                    files.read_file_image(self.root, name)

    def test_image_size_limit_is_inclusive(self):
        self.assertEqual(files.MAX_IMAGE_BYTES, 8 * 1024 * 1024)
        path = self.root / "pic.png"
        path.write_bytes(self.png)
        self.assertEqual(files.read_file_image(self.root, path.name, max_bytes=8)["data"], self.png)
        with self.assertRaises(ValueError):
            files.read_file_image(self.root, path.name, max_bytes=7)
        with path.open("r+b") as stream:
            stream.truncate(files.MAX_IMAGE_BYTES)
            self.assertIs(files.read_file_preview(self.root, path.name)["image"], True)
            self.assertEqual(len(files.read_file_image(self.root, path.name)["data"]),
                             files.MAX_IMAGE_BYTES)
            stream.truncate(files.MAX_IMAGE_BYTES + 1)
        self.assertIs(files.read_file_preview(self.root, path.name)["image"], False)
        with self.assertRaises(ValueError):
            files.read_file_image(self.root, path.name)
        with self.assertRaises(ValueError):
            files.read_file_image(self.root, path.name, max_bytes=files.MAX_IMAGE_BYTES + 1)

    def test_image_growing_past_limit_during_read_is_rejected(self):
        path = self.root / "pic.png"
        path.write_bytes(self.png)
        real_read = os.read

        def grow(fd, count):
            self.assertEqual(count, len(self.png) + 1)
            with path.open("ab") as stream:
                stream.write(b"extra")
            return real_read(fd, count)

        with patch.object(os, "read", side_effect=grow), self.assertRaises(ValueError):
            files.read_file_image(self.root, path.name, max_bytes=len(self.png))

    def test_image_handles_short_reads(self):
        path = self.root / "pic.png"
        path.write_bytes(self.png)
        real_read = os.read
        calls = []

        def short_read(fd, count):
            calls.append(count)
            return real_read(fd, min(count, 4))

        with patch.object(os, "read", side_effect=short_read):
            result = files.read_file_image(self.root, path.name)
        self.assertEqual(result["data"], self.png)
        self.assertEqual(result["size"], len(self.png))
        self.assertGreater(len(calls), 1)

    def test_sensitive_names_links_and_out_of_scope_paths(self):
        target = self.root / "pic.png"
        target.write_bytes(self.png)
        (self.root / "link.png").symlink_to(target)
        (self.root / "alias").symlink_to(self.root)
        (self.root / "dir.png").mkdir()
        for reader in (files.read_file_image, files.read_file_preview):
            for name in (".ENV.local.png", ".env_backup.png"):
                (self.root / name).write_bytes(self.png)
                with self.subTest(reader=reader.__name__, name=name), self.assertRaises(PermissionError):
                    reader(self.root, name)
            for path in ("link.png", "alias/pic.png", "dir.png", str(target), "../pic.png",
                         ".git/pic.png"):
                with self.subTest(reader=reader.__name__, path=path), self.assertRaises(ValueError):
                    reader(self.root, path)

    def test_changed_regular_file_rejected_at_open(self):
        path = self.root / "pic.png"
        replacement = self.root / "other.png"
        path.write_bytes(self.png + b"a")
        replacement.write_bytes(self.png + b"b")
        real_open = os.open

        def swap(name, flags, *, dir_fd=None):
            if name == path.name:
                self.assertTrue(flags & os.O_NOFOLLOW)
                replacement.replace(path)
            return real_open(name, flags, dir_fd=dir_fd)

        with patch.object(os, "open", side_effect=swap), self.assertRaises(ValueError):
            files.read_file_image(self.root, path.name)
        self.assertFalse(replacement.exists())


@unittest.skipUnless(shutil.which("git"), "requires local Git")
class GitTests(ProjectCase):
    def setUp(self):
        super().setUp()
        self.manager = WorktreeManager()
        self.git = self.manager._git
        self.git(self.root, "init", "-q")
        self.write(".gitignore", ".orbit-worktrees/\nignored\n")
        self.write("tracked")
        self.write("clean")
        self.write("nested/file")
        self.git(self.root, "add", ".")
        self.git(self.root, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "-qm", "Initial")

    def statuses(self, path=""):
        rows = files.list_directory(self.root, path)["entries"]
        return {r["name"]: r["git_status"] for r in rows}

    def test_local_status_isolated_literal_and_read_only(self):
        self.write("tracked", "edited\n")
        self.write("ignored")
        self.write("nested/file", "edited\n")
        self.write("nested/new\nline")
        self.write(":(exclude)tracked")
        self.write("staged")
        self.git(self.root, "add", "staged")
        self.write("staged", "edited again\n")
        index = self.root / ".git" / "index"
        before = index.read_bytes(), index.stat().st_mtime_ns
        os.utime(self.root / "clean", (1, 1))
        with patch.dict(os.environ, GIT_DIR=str(self.outside), GIT_WORK_TREE=str(self.outside),
                        GIT_INDEX_FILE=str(self.outside / "index")), \
                patch.object(subprocess, "run", wraps=subprocess.run) as run:
            self.assertEqual(self.statuses(), {
                "clean": None, "tracked": "M", "nested": "M", "staged": "AM",
                "ignored": None, ":(exclude)tracked": "??",
            })
            self.assertEqual(self.statuses("nested"), {"file": "M", "new\nline": "??"})
        for call in run.call_args_list:
            self.assertIs(call.kwargs["shell"], False)
            self.assertIn("core.hooksPath=" + os.devnull, call.args[0])
            self.assertIn("core.fsmonitor=false", call.args[0])
            self.assertEqual(call.kwargs["env"]["GIT_OPTIONAL_LOCKS"], "0")
            self.assertNotIn("GIT_DIR", call.kwargs["env"])
        self.assertEqual((index.read_bytes(), index.stat().st_mtime_ns), before)
        self.assertEqual(list(self.outside.iterdir()), [])

    def test_status_failure_or_external_filters_do_not_prevent_listing(self):
        self.write("tracked", "edited")
        for error in (FileNotFoundError(), subprocess.TimeoutExpired("git", 3)):
            with patch.object(subprocess, "run", side_effect=error):
                self.assertIsNone(self.statuses()["tracked"])
        self.git(self.root, "config", "filter.sample.clean", "cat")
        self.assertIsNone(self.statuses()["tracked"])
        with patch.object(subprocess, "run", side_effect=AssertionError("parent Git lookup")):
            files.list_directory(self.root / "nested")

    def test_directory_marker_handles_nul_separated_rename_pairs(self):
        self.git(self.root, "mv", "nested/file", "nested/new name")
        self.write("tracked", "changed")
        status = self.statuses()
        self.assertEqual(status["nested"], "R")
        self.assertEqual(status["tracked"], "M")

    def test_registered_checkout_uses_its_own_files_and_status(self):
        checkout = Path(self.manager.create_worktree(self.root, "worker"))
        self.assertEqual(files.resolve_scoped_root(self.root, worktree="worker"), checkout)
        (checkout / "tracked").write_text("worker change")
        self.assertEqual(files.read_file_preview(checkout, "tracked")["content"], "worker change")
        rows = files.list_directory(checkout)["entries"]
        self.assertEqual(next(r for r in rows if r["name"] == "tracked")["git_status"], "M")
        self.assertIsNone(self.statuses()["tracked"])
        with self.assertRaises(ValueError):
            files.read_file_preview(checkout, "../../tracked")

    def test_reject_unregistered_alias_nested_and_foreign_checkouts(self):
        checkout = Path(self.manager.create_worktree(self.root, "worker"))
        base = checkout.parent
        (base / "alias").symlink_to(checkout)
        (base / "plain").mkdir()
        (base / "fake").mkdir()
        (base / "fake" / ".git").write_bytes((checkout / ".git").read_bytes())
        self.git(self.root, "worktree", "add", "-q", "--detach", str(base / "sub/child"), "HEAD")
        for name in ("", ".", "..", "worker/", "sub/child", "sub/../worker", str(checkout),
                     "plain", "fake", "alias", "missing", "worker\0", 1):
            with self.subTest(name=name), self.assertRaises(ValueError):
                files.resolve_scoped_root(self.root, worktree=name)
        self.git(self.outside, "clone", "-q", "--local", str(self.root), "other")
        foreign = Path(self.manager.create_worktree(self.outside / "other", "foreign"))
        (checkout / ".git").write_bytes((foreign / ".git").read_bytes())
        with self.assertRaises(ValueError):
            files.resolve_scoped_root(self.root, worktree="worker")
        (checkout / ".git").write_text("invalid git metadata\n")
        with self.assertRaises(ValueError):
            files.resolve_scoped_root(self.root, worktree="worker")


if __name__ == "__main__":
    unittest.main()
