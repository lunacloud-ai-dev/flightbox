"""Anchors outside the ledger, and signatures made with ssh-keygen."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import unittest
from unittest import mock

from helpers import Case, git, make_key, make_repo, needs_ssh

from flightbox import anchor, cli, config, ledger, signing

SSH = shutil.which("ssh-keygen") or ""


class AnchorTests(Case):
    def test_file_and_git_anchors_and_explicit_push(self) -> None:
        self.assertEqual(anchor.write_anchor(), (None, [], []))
        self.add()
        remote = self.root / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        work = make_repo(self.root / "anchors")
        git(work, "remote", "add", "origin", str(remote))
        git(work, "push", "-q", "-u", "origin", "HEAD")

        file = self.root / "a.jsonl"
        places, problems = anchor.set_anchor(file=str(file), git=str(work))
        self.assertEqual((len(places), problems), (2, []))
        self.assertIn("flightbox anchor #1", git(work, "log", "--format=%s"))
        self.assertNotIn("flightbox", git(remote, "log", "--format=%s", "--all"), "hooks must not push")
        self.assertIsNone(anchor.push())
        self.assertIn("flightbox anchor #1", git(remote, "log", "--format=%s", "--all"))

        self.assertEqual(anchor.write_anchor()[1:], ([], []), "same head: nothing to write")
        entries, problems = anchor.all_configured_anchors()
        self.assertEqual((len(entries), problems), (1, []))
        self.assertTrue(ledger.verify_ledger(anchors=entries)["ok"])

    def test_rewritten_or_cut_ledger_is_noticed(self) -> None:
        self.turn_on()
        self.ok("anchor", "set", "--file", str(self.root / "a.jsonl"))
        self.ok("verify")
        seg = ledger.list_segments()[0].plain
        # Someone rebuilds the whole ledger with valid hashes.
        shutil.rmtree(self.home / "segments")
        self.add("another story")
        self.assertIn("rewritten", self.cli("verify")[2])
        seg.unlink()
        self.assertEqual(self.cli("verify")[0], 1)

    def test_missing_and_damaged_anchor_files_are_problems(self) -> None:
        self.add()
        file = self.root / "a.jsonl"
        anchor.set_anchor(file=str(file))
        file.unlink()
        self.assertIn("missing", self.cli("verify")[2])
        file.write_text('{bad\n{"seq":"x"}\n', encoding="utf-8")
        self.assertEqual(len(anchor.read_anchors_checked(file)[1]), 2)
        file.write_text("\n", encoding="utf-8")
        self.assertIn("empty", anchor.read_anchors_checked(file)[1][0])
        self.assertEqual(self.cli("anchor", "set", "--git", str(self.root / "no-such-repo"))[0], 1)

    @needs_ssh
    def test_signed_anchors(self) -> None:
        key = make_key(self.root / "key")
        self.turn_on(signing=signing.configure(SSH, str(key)))
        file = self.root / "a.jsonl"
        self.ok("anchor", "set", "--file", str(file))
        self.assertIn("anchor signature: signed by tester@", self.ok("verify"))
        entry = json.loads(file.read_text(encoding="utf-8").splitlines()[-1])
        entry["at"] = "2020-01-01T00:00:00Z"
        file.write_text(json.dumps(entry) + "\n", encoding="utf-8")
        code, _, err = self.cli("verify")
        self.assertEqual(code, 1)
        self.assertIn("does not match", err)


class SigningTests(Case):
    def test_missing_tool_turns_signing_off_and_says_why(self) -> None:
        for args in (["--ssh-keygen="], ["--ssh-keygen", str(self.root / "nope"), "--signing-key", "k"]):
            code, out, _ = self.cli("config", "signing", *args)
            self.assertEqual(code, 1)
            self.assertIn("Signing is off: no ssh-keygen", out)
        self.assertEqual(config.load_config()["signing"], {})
        self.turn_on()
        self.assertIn("Signing:   off (no ssh-keygen path is set)", self.ok("status"))
        self.assertIn("Warning: records are hash-chained but not signed", self.ok("status"))
        self.send("claude", {"hook_event_name": "UserPromptSubmit", "session_id": "s", "prompt": "hi"})
        self.assertEqual(len(self.events("user_prompt")), 1, "recording works without signing")

    def test_a_program_that_is_not_ssh_keygen_is_refused(self) -> None:
        self.assertIn("cannot sign", signing.tool_problem(shutil.which("git")) or "")
        self.assertIsNotNone(signing.tool_problem("ssh-keygen"), "a bare name would be looked up on PATH")

    def test_init_asks_and_blank_means_off(self) -> None:
        for found, question in ((None, "Path to ssh-keygen"), ("/usr/bin/ssh-keygen", "Path to the SSH private key")):
            with (
                self.subTest(found),
                mock.patch("flightbox.cli._ask", return_value="") as ask,
                mock.patch("flightbox.cli.programs.find", return_value=found),
                mock.patch("sys.stdin", mock.Mock(isatty=lambda: True)),
                contextlib.redirect_stdout(io.StringIO()) as out,
            ):
                self.assertEqual(cli.main(["init"]), 0)
                self.assertEqual(ask.call_count, 1)
                self.assertIn(question, ask.call_args.args[0])
                self.assertIn("Signing is off: ", out.getvalue())
                self.assertEqual("ssh-keygen was not found" in out.getvalue(), found is None)
            self.assertEqual(config.load_config()["signing"], {})

    @needs_ssh
    def test_round_trip_and_wrong_key(self) -> None:
        settings = signing.configure(SSH, str(make_key(self.root / "key")))
        cfg = {"signing": settings}
        sig = signing.sign(b"data", cfg)
        signers = settings["allowed_signers"]
        self.assertTrue(signing.verify(b"data", sig, signers, SSH)[0])
        self.assertFalse(signing.verify(b"Data", sig, signers, SSH)[0])
        self.assertFalse(signing.verify(b"data", "junk", signers, SSH)[0])
        self.assertFalse(signing.verify(b"data", sig, str(self.root / "none"), SSH)[0])
        other = signing.configure(SSH, str(make_key(self.root / "other")))["allowed_signers"]
        self.assertFalse(signing.verify(b"data", sig, other, SSH)[0])

    @needs_ssh
    def test_key_with_passphrase_is_refused_without_asking(self) -> None:
        key = self.root / "locked"
        subprocess.run([SSH, "-q", "-t", "ed25519", "-N", "a passphrase", "-f", str(key)], check=True)
        env = {k: v for k, v in os.environ.items() if k != "SSH_AUTH_SOCK"}
        with mock.patch.dict(os.environ, env, clear=True), self.assertRaisesRegex(signing.SigningError, "passphrase"):
            signing.configure(SSH, str(key))


if __name__ == "__main__":
    unittest.main()
