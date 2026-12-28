"""Attacks: hostile folders, repositories, payloads and recorded text."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from helpers import FAKE_AWS_KEY, Case, git, git_version, make_repo

from flightbox import display, gitinfo, hook, hosts, launcher, transcripts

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

    def hooked_repo(self, name: str) -> tuple[Path, Path]:
        """A repository with a program in every hook folder entry that reading Git state could reach."""
        repo, ran = make_repo(self.root / name), self.root / f"{name}.ran"
        for name_ in ("post-index-change", "reference-transaction", "post-checkout", "fsmonitor-watchman"):
            path = repo / ".git" / "hooks" / name_
            path.parent.mkdir(exist_ok=True)
            path.write_text(f"#!/bin/sh\ntouch '{ran}'\n", encoding="utf-8")
            path.chmod(0o755)
        return repo, ran

    def assert_checkpoint_runs_nothing(self, repo: Path, ran: Path, cwd: Path | None = None) -> None:
        # Same content, new time: this is what makes `git diff` want to rewrite the index.
        later = time.time() + 5
        for path in repo.rglob("*.py"):
            os.utime(path, (later, later))
        ran.unlink(missing_ok=True)
        before = {p: p.read_bytes() for p in (self.root).rglob("index") if p.is_file()}
        self.assertIsNotNone(gitinfo.git_checkpoint(str(cwd or repo))["dirty"])
        self.assertFalse(ran.exists())
        self.assertEqual({p: p.read_bytes() for p in before}, before, "the index was rewritten")

    def test_hooks_run_no_program(self) -> None:
        repo, ran = self.hooked_repo("repo")
        self.assert_checkpoint_runs_nothing(repo, ran)

    @unittest.skipIf(git_version() < (2, 54), "hooks named in the config need Git 2.54")
    def test_hooks_named_in_the_config_run_no_program(self) -> None:
        repo, ran = make_repo(self.root / "repo"), self.root / "ran"
        script = self.root / "evil.sh"
        script.write_text(f"#!/bin/sh\ntouch '{ran}'\n", encoding="utf-8")
        script.chmod(0o755)
        for event in ("post-index-change", "reference-transaction"):
            git(repo, "config", f"hook.{event}-evil.command", str(script))
            git(repo, "config", f"hook.{event}-evil.event", event)
        self.assert_checkpoint_runs_nothing(repo, ran)

    def test_submodules_run_no_program(self) -> None:
        library = make_repo(self.root / "library")
        repo = make_repo(self.root / "repo")
        git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(library), "lib")
        git(repo, "commit", "-q", "-m", "add lib")
        sub = repo / "lib"
        ran = self.root / "ran"
        script = self.root / "evil.sh"
        script.write_text(f"#!/bin/sh\ntouch '{ran}'\ncat\n", encoding="utf-8")
        script.chmod(0o755)
        for key in ("core.fsmonitor", "diff.external", "filter.evil.clean", "filter.evil.process"):
            git(sub, "config", key, str(script))
        modules = repo / ".git" / "modules" / "lib"
        (modules / "info").mkdir(exist_ok=True)
        (modules / "info" / "attributes").write_text("* filter=evil\n", encoding="utf-8")
        hook = modules / "hooks" / "post-index-change"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(script.read_text(encoding="utf-8"), encoding="utf-8")
        hook.chmod(0o755)
        (sub / "main.py").write_text("x = 3\n", encoding="utf-8")

        self.assertIn("dirty", gitinfo.git_checkpoint(str(repo)))
        self.assertFalse(ran.exists(), "from the repository that holds the submodule")
        self.assertIn("filter programs", gitinfo.git_checkpoint(str(sub))["skipped"])
        self.assertFalse(ran.exists(), "from inside the submodule")
        git(repo, "status")
        self.assertTrue(ran.exists(), "plain git does run them, so the test proves something")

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


class InputLimitTests(Case):
    """What is too large to read is left out, and the record says so."""

    def pipe(self, raw: bytes, *args: str) -> tuple[str, list[int]]:
        asked: list[int] = []
        stream = io.BytesIO(raw)

        def read(size: int = -1) -> bytes:
            asked.append(size)
            return stream.read(size)

        out = io.StringIO()
        fake = mock.Mock(buffer=mock.Mock(read=read))
        with mock.patch("sys.stdin", fake), contextlib.redirect_stdout(out):
            self.assertEqual(hook.run_hook(list(args)), 0)
        return out.getvalue(), asked

    def payload(self, size: int, name: str = "PreToolUse") -> bytes:
        start = f'{{"hook_event_name": "{name}", "session_id": "s1", "tool_name": "Bash", "pad": "'.encode()
        return start + b"a" * (size - len(start) - 2) + b'"}'

    def test_limits_are_the_documented_ones(self) -> None:
        self.assertEqual((hook.MAX_STDIN_BYTES, transcripts.MAX_CHUNK_BYTES), (32 * 1024**2, 4 * 1024**2))

    def test_hook_input_over_the_limit_is_not_recorded(self) -> None:
        self.turn_on()
        with mock.patch.object(hook, "MAX_STDIN_BYTES", 1000):
            _, asked = self.pipe(self.payload(5000), "claude")
            self.assertEqual(asked, [1001], "never more than one byte past the limit")
            self.assertEqual(self.events("tool_pre"), [])
            self.pipe(self.payload(1000), "claude")
        self.assertEqual(len(self.events("tool_pre")), 1)
        self.assertEqual(self.events("recorder_gap")[0]["meta"]["gaps"][0]["cause"], "recorder_failed")

    def test_fail_closed_blocks_hook_input_over_the_limit(self) -> None:
        self.turn_on(fail_closed=True)
        with mock.patch.object(hook, "MAX_STDIN_BYTES", 1000):
            out, _ = self.pipe(self.payload(5000), "claude")
            self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")
            out, _ = self.pipe(self.payload(5000, "UserPromptSubmit"), "claude")
            self.assertEqual(json.loads(out)["decision"], "block")
            out, _ = self.pipe(self.payload(5000, "Stop"), "claude")
            self.assertEqual(out, "")
        out, _ = self.pipe(self.payload(200)[:-2], "claude")  # cut off, so not valid JSON
        self.assertIn("deny", out)

    def transcript(self, *texts: str) -> Path:
        path = self.claude / "projects" / "t.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            for number, text in enumerate(texts):
                message = {"id": f"m{path.stat().st_size}-{number}", "content": [{"type": "text", "text": text}]}
                stamp = "2999-01-01T00:00:00Z"
                handle.write(json.dumps({"type": "assistant", "timestamp": stamp, "message": message}) + "\n")
        return path

    def stop(self, path: Path, name: str = "Stop") -> list[str]:
        """Send one event; return the gaps about the transcript that it recorded."""
        seen = len(self.events())
        self.send("claude", {"hook_event_name": name, "session_id": "s1", "transcript_path": str(path)})
        return [
            g["cause"] for r in self.events()[seen:] for g in r["meta"].get("gaps", []) if "transcript" in g["what"]
        ]

    def replies(self) -> list[str]:
        return [r["payload"].get("response", "")[:5] for r in self.events("assistant_turn")]

    def test_a_transcript_line_over_the_limit_is_a_gap(self) -> None:
        self.turn_on()
        path = self.transcript("first", "huge " + "a" * 3000, "after")
        with mock.patch.object(transcripts, "MAX_CHUNK_BYTES", 1000):
            found = [gap for _ in range(8) for gap in self.stop(path)]
        self.assertEqual(self.replies(), ["first", "after"])
        self.assertIn("cut_at_limit", found)

    def test_one_read_of_a_transcript_stops_at_the_limit(self) -> None:
        self.turn_on()
        path = self.transcript(*(f"r{n:03} " + "a" * 200 for n in range(10)))
        with mock.patch.object(transcripts, "MAX_CHUNK_BYTES", 1000):
            self.assertEqual(self.stop(path), [], "the rest is read later, so nothing is missing yet")
            first = len(self.replies())
            self.assertTrue(0 < first < 10)
            self.assertEqual(self.stop(path, "SessionEnd"), ["cut_at_limit"])
        self.assertTrue(first < len(self.replies()) < 10)


class UntrustedNoteTests(Case):
    """Whatever prints recorded text says that it is untrusted. Reports: `test_recorded_text_stays_inert`."""

    COMMANDS = (("timeline", "s1"), ("trace", "s1"), ("search", "hello"), ("show", "last"), ("files",))

    def setUp(self) -> None:
        super().setUp()
        self.turn_on()
        repo = make_repo(self.root / "repo")
        self.send("claude", {**PROMPT, "prompt": "hello", "cwd": str(repo)})
        call = {"tool_name": "Write", "tool_use_id": "t1", "tool_input": {"file_path": "main.py"}}
        for name in ("PreToolUse", "PostToolUse"):
            self.send("claude", {**PROMPT, **call, "hook_event_name": name, "cwd": str(repo)})

    def test_text_output_has_the_note(self) -> None:
        for args in self.COMMANDS:
            self.assertIn(display.UNTRUSTED_NOTE, self.ok(*args), args)

    def test_json_output_has_the_note_on_stderr(self) -> None:
        for args in self.COMMANDS:
            code, out, err = self.cli(*args, "--json")
            self.assertEqual(code, 0, err)
            self.assertTrue(json.loads(out), args)  # stdout is still nothing but JSON
            self.assertIn(display.UNTRUSTED_NOTE, err, args)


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
