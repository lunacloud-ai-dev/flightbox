"""Build and recognise the hook commands that start FlightBox.

Every command is `<absolute python> -I <absolute flightbox_run.py> hook <host>`: no launcher
executable, no PATH lookup, and isolated mode so the project folder never reaches the import path.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Any

RUNNER = "flightbox_run.py"


def python_exe() -> str:
    """Absolute path of the running interpreter (falls back to a bare name if unknown)."""
    exe = sys.executable
    return os.path.abspath(exe) if exe else ("python" if os.name == "nt" else "python3")


def runner_path() -> str:
    return str(Path(__file__).resolve().parent.parent / RUNNER)


def argv(*rest: str) -> list[str]:
    return [python_exe(), "-I", runner_path(), *rest]


def _ps_quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def ps_command(args: list[str]) -> str:
    """PowerShell call-operator string: & 'C:\\path with spaces\\python.exe' -I 'C:\\...' hook copilot."""
    return "& " + " ".join(a if re.fullmatch(r"[\w.-]+", a) else _ps_quote(a) for a in args)


def user_command(*rest: str) -> str:
    """Copy-pasteable command for hints shown to the user."""
    return ps_command(argv(*rest)) if os.name == "nt" else shlex.join(argv(*rest))


def claude_hook_entry(timeout: int) -> dict[str, Any]:
    """Exec form: Claude Code starts the interpreter directly, without a shell."""
    exe, *args = argv("hook", "claude")
    return {"type": "command", "command": exe, "args": args, "timeout": timeout}


def copilot_hook_entry(event: str, timeout: int) -> dict[str, Any]:
    """Shell form, because VS Code's own (Local) agent does not read `exec`/`args`.

    Copilot CLI denies every tool call when a preToolUse hook exits non-zero, so a removed Python or
    a deleted FlightBox would lock the user out. The trailing exit 0 prevents that. The command
    holds only fixed, quoted paths; the untrusted payload arrives on stdin.
    """
    args = argv("hook", "copilot", event)
    return {
        "type": "command",
        "bash": f"{shlex.join(args)} || true",
        "powershell": f"{ps_command(args)}; exit 0",
        "timeoutSec": timeout,
    }


# Characters that cmd.exe takes literally without quotes.
_CMD_SAFE = re.compile(r"[A-Za-z0-9_:\\/.~-]+")


def antigravity_hook_entry(event: str, timeout: int) -> dict[str, Any]:
    """One command string, run by `sh`, or by `cmd.exe` on Windows.

    A tool call may be refused when its hook fails or prints something unexpected, so the command
    always exits 0 and drops error output. On Windows, quoted commands have been reported to fail
    in Antigravity, so none are used and paths that would need them are refused.
    """
    args = argv("hook", "antigravity", event)
    if os.name != "nt":
        command = f"{shlex.join(args)} 2>/dev/null || true"
    else:
        odd = [a for a in args if not _CMD_SAFE.fullmatch(a)]
        if odd:
            raise ValueError(f"Antigravity on Windows needs paths without spaces or symbols: {odd[0]}")
        command = f"{' '.join(args)} 2>nul & exit /b 0"
    return {"type": "command", "command": command, "timeout": timeout}


def is_ours(hook: Any, client: str) -> bool:
    """True if `hook` starts FlightBox for `client`, from this or any earlier install folder."""
    if not isinstance(hook, dict):
        return False
    args = hook.get("args")
    if isinstance(args, list) and len(args) >= 4:
        name = str(args[1]).replace("\\", "/").rsplit("/", 1)[-1]
        if name == RUNNER and args[2:4] == ["hook", client]:
            return True
    pattern = re.compile(rf"{re.escape(RUNNER)}['\"]? hook {re.escape(client)}\b")
    return any(isinstance(hook.get(k), str) and pattern.search(hook[k]) for k in ("command", "bash", "powershell"))


def missing_files(*config_paths: str) -> list[str]:
    """Interpreters and runner files named by our hooks that no longer exist.

    Such a hook fails before any FlightBox code runs, so only `doctor` can report it.
    """
    found: set[str] = set()

    def check(hook: dict[str, Any]) -> None:
        if isinstance(hook.get("args"), list):
            words = [str(hook.get("command")), *map(str, hook["args"])]
        elif "command" in hook:  # Antigravity
            text = str(hook["command"])
            words = text.split() if os.name == "nt" else shlex.split(text)
        elif os.name == "nt":
            words = [w.replace("''", "'") for w in re.findall(r"'((?:[^']|'')+)'", str(hook.get("powershell")))]
        else:
            try:
                words = shlex.split(str(hook.get("bash")))
            except ValueError:
                words = []
        found.update(w for w in words if os.path.isabs(w) and not os.path.isfile(w))

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if any(is_ours(node, c) for c in ("claude", "copilot", "antigravity")):
                check(node)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    for path in config_paths:
        try:
            with open(path, encoding="utf-8") as handle:
                walk(json.load(handle))
        except (OSError, ValueError):
            continue
    return sorted(found)
