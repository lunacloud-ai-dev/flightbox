"""Google Antigravity: built from its documentation and third-party reports, with sample data only."""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from helpers import FAKE_AWS_KEY, Case, make_repo

from flightbox import hosts, install, launcher


def step(index: int, **fields: Any) -> str:
    base = {"step_index": index, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2099-01-01T00:00:00Z"}
    return json.dumps({**base, **fields}) + "\n"


class AntigravityCase(Case):
    def setUp(self) -> None:
        super().setUp()
        self.repo = make_repo(self.root / "repo")
        self.logs = self.root / ".gemini" / "antigravity-cli" / "brain" / "c1" / ".system_generated" / "logs"
        self.logs.mkdir(parents=True)
        self.log = self.logs / "transcript.jsonl"
        self.log.touch()

    def event(self, name: str, **fields: Any) -> str:
        payload = {
            "conversationId": "c1",
            "workspacePaths": [str(self.repo)],
            "transcriptPath": str(self.log),
            "modelName": "gemini-x",
            "lastUserInput": "change main.py",
            **fields,
        }
        return self.send("antigravity", payload, name)


class RecordingTests(AntigravityCase):
    def test_a_turn(self) -> None:
        self.turn_on()
        target = self.repo / "main.py"
        call = {"id": "t1", "name": "edit_file", "args": {"Path": str(target), "Replacement": FAKE_AWS_KEY}}
        printed = [self.event("PreInvocation", invocationNum=0), self.event("PreToolUse", toolCall=call, stepIdx=1)]
        target.write_text("x = 2\n", encoding="utf-8")
        printed.append(self.event("PostToolUse", toolCall=call, stepIdx=1, result="done"))
        self.log.write_text(step(2, content="Changed.", thinking="Edit the file.", output_tokens=7), encoding="utf-8")
        printed.append(self.event("PreInvocation", invocationNum=1))
        printed.append(self.event("Stop", terminationReason="NO_TOOL_CALL", fullyIdle=True))

        self.assertEqual(printed, [""] * 5, "observe only: nothing may reach the agent")
        self.assertEqual(len(self.events("user_prompt")), 1)
        self.assertEqual(self.events("user_prompt")[0]["meta"]["prompt_boundary"], "inferred")
        self.assertNotIn(FAKE_AWS_KEY, self.stored())
        done = self.events("tool_post")[0]["payload"]
        self.assertNotEqual(done["before_sha256"], done["after_sha256"])
        turn = self.events("assistant_turn")[0]["payload"]
        self.assertEqual((turn["reasoning"], turn["output_tokens"]), ("Edit the file.", 7))
        self.ok("verify")

    def test_the_same_prompt_after_a_stop_is_a_new_one(self) -> None:
        self.turn_on()
        self.event("PreInvocation")
        self.event("Stop", fullyIdle=False)  # background work: still the same prompt
        self.event("PreInvocation")
        self.event("Stop", fullyIdle=True)
        self.event("PreInvocation")
        self.assertEqual(len(self.events("user_prompt")), 2)

    def test_missing_parts_show_as_gaps(self) -> None:
        self.turn_on()
        self.log.write_text('{"unknown": "format"}\n', encoding="utf-8")
        self.event("PostToolUse", toolCall=None, stepIdx=4, error="exit 1")
        self.event("Stop")
        failed = self.events("tool_error")[0]["meta"]["gaps"]
        self.assertIn({"what": "start of this tool call", "cause": "not_reported"}, failed)
        stop = self.events("turn_stop")[0]["meta"]["gaps"]
        self.assertIn({"what": "replies, reasoning and tokens of this turn", "cause": "not_reported"}, stop)

    def test_only_antigravity_logs_are_read(self) -> None:
        other = self.root / ".gemini" / "history.jsonl"
        other.write_text(step(1, content="private"), encoding="utf-8")
        self.assertIsNone(hosts.antigravity_transcript(str(other)))
        full = self.logs / "transcript_full.jsonl"
        full.touch()
        self.assertEqual(hosts.antigravity_transcript(str(self.log)), str(full))

    def test_fail_closed_denies_the_tool_call(self) -> None:
        self.turn_on(fail_closed=True)
        with mock.patch("flightbox.ledger.append_event", side_effect=OSError("disk full")):
            answer = json.loads(self.event("PreToolUse", toolCall={"name": "run_command", "args": {}}))
        self.assertEqual(answer["decision"], "deny")

    def test_fail_closed_denies_input_over_the_limit(self) -> None:
        self.turn_on(fail_closed=True)
        with mock.patch("flightbox.hook.MAX_STDIN_BYTES", 10):
            answer = json.loads(self.event("PreToolUse", toolCall={"name": "run_command", "args": {}}))
        self.assertEqual(answer["decision"], "deny")


class InstallTests(Case):
    def config_file(self) -> Path:
        return self.root / ".gemini" / "config" / "hooks.json"

    def test_added_only_when_named_and_removed_cleanly(self) -> None:
        self.ok("init", "--yes")
        self.assertFalse(self.config_file().exists())
        self.config_file().parent.mkdir(parents=True)
        theirs = {"mine": {"Stop": [{"type": "command", "command": "true"}]}}
        self.config_file().write_text(json.dumps(theirs), encoding="utf-8")
        self.assertNotIn("antigravity", install.wanted_hosts())

        self.ok("init", "--yes", "--host", "antigravity")
        data = json.loads(self.config_file().read_text(encoding="utf-8"))
        self.assertEqual(data["mine"], theirs["mine"])
        self.assertEqual(data["flightbox"]["PreToolUse"][0]["matcher"], "*")
        self.assertEqual(install.hook_status()["antigravity"]["status"], "installed")
        self.assertIn("antigravity", install.wanted_hosts())

        self.ok("uninstall")
        self.assertEqual(json.loads(self.config_file().read_text(encoding="utf-8")), theirs)

    def test_a_foreign_hook_under_our_name_is_left_alone(self) -> None:
        self.config_file().parent.mkdir(parents=True)
        text = json.dumps({"flightbox": {"Stop": [{"type": "command", "command": "true"}]}})
        self.config_file().write_text(text, encoding="utf-8")
        code, _, _ = self.cli("init", "--yes", "--host", "antigravity")
        self.assertNotEqual(code, 0)
        self.assertEqual(self.config_file().read_text(encoding="utf-8"), text)

    def test_windows_command_has_no_quotes(self) -> None:
        with mock.patch("os.name", "nt"), mock.patch.object(launcher, "argv", lambda *a: ["C:\\py\\python.exe", *a]):
            command = launcher.antigravity_hook_entry("Stop", 15)["command"]
        self.assertNotIn('"', command)
        self.assertTrue(command.endswith("& exit /b 0"))
        with mock.patch("os.name", "nt"), mock.patch.object(launcher, "argv", lambda *a: ["C:\\a b\\python.exe"]):
            with self.assertRaises(ValueError):
                launcher.antigravity_hook_entry("Stop", 15)

    @unittest.skipIf(sys.platform == "win32", "uses sh")
    def test_the_command_is_silent_and_succeeds_even_if_the_program_is_gone(self) -> None:
        command = launcher.antigravity_hook_entry("PreToolUse", 15)["command"]
        runner = shlex.quote(launcher.runner_path())
        for text in (command, command.replace(runner, "/nonexistent/flightbox_run.py")):
            done = subprocess.run(["sh", "-c", text], input="{}", capture_output=True, text=True, check=False)
            self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "", ""))


if __name__ == "__main__":
    unittest.main()
