"""The release zip: what is in it, and installing, upgrading and removing flightbox from it."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import unittest
import zipfile
from pathlib import Path

from helpers import Case

ROOT = Path(__file__).resolve().parent.parent
# The interpreter that install.py uses. `status` only knows hooks that name the one it runs with, and
# in a virtual environment or on macOS `sys.executable` can be another path.
PYTHON = os.path.abspath(getattr(sys, "_base_executable", None) or sys.executable)
sys.path.insert(0, str(ROOT / "scripts"))

import build_release  # noqa: E402


class ReleaseTests(Case):
    def unpack(self, version: str) -> Path:
        """Build the zip, with the script CI uses where that can run, and unpack it."""
        out = self.root / "out"
        name = f"flightbox-{version}"
        if os.name != "nt" and shutil.which("zip"):
            pack = [".github/scripts/pack-release.sh", "flightbox", version, str(out)]
            subprocess.run(["bash", *pack], cwd=ROOT, check=True, capture_output=True)
        else:
            build_release.build(version, self.root / "stage" / name)
            shutil.make_archive(str(out / name), "zip", self.root / "stage", name)
        with zipfile.ZipFile(out / f"{name}.zip") as archive:
            files = {item.removeprefix(f"{name}/") for item in archive.namelist() if not item.endswith("/")}
            archive.extractall(self.root / "unpacked")
        shipped = {f"app/{path.relative_to(ROOT / 'src').as_posix()}" for path in (ROOT / "src").rglob("*.py")}
        self.assertEqual(files, shipped | {"LICENSE", "README.txt", "install.py"})
        return self.root / "unpacked" / name

    def run_python(self, *args: str) -> str:
        env = {k: v for k, v in os.environ.items() if k != "XDG_DATA_HOME"}
        env["LOCALAPPDATA"] = str(self.root / "local")
        done = subprocess.run(
            [PYTHON, *args],
            env=env, cwd=self.root, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
        )  # fmt: skip
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done.stdout

    def test_install_upgrade_uninstall_from_the_zip(self) -> None:
        app = self.root / "installed"
        settings = self.claude / "settings.json"
        for version in ("0.1.0", "0.2.0"):
            folder = self.unpack(version)
            self.assertIn(version, (folder / "README.txt").read_text(encoding="utf-8"))
            self.run_python(str(folder / "install.py"), "--yes", "--app-dir", str(app))
            shutil.rmtree(folder)  # the installed copy must not need it
            self.assertIn(f"FlightBox {version}", self.run_python("-I", str(app / "flightbox_run.py"), "--version"))
            self.assertIn("Claude Code: installed", self.run_python("-I", str(app / "flightbox_run.py"), "status"))
            if version == "0.1.0":
                self.run_python("-I", str(app / "flightbox_run.py"), "on")
                self.run_python("-I", str(app / "flightbox_run.py"), "mark", "before the upgrade")
        self.assertIn("before the upgrade", self.run_python("-I", str(app / "flightbox_run.py"), "search", "upgrade"))

        folder = self.unpack("0.3.0")
        self.run_python(str(folder / "install.py"), "--uninstall", "--yes", "--app-dir", str(app))
        self.assertFalse(app.exists())
        self.assertNotIn("flightbox", settings.read_text(encoding="utf-8"))
        self.assertTrue((self.home / "segments").is_dir())

    def test_only_expected_files_can_be_released(self) -> None:
        good = set(build_release.REQUIRED)
        self.assertEqual(build_release.problems(good), [])
        for bad in ("private_docs/security.md", "app/tests/test_x.py", "app/flightbox/x.so", "app/x.py", ".git/config"):
            self.assertEqual(build_release.problems(good | {bad}), [f"not on the expected list: {bad}"])
        self.assertEqual(build_release.problems(good - {"LICENSE"}), ["missing: LICENSE"])

    def test_an_unexpected_file_stops_the_build(self) -> None:
        root = self.root / "clone"
        for name in ("src", "scripts"):
            shutil.copytree(ROOT / name, root / name, ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(ROOT / "LICENSE", root / "LICENSE")
        build_release.build("1.2.3", self.root / "good", root)
        (root / "src" / "flightbox" / "notes.md").write_text("x", encoding="utf-8")
        with self.assertRaisesRegex(build_release.BuildError, "notes.md"):
            build_release.build("1.2.3", self.root / "bad", root)
        with self.assertRaisesRegex(build_release.BuildError, "not a version"):
            build_release.build("../1", self.root / "other", root)


if __name__ == "__main__":
    unittest.main()
