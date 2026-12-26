"""Tests for init_repo.py."""

from __future__ import annotations

import contextlib
import datetime
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import init_repo


def _make_template(root: Path, is_template: bool = True) -> None:
    cfg = root / ".github" / "repo-standard.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps({"is_template": is_template}), encoding="utf-8")

    init_dir = root / ".github" / "init"
    (init_dir / "nested").mkdir(parents=True)
    (init_dir / "README.md").write_text(
        "# {{PROJECT_NAME}} ({{PROJECT_REPO}})\n{{PROJECT_DESCRIPTION}}\n{{PROJECT_LICENSE}} {{PROJECT_LICENSE_BADGE}}\n",
        encoding="utf-8",
    )
    (init_dir / "nested" / "note.html").write_text("<p>{{PROJECT_DESCRIPTION}}</p>\n", encoding="utf-8")

    (root / "docs").mkdir()
    (root / "docs" / "index.html").write_text("<title>{{PROJECT_NAME}}: {{PROJECT_DESCRIPTION}}</title>\n", encoding="utf-8")
    (root / "docs" / "logo.svg").write_text("<svg><title>{{PROJECT_DESCRIPTION}}</title></svg>\n", encoding="utf-8")

    (root / "LICENSE").write_text("MIT License\nCopyright (c) 2020 Example\n", encoding="utf-8")
    (root / ".github" / "standard").mkdir()
    (root / ".github" / "standard" / "spec.json").write_text("{}\n", encoding="utf-8")
    for rel in init_repo.TEMPLATE_ONLY:
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("template only\n", encoding="utf-8")


class InitRepoTests(unittest.TestCase):
    def test_init_mit_replaces_escapes_and_cleans_template_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_template(root)
            init_repo.init(root, "lunacloud-ai-dev/my-tool", "Tools & <Checks>")

            readme = (root / "README.md").read_text(encoding="utf-8")
            self.assertIn("# my-tool (lunacloud-ai-dev/my-tool)", readme)
            self.assertIn("Tools & <Checks>", readme)
            self.assertIn("MIT MIT", readme)

            self.assertIn("Tools &amp; &lt;Checks&gt;", (root / "nested" / "note.html").read_text(encoding="utf-8"))
            self.assertIn("Tools &amp; &lt;Checks&gt;", (root / "docs" / "index.html").read_text(encoding="utf-8"))
            self.assertIn("Tools &amp; &lt;Checks&gt;", (root / "docs" / "logo.svg").read_text(encoding="utf-8"))

            year = str(datetime.datetime.now(tz=datetime.UTC).year)
            self.assertIn(f"Copyright (c) {year} Example", (root / "LICENSE").read_text(encoding="utf-8"))
            self.assertFalse((root / ".github" / "init").exists())
            self.assertFalse((root / ".github" / "standard").exists())
            for rel in init_repo.TEMPLATE_ONLY:
                self.assertFalse((root / rel).exists(), rel)
            cfg = json.loads((root / ".github" / "repo-standard.json").read_text(encoding="utf-8"))
            self.assertFalse(cfg["is_template"])

    def test_init_custom_license_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_template(root)
            with self.assertRaisesRegex(SystemExit, "license-file"):
                init_repo.init(root, "lunacloud-ai-dev/my-tool", "Desc", license_name="Apache-2.0")

            init_repo.init(
                root,
                "lunacloud-ai-dev/my-tool",
                "Desc",
                license_name="Apache-2.0 Custom",
                license_text="Apache License text\n",
            )
            self.assertEqual((root / "LICENSE").read_text(encoding="utf-8"), "Apache License text\n")
            self.assertIn("Apache-2.0 Custom Apache--2.0_Custom", (root / "README.md").read_text(encoding="utf-8"))

            with self.assertRaisesRegex(SystemExit, "already initialised"):
                init_repo.init(root, "lunacloud-ai-dev/my-tool", "Desc")

    def test_main_cli_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            _make_template(root)
            license_file = Path(tmp) / "LICENSE.txt"
            license_file.write_text("BSD text\n", encoding="utf-8")

            with (
                mock.patch.object(init_repo, "ROOT", root),
                mock.patch.object(sys, "argv", ["init_repo.py", "--repo", "bad-name", "--description", "d"]),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    init_repo.main()
                self.assertEqual(ctx.exception.code, 2)

            with (
                mock.patch.object(init_repo, "ROOT", root),
                mock.patch.object(
                    sys,
                    "argv",
                    [
                        "init_repo.py",
                        "--repo",
                        "lunacloud-ai-dev/demo",
                        "--description",
                        "Demo tool",
                        "--license",
                        "BSD-3-Clause",
                        "--license-file",
                        str(license_file),
                    ],
                ),
                contextlib.redirect_stdout(io.StringIO()) as out,
            ):
                init_repo.main()
            self.assertIn("Initialised.", out.getvalue())
            self.assertEqual((root / "LICENSE").read_text(encoding="utf-8"), "BSD text\n")


if __name__ == "__main__":
    unittest.main()
