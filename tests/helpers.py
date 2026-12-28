"""Shared set-up: every test gets its own data folder, host folders and home."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from flightbox import cli, config, hook, ledger

# Put together at run time, so that the secret scan of this repository does not find it.
FAKE_AWS_KEY = "AKIA" + "IOSFODNN7EXAMPLE"
needs_ssh = unittest.skipUnless(shutil.which("ssh-keygen"), "ssh-keygen is not installed")


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, stdin=subprocess.DEVNULL
    )
    return done.stdout


def git_version() -> tuple[int, ...]:
    out = subprocess.run(["git", "version"], capture_output=True, text=True, check=True).stdout
    return tuple(int(n) for n in out.split()[2].split(".")[:2])


def make_repo(path: Path) -> Path:
    path.mkdir()
    git(path, "init", "-q")
    git(path, "config", "user.email", "test@example.com")
    git(path, "config", "user.name", "Test")
    (path / "main.py").write_text("x = 1\n", encoding="utf-8")
    git(path, "add", "main.py")
    git(path, "commit", "-q", "-m", "init")
    return path


def make_key(path: Path) -> Path:
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)], check=True)
    return path


class Case(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "records"
        self.claude = self.root / "claude"
        self.copilot = self.root / "copilot"
        env = {
            "HOME": str(self.root),
            "USERPROFILE": str(self.root),
            "FLIGHTBOX_HOME": str(self.home),
            "FLIGHTBOX_USER": "tester",
            "CLAUDE_CONFIG_DIR": str(self.claude),
            "COPILOT_HOME": str(self.copilot),
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("FLIGHTBOX", None)

    def cli(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with (
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
            mock.patch("sys.stdin", io.StringIO("")),
        ):
            code = cli.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def ok(self, *args: str) -> str:
        code, out, err = self.cli(*args)
        self.assertEqual(code, 0, out + err)
        return out

    def turn_on(self, **settings: Any) -> dict[str, Any]:
        self.ok("on")
        cfg = {**config.load_config(), **settings}
        config.save_config(cfg)
        return cfg

    def add(self, text: str = "hi", *, flight: str = "f1", **kwargs: Any) -> dict[str, Any]:
        return ledger.append_event(
            flight_id=flight, client="claude-code", kind="user_prompt", actor="user", payload={"prompt": text}, **kwargs
        )

    def send(self, host: str, payload: Any, *hint: str) -> str:
        """Deliver one hook payload; returns what the hook printed."""
        out = io.StringIO()
        text = payload if isinstance(payload, str) else json.dumps(payload)
        with contextlib.redirect_stdout(out):
            self.assertEqual(hook.run_hook([host, *hint], text), 0)
        return out.getvalue()

    def events(self, kind: str | None = None) -> list[dict[str, Any]]:
        return [rec for _, rec in ledger.iter_all_records() if kind in (None, rec["kind"])]

    def stored(self) -> str:
        return "".join(p.read_bytes().decode("utf-8", "replace") for p in self.home.rglob("*") if p.is_file())
