"""Hook settings, the install script and every command."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import unittest
from pathlib import Path

from helpers import Case

from flightbox import config, install

ROOT = Path(__file__).resolve().parent.parent


class HookSettingsTests(Case):
    def test_add_keeps_other_hooks_and_remove_restores(self) -> None:
        path = Path(install.settings_path("claude"))
        path.parent.mkdir(parents=True)
        before = {
            "model": "x",
            "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "mine"}]}]},
        }
        path.write_text(json.dumps(before), encoding="utf-8")
        self.assertIn("would add", self.ok("init", "--dry-run"))
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), before)

        self.ok("init")
        after = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(after["hooks"]["PreToolUse"][0], before["hooks"]["PreToolUse"][0])  # type: ignore[index]
        self.assertEqual(len(after["hooks"]["PreToolUse"]), 2)
        self.assertEqual(len(list(path.parent.glob("*.bak-*"))), 1)
        self.assertIn("already in place", self.ok("init"))
        self.assertEqual({install.hook_status()[h]["status"] for h in install.wanted_hosts()}, {"installed"})

        self.ok("uninstall")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), before)
        self.assertFalse(Path(install.settings_path("copilot")).exists())

    def test_hooks_of_an_old_folder_are_replaced_not_doubled(self) -> None:
        self.ok("init")
        for host in install.wanted_hosts():
            path = Path(install.settings_path(host))
            path.write_text(
                path.read_text(encoding="utf-8").replace("flightbox_run.py", "old/flightbox_run.py"), encoding="utf-8"
            )
        self.assertEqual({install.hook_status()[h]["status"] for h in install.wanted_hosts()}, {"not installed"})
        self.assertIn("no longer exists", self.cli("doctor")[1])
        self.ok("init")
        for host in install.wanted_hosts():
            text = Path(install.settings_path(host)).read_text(encoding="utf-8")
            self.assertNotIn("old/", text)

    def test_unreadable_settings_are_left_alone(self) -> None:
        path = Path(install.settings_path("claude"))
        path.parent.mkdir(parents=True)
        for text in ("{bad json", "[]", '{"hooks": []}', '{"hooks": {"PreToolUse": {}}}'):
            path.write_text(text, encoding="utf-8")
            code, _, err = self.cli("init", "--host", "claude")
            self.assertEqual(code, 1, text)
            self.assertIn(str(path), err)
            self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_purge_guards(self) -> None:
        for target in (Path.home(), self.root):
            os.environ["FLIGHTBOX_HOME"] = str(target)
            self.assertEqual(self.cli("uninstall", "--purge", "--yes")[0], 1)
            self.assertTrue(target.is_dir())
        os.environ["FLIGHTBOX_HOME"] = str(self.home)
        self.turn_on()
        self.assertEqual(self.cli("uninstall", "--purge")[0], 1, "without --yes and without an answer")
        self.assertTrue(self.home.exists())
        self.ok("uninstall", "--purge", "--yes")
        self.assertFalse(self.home.exists())

    @unittest.skipIf(os.name == "nt", "POSIX modes")
    def test_loose_modes_are_reported(self) -> None:
        self.turn_on()
        self.ok("init")
        self.home.chmod(0o755)
        Path(install.settings_path("claude")).chmod(0o666)
        found = "\n".join(install.mode_warnings())
        self.assertIn("could then run code as you", found)
        self.assertIn(f"{self.home} can be read by other accounts", found)

    @unittest.skipIf(os.name == "nt", "POSIX modes")
    def test_records_are_private(self) -> None:
        self.turn_on()
        self.add()
        self.ok("flights")
        for path in (self.home, *self.home.rglob("*")):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode) & 0o077, 0, path)


class CommandTests(Case):
    def test_every_command(self) -> None:
        self.ok("init")
        self.ok("on")
        self.assertIn("already on", self.ok("on"))
        self.send("claude", {"hook_event_name": "UserPromptSubmit", "session_id": "cli-1", "prompt": "build feature"})
        shown = {
            "status": "Recording: on",
            "doctor": "OK",
            "flights": "cli-1",
            "timeline last": "build feature",
            "show last": '"prompt": "build feature"',
            "search feature": "cli-1",
            "files": "No file hashes",
            "mark note --severity incident --tag inc-9": "Marked",
            "pin last --reason hold --tag inc-9": "Pinned",
            "unpin last": "Unpinned",
            f"anchor set --file {self.root}/a.jsonl": "Anchors go to",
            "anchor now": "Anchored",
            "anchor show": "a.jsonl",
            "verify": "verify: OK",
            f"bundle --last --mode proof-only -o {self.root}/b.zip": "Wrote",
            f"verify-bundle {self.root}/b.zip --anchor-file {self.root}/a.jsonl": "OK",
            f"disclose 2 -o {self.root}/d.json": "Wrote",
            f"verify-disclosure {self.root}/b.zip {self.root}/d.json": "OK",
            "report --last --days 7": "FlightBox evidence report",
            f"report --last --format html -o {self.root}/r.html": "Wrote",
            "config": '"enabled": true',
            "config preset minimal": "Saved",
            "config git-checkpoints off": "Saved",
            "config retention --max-mb 100 --max-days 30": "Saved",
            "config signing --off": "Signing: off",
            "prune": "Would delete 0",
            "reindex": "Indexed",
            "anchor clear": "Anchors are off",
            "off": "Recording is off",
        }
        for command, expected in shown.items():
            with self.subTest(command):
                self.assertIn(expected, self.ok(*command.split()))
        for command in ("status", "doctor", "flights", "timeline last", "show last", "search feature", "files", "verify",
                        "anchor --json show"):  # fmt: skip
            with self.subTest(command + " --json"):
                json.loads(self.ok(*command.split(), *(() if "--json" in command else ("--json",))))
        self.assertEqual(config.load_config()["retention_max_mb"], 100)

    def test_errors_are_short(self) -> None:
        for args in (
            ("timeline", "nope"),
            ("show", "99"),
            ("pin", "nope"),
            ("bundle", "--flight", "nope"),
            ("report",),
        ):
            code, _, err = self.cli(*args)
            self.assertEqual(code, 1, args)
            self.assertEqual(len(err.strip().splitlines()), 1, err)


@unittest.skipIf(os.name == "nt", "checks the POSIX command file")
class InstallScriptTests(Case):
    def script(self, *args: str, code: int = 0) -> str:
        env = {k: v for k, v in os.environ.items() if k not in ("FLIGHTBOX_HOME", "XDG_DATA_HOME")}
        done = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "install.py"), *args],
            env=env, cwd=self.root, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
        )  # fmt: skip
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return done.stdout + done.stderr

    def test_install_upgrade_uninstall(self) -> None:
        app = self.root / ".local" / "share" / "flightbox-app"
        command = self.root / ".local" / "bin" / "luna-app-flightbox"
        out = self.script()
        self.assertIn("Signing:   off", out)
        self.assertIn("Recording: off", out)
        self.assertNotIn(str(ROOT), (self.claude / "settings.json").read_text(encoding="utf-8"))

        done = subprocess.run([str(command), "status"], capture_output=True, text=True, check=True)
        self.assertIn("Claude Code: installed", done.stdout)

        (app / "flightbox" / "stale.py").write_text("", encoding="utf-8")
        self.assertIn("already in place", self.script("--yes"))
        self.assertFalse((app / "flightbox" / "stale.py").exists())
        self.assertEqual(list(app.parent.glob(".flightbox-*")), [])

        self.script("--uninstall")
        self.assertFalse(app.exists() or command.exists())
        self.assertNotIn("flightbox", (self.claude / "settings.json").read_text(encoding="utf-8"))

    def test_upgrade_from_the_old_command(self) -> None:
        self.script("--yes")
        new = self.root / ".local" / "bin" / "luna-app-flightbox"
        old = new.with_name("flightbox")
        new.rename(old)  # what version 0.1.x left behind: same file, old name
        for args in (["on"], ["mark", "before the rename"]):
            subprocess.run([str(old), *args], capture_output=True, check=True)
        hooks = (self.claude / "settings.json").read_text(encoding="utf-8")

        self.assertIn("already in place", self.script("--yes"))
        self.assertFalse(old.exists())
        self.assertEqual((self.claude / "settings.json").read_text(encoding="utf-8"), hooks)
        for args, expected in ((["status"], "Recording: on"), (["search", "rename"], "before the rename")):
            done = subprocess.run([str(new), *args], capture_output=True, text=True, check=True)
            self.assertIn(expected, done.stdout)

        old.write_text("mine", encoding="utf-8")
        self.script("--yes")
        self.script("--uninstall")
        self.assertFalse(new.exists())
        self.assertEqual(old.read_text(encoding="utf-8"), "mine")

    def test_foreign_files_are_not_touched(self) -> None:
        other = self.root / "other"
        other.mkdir()
        self.assertIn("not a FlightBox folder", self.script("--app-dir", str(other), code=1))
        self.assertIn("cannot hold the files to install", self.script("--app-dir", str(ROOT / "src"), code=1))
        command = self.root / ".local" / "bin" / "luna-app-flightbox"
        command.parent.mkdir(parents=True)
        command.write_text("mine", encoding="utf-8")
        self.assertIn("left alone", self.script("--yes"))
        self.script("--uninstall")
        self.assertEqual(command.read_text(encoding="utf-8"), "mine")


if __name__ == "__main__":
    unittest.main()
