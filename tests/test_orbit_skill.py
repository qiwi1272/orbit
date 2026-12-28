"""Offline checks for the portable Orbit skill. Never run the examples."""
import argparse
from contextlib import redirect_stderr
import importlib.util
import io
from pathlib import Path
import re
import shlex
import unittest


ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "orbit"
ENTRY = SKILL / "SKILL.md"
ONBOARDING = {"context", "install-kit"}
CREDENTIAL = re.compile(
    r"token|secret|bearer|password|passwd|(?:api|private)[ _-]?key|authorization\s*:"
    r"|https?://[^/\s]+@|\b(?:sk-|gh[pousr]_|github_pat_)[\w-]{12,}"
    r"|[0-9a-f]{32,}|[a-z0-9_+/=-]{40,}", re.IGNORECASE,
)


def load_parser():
    spec = importlib.util.spec_from_file_location("orbit_ctl", ROOT / "orbit_ctl.py")
    orbit_ctl = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(orbit_ctl)
    return orbit_ctl.build_parser()


class OrbitSkillTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.skill = ENTRY.read_text(encoding="utf-8")
        cls.parser = load_parser()
        verbs = next(action for action in cls.parser._actions
                     if isinstance(action, argparse._SubParsersAction))
        # These two verbs land during coordinator integration. Use the real
        # subparser as soon as it exists, without executing any CLI handler.
        for name in ONBOARDING - verbs.choices.keys():
            verbs.add_parser(name, allow_abbrev=False)
        cls.commands = set(verbs.choices)

    def test_frontmatter(self):
        front = re.match(r"\A---\n(.*?)\n---\n", self.skill, re.DOTALL)
        self.assertIsNotNone(front)
        self.assertRegex(front[1], r"(?m)^name: orbit$")
        description = re.search(r"(?m)^description:[ \t]+(.+)$", front[1])
        self.assertIsNotNone(description)
        self.assertTrue(description[1].strip(" \t'\""))

    def test_line_budgets(self):
        self.assertLessEqual(len(self.skill.splitlines()), 180)
        body = self.skill.split("\n---\n", 1)[1]
        self.assertLessEqual(len(body.splitlines()), 160)

    def test_reference_links(self):
        links = re.findall(r"\]\((references/[^\s#)]+\.md)(?:#[^)]*)?\)", self.skill)
        self.assertIn("references/cli-reference.md", links)
        for link in links:
            with self.subTest(link=link):
                path = SKILL / link
                self.assertIn(SKILL / "references", path.resolve().parents)
                self.assertTrue(path.is_file())
                self.assertTrue(path.read_text(encoding="utf-8").strip())

    def test_no_credentials_in_skill_tree(self):
        for path in SKILL.rglob("*"):
            self.assertFalse(path.is_symlink())
            if path.is_file():
                # Never echo the content of a failing file.
                if CREDENTIAL.search(path.read_text(encoding="utf-8")):
                    self.fail(f"Possible credential in {path.relative_to(SKILL)}")

    def test_command_map_is_complete(self):
        documented = re.findall(r"^\| `orbit-ctl ([\w-]+)` \|", self.skill, re.MULTILINE)
        self.assertCountEqual(documented, self.commands)

    def test_inline_commands_and_shell_examples(self):
        for path in SKILL.rglob("*.md"):
            source = path.read_text(encoding="utf-8").replace("\\\n", " ")
            for number, line in enumerate(source.splitlines(), 1):
                # Match both inline code and shell examples, including commands
                # with global flags before the verb. Substitute numeric IDs only.
                for match in re.finditer(r"(^\s*|`)orbit-ctl[ \t]+([^`]+)", line):
                    with self.subTest(file=path.relative_to(SKILL), line=number):
                        argv = shlex.split(re.sub(r"\$(G|SID|SOURCE_G|E|N)\b", "1", match[2]))
                        if match[1] == "`" and len(argv) == 1:
                            # The command map lists verbs without required options.
                            self.assertIn(argv[0], self.commands)
                            continue
                        with redirect_stderr(io.StringIO()):
                            try:
                                args = self.parser.parse_args(argv)
                            except SystemExit:
                                self.fail("Invalid orbit-ctl example")
                        if args.command == "board" and args.kind == "handoff":
                            self.assertIsNotNone(args.group)
                            self.assertIsNotNone(args.session)
                            self.assertTrue(args.post)
                        if args.command == "spawn" and args.harness == "codex":
                            self.assertIsNone(args.effort)


if __name__ == "__main__":
    unittest.main()
