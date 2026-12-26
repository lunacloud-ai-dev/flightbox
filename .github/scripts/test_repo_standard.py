"""Tests for the template-only tools: repo_standard.py and init_repo.py."""

from __future__ import annotations

import contextlib
import copy
import io
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import check_structure
import init_repo
import repo_standard

ROOT = Path(__file__).resolve().parents[2]


class RulesetTests(unittest.TestCase):
    def test_the_standard_matches_itself(self) -> None:
        self.assertEqual(repo_standard.ruleset_differences(repo_standard.RULESET), [])

    def test_defaults_added_by_github_are_not_drift(self) -> None:
        live = copy.deepcopy(repo_standard.RULESET)
        live["rules"][2]["parameters"]["required_reviewers"] = []
        self.assertEqual(repo_standard.ruleset_differences(live), [])

    def test_missing_check_and_bypass_are_drift(self) -> None:
        live = copy.deepcopy(repo_standard.RULESET)
        live["rules"].pop()
        live["bypass_actors"] = [{"actor_type": "OrganizationAdmin"}]
        found = repo_standard.ruleset_differences(live)
        self.assertIn("rule missing: required_status_checks", found)
        self.assertEqual(len(found), 2)

    def test_pull_requests_are_required_even_without_validate(self) -> None:
        reduced = repo_standard.ruleset_for(has_validate=False)
        types = [rule["type"] for rule in reduced["rules"]]
        self.assertIn("pull_request", types)
        self.assertNotIn("required_status_checks", types)
        self.assertEqual(reduced["bypass_actors"], [])
        self.assertEqual(repo_standard.ruleset_differences(reduced, reduced), [])
        missing = ["rule missing: required_status_checks"]
        self.assertEqual(repo_standard.ruleset_differences(reduced), missing)
        self.assertIs(repo_standard.ruleset_for(has_validate=True), repo_standard.RULESET)


class SecretProtectionTests(unittest.TestCase):
    def test_paid_product_is_never_started_on_a_private_repo(self) -> None:
        off = {"secret_scanning": {"status": "disabled"}}
        on = {"secret_scanning": {"status": "enabled"}}
        self.assertTrue(repo_standard.has_secret_protection(True, off))
        self.assertFalse(repo_standard.has_secret_protection(False, off))
        self.assertFalse(repo_standard.has_secret_protection(False, {}))
        self.assertTrue(repo_standard.has_secret_protection(False, on))


class BlobTests(unittest.TestCase):
    def test_both_git_hash_formats(self) -> None:
        empty_sha1 = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
        empty_sha256 = "473a0f4c3be8a93681a267e3b1e9a7dcda1185436fe141f7749120a303721813"
        for expected in (empty_sha1, empty_sha256):
            self.assertEqual(repo_standard.blob_sha(b"", expected), expected)


REPO = "lunacloud-ai-dev/x"
FILES = [".github/a", "docs/index.html", "private_docs/adr/0001-a.md", "scripts/check.sh"]


class InitTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "r"
        shutil.copytree(ROOT, self.root, ignore=shutil.ignore_patterns(".git"))

    def check(self, *extra: str) -> list[str]:
        return check_structure.check(self.root, [*FILES, *extra], REPO)

    def test_code_needs_checks_but_prompts_do_not(self) -> None:
        self.assertTrue(any("not initialised" in p for p in self.check()))
        init_repo.init(self.root, REPO, "Does x")
        prompts = ["prompts/review.md", "prompts/review.txt"]
        self.assertEqual(self.check(*prompts), [])
        found = check_structure.warnings(self.root, [*FILES, *prompts], "true")
        self.assertTrue(any("runs no checks" in w for w in found))
        self.assertEqual(len(self.check("src/app.py")), 1)
        self.assertEqual(len(self.check("scripts/tool.sh")), 1)
        (self.root / "scripts/check.sh").write_text("exit 0\n", encoding="utf-8")
        self.assertEqual(self.check("src/app.py"), [])
        self.assertIn("MIT License", (self.root / "LICENSE").read_text(encoding="utf-8"))
        self.assertIn("## Uninstall", (self.root / "README.md").read_text(encoding="utf-8"))

    def test_only_the_first_push_may_be_uninitialised(self) -> None:
        def run(event: str, number: str) -> int:
            env = {
                "GITHUB_REPOSITORY": REPO,
                "GITHUB_EVENT_NAME": event,
                "GITHUB_RUN_NUMBER": number,
            }
            with (
                mock.patch.dict("os.environ", env),
                mock.patch.object(check_structure, "tracked_files", return_value=FILES),
                contextlib.redirect_stdout(io.StringIO()) as out,
            ):
                code = check_structure.main(["check_structure.py", str(self.root)])
            self.assertIn("not initialised", out.getvalue())
            return code

        self.assertEqual(run("push", "1"), 0)
        self.assertEqual(run("push", "2"), 1)
        self.assertEqual(run("pull_request", "1"), 1)
        (self.root / "LICENSE").unlink()
        self.assertEqual(run("push", "1"), 1)  # other problems still fail the first run

    def test_folder_rules(self) -> None:
        init_repo.init(self.root, REPO, "Does x")
        (self.root / "scripts/check.sh").write_text("exit 0\n", encoding="utf-8")
        self.assertEqual(len(self.check("logo/a.png")), 1)
        self.assertEqual(len(self.check("docs/PLAN.md")), 1)
        self.assertEqual(self.check("docs/whats-new.md"), [])

    def test_private_docs_warning_only_in_public_repos(self) -> None:
        text = "anyone can read private_docs/"
        public = check_structure.warnings(self.root, FILES, "false")
        self.assertTrue(any(text in w for w in public))
        private = check_structure.warnings(self.root, FILES, "true")
        self.assertFalse(any(text in w for w in private))

    def test_another_license(self) -> None:
        with self.assertRaises(SystemExit):
            init_repo.init(self.root, REPO, "Does x", "Apache-2.0")
        init_repo.init(self.root, REPO, "Does x", "Apache-2.0", "Apache text")
        self.assertEqual((self.root / "LICENSE").read_text(encoding="utf-8"), "Apache text")
        self.assertIn("Apache--2.0-green", (self.root / "README.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
