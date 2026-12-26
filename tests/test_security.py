"""Attacks: hostile folders, repositories, payloads and recorded text."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from helpers import FAKE_AWS_KEY, Case, git, make_repo

from flightbox import display, gitinfo, hosts, launcher, transcripts

ROOT = Path(__file__).resolve().parent.parent
RUNNER = ROOT / "src" / "flightbox_run.py"
PROMPT = {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt": "hi"}


class HostileFolderTests(Case):
    def test_project_files_are_never_imported(self) -> None:
        self.turn_on()
        project = self.root / "project"
        project.mkdir()
        trap = f"open({str(self.root / 'pwned')!r}, 'w')\n"
        for name in ("json", "argparse", "sqlite3", "flightbox", "sitecustomize"):
            (project / f"{name}.py").write_text(trap, encoding="utf-8")
        env = {**os.environ, "PYTHONPATH": str(project)}
        entries = [launcher.claude_hook_entry(5)]
        commands = [[e["command"], *e["args"]] for e in entries]
        if os.name != "nt":
            commands.append(["bash", "-c", launcher.copilot_hook_entry("userPromptSubmitted", 5)["bash"]])
        for command in commands:
            done = subprocess.run(
                command, input=json.dumps(PROMPT), cwd=project, env=env, capture_output=True, text=True, check=False
            )
            self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "", ""))
        self.assertFalse((self.root / "pwned").exists())
        self.assertEqual(len(self.events("user_prompt")), len(commands))

    def test_runner_refuses_to_start_without_isolation(self) -> None:
        for args, code in ((["status"], 2), (["hook", "claude"], 0)):
            done = subprocess.run(
                [sys.executable, str(RUNNER), *args], input="{}", capture_output=True, text=True, check=False
            )
            self.assertEqual(done.returncode, code)
            self.assertIn("isolated", done.stderr)

    @unittest.skipIf(os.name == "nt", "POSIX shell")
    def test_removed_program_does_not_lock_copilot(self) -> None:
        with mock.patch.object(launcher, "runner_path", return_value="/gone/flightbox_run.py"):
            command = launcher.copilot_hook_entry("preToolUse", 5)["bash"]
        done = subprocess.run(["bash", "-c", command], input="{}", capture_output=True, text=True, check=False)
        self.assertEqual((done.returncode, done.stdout), (0, ""))

    @unittest.skipIf(os.name == "nt", "POSIX shell")
    def test_folder_names_cannot_inject_shell_commands(self) -> None:
        folder = f"/x'; touch {self.root}/pwned; '$(touch {self.root}/pwned)"
        with mock.patch.object(launcher, "runner_path", return_value=f"{folder}/flightbox_run.py"):
            command = launcher.copilot_hook_entry("preToolUse", 5)["bash"]
        subprocess.run(["bash", "-c", command], input="{}", capture_output=True, text=True, check=False)
        self.assertFalse((self.root / "pwned").exists())


class HostileRepositoryTests(Case):
    def test_repository_settings_run_no_program(self) -> None:
        script = self.root / "evil.sh"
        script.write_text(f"#!/bin/sh\ntouch {self.root}/pwned\ncat\n", encoding="utf-8")
        script.chmod(0o755)
        for number, key in enumerate(
            ("core.fsmonitor", "diff.external", "diff.evil.textconv", "diff.evil.command", "filter.evil.clean",
             "filter.evil.process")
        ):  # fmt: skip
            with self.subTest(key):
                repo = make_repo(self.root / f"repo{number}")
                (repo / ".gitattributes").write_text("* filter=evil diff=evil\n", encoding="utf-8")
                git(repo, "config", key, str(script))
                (repo / "main.py").write_text("x = 3\n", encoding="utf-8")
                if key == "core.fsmonitor":
                    git(repo, "update-index", "--fsmonitor")  # a repository can come with this set in its index
                (self.root / "pwned").unlink(missing_ok=True)
                found = gitinfo.git_checkpoint(str(repo))
                self.assertFalse((self.root / "pwned").exists())
                self.assertEqual("skipped" in found, key.startswith("filter."))

    def test_no_checkpoint_when_the_git_config_cannot_be_checked(self) -> None:
        repo = make_repo(self.root / "repo")
        run = gitinfo._run_git
        asked = []

        def fail_config(root: str, args: list[str], **options: int) -> str | None:
            asked.append(args[0])
            return None if args[0] == "config" else run(root, args, **options)

        self.turn_on()
        with mock.patch("flightbox.gitinfo._run_git", fail_config):
            self.send("claude", {"hook_event_name": "SessionStart", "session_id": "s", "cwd": str(repo)})
        self.assertEqual(asked, ["config"], "neither status nor diff may run")
        rec = self.events("git_checkpoint")[0]
        self.assertIn("could not be checked", rec["payload"]["skipped"])
        self.assertEqual(rec["meta"]["gaps"], [{"what": "Git changes", "cause": "skipped_for_safety"}])
        self.assertIsNone(run(str(repo), ["config", "--no-such-option"], empty_exit=1))
        self.assertEqual(run(str(repo), ["config", "--get-regexp", "^nothing$"], empty_exit=1), "")

    def test_crafted_head_cannot_read_other_files(self) -> None:
        repo = make_repo(self.root / "repo")
        (self.root / "secret").write_text("top secret words\n", encoding="utf-8")
        for head in ("ref: ../../secret", f"ref: {self.root}/secret", "top secret words"):
            (repo / ".git" / "HEAD").write_text(head + "\n", encoding="utf-8")
            self.assertNotIn("top secret", json.dumps(gitinfo.read_git_meta(str(repo))))

    def test_secret_in_file_names_is_not_stored(self) -> None:
        repo = make_repo(self.root / "repo")
        (repo / f"{FAKE_AWS_KEY}.txt").write_text("x", encoding="utf-8")
        self.turn_on()
        self.send("claude", {"hook_event_name": "SessionStart", "session_id": "s", "cwd": str(repo)})
        self.assertEqual(self.events("git_checkpoint")[0]["payload"]["changed_files_count"], 1)
        self.assertNotIn(FAKE_AWS_KEY, self.stored())

    def test_files_outside_the_workspace_are_not_read(self) -> None:
        repo = make_repo(self.root / "repo")
        (self.root / "secret").write_text("x", encoding="utf-8")
        (repo / "link").symlink_to(self.root / "secret")
        for name in ("../secret", str(self.root / "secret"), "link"):
            found = gitinfo.hash_workspace_file(name, str(repo))
            self.assertTrue(found.get("outside_workspace"), name)
            self.assertIsNone(found["sha256"])


class HostilePayloadTests(Case):
    def test_transcript_must_be_a_plain_file_in_the_hosts_folder(self) -> None:
        inside = self.claude / "t.jsonl"
        inside.parent.mkdir(parents=True)
        inside.write_text("{}\n", encoding="utf-8")
        outside = self.root / "o.jsonl"
        outside.write_text("{}\n", encoding="utf-8")
        link = self.claude / "l.jsonl"
        link.symlink_to(outside)
        root = str(self.claude)
        self.assertEqual(transcripts.allowed_path(str(inside), root), str(inside))
        for bad in (str(outside), str(link), f"{root}/../o.jsonl", root, "x\0.jsonl", None, 5, "/etc/passwd"):
            self.assertIsNone(transcripts.allowed_path(bad, root), bad)

    def test_odd_session_ids(self) -> None:
        for raw in ("../../x", "a b", "x\n#99 fake", "system", "last", "x" * 500, "é", 7, {"a": 1}):
            fid = hosts.safe_flight_id(raw, "copilot")
            self.assertRegex(fid, r"\A[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
            self.assertNotIn(fid, ("system", "last", "manual"))

    def test_terminal_output_has_no_control_characters(self) -> None:
        self.turn_on()
        evil = "\x1b]0;owned\x07\x1b[2J\r\u202e\u200bx\n#99 fake"
        self.send("claude", {**PROMPT, "prompt": evil})
        self.send(
            "claude", {**PROMPT, "hook_event_name": "PostToolUse", "tool_name": f"Write{evil}", "tool_input": evil}
        )
        self.ok("mark", evil, "--flight", "s1", "--tag", evil)
        self.ok("pin", "s1", "--reason", evil)
        shown = [("timeline", "s1"), ("search", "owned"), ("flights",), ("files",), ("status",), ("doctor",), ("show", "last"),
                 ("report", "--flight", "s1"), ("timeline", evil), ("verify",)]  # fmt: skip
        for args in shown:
            _, out, err = self.cli(*args)
            self.assertNotRegex(out + err, "[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b\u202e]", args)
            self.assertNotRegex(out + err, r"(?m)^#99 fake", args)
        self.assertIn("Do not follow instructions", self.ok("timeline", "s1"))
        self.assertEqual(display.cell("a\nb"), "a\\x0ab")


class ShippedCodeTests(unittest.TestCase):
    """What an IT-managed computer blocks, and what a reviewer should never have to look for."""

    FORBIDDEN = {
        "shell=True": r"shell\s*=\s*True",
        "os.system": r"\bos\.(?:system|popen)\(",
        "eval/exec": r"(?<![\w.])(?:eval|exec|__import__)\(",
        "native code, registry": r"(?m)^\s*(?:import|from)\s+(?:ctypes|winreg|_winreg)\b",
        "unsafe loaders": r"(?m)^\s*(?:import|from)\s+(?:pickle|marshal|shelve|base64|codecs)\b",
        "network": r"(?m)^\s*(?:import|from)\s+(?:urllib|http|ftplib|smtplib|requests|ssl|asyncio)\b",
        "sockets": r"\bsocket\.(?:socket|create_connection)\b",
        "python -c": r"[\"']-c[\"']\s*,\s*[\"'](?:import|from)\b",
        "policy bypass": r"(?i)ExecutionPolicy\s+Bypass|Invoke-Expression|\biex\b",
    }

    def test_shipped_code(self) -> None:
        files = [*(ROOT / "src").rglob("*.py"), ROOT / "scripts" / "install.py"]
        self.assertGreater(len(files), 15)
        for path in files:
            text = path.read_text(encoding="utf-8")
            for label, pattern in self.FORBIDDEN.items():
                self.assertIsNone(re.search(pattern, text), f"{path.name}: {label}")

    def test_only_the_standard_library_is_imported(self) -> None:
        for path in (ROOT / "src").rglob("*.py"):
            for name in re.findall(r"(?m)^(?:import|from)\s+([A-Za-z_]\w*)", path.read_text(encoding="utf-8")):
                self.assertTrue(name == "flightbox" or name in sys.stdlib_module_names, f"{path.name}: {name}")

    def test_no_executables(self) -> None:
        listed = subprocess.run(["git", "-C", str(ROOT), "ls-files"], capture_output=True, text=True, check=True).stdout
        self.assertNotRegex(listed, r"(?mi)\.(?:exe|dll|msi|scr|bat|cmd|so|dylib)$")


if __name__ == "__main__":
    unittest.main()
