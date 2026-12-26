"""Add flightbox's hooks to the hosts' settings, and take them out again.

- A settings file that is not a JSON object is never overwritten.
- Existing hooks are never removed or reordered.
- An existing file is copied to a private `.bak-<time>` first, and replaced in one step.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any

from . import config, hosts, launcher

CLAUDE_EVENTS = (
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "PostToolUseFailure",
    "Stop",
    "StopFailure",
    "SubagentStart",
    "SubagentStop",
    "SessionEnd",
)
COPILOT_EVENTS = (
    "sessionStart",
    "userPromptSubmitted",
    "preToolUse",
    "postToolUse",
    "postToolUseFailure",
    "agentStop",
    "subagentStart",
    "subagentStop",
    "sessionEnd",
    "errorOccurred",
)
HOST_LABELS = {"claude": "Claude Code", "copilot": "Copilot CLI and VS Code"}
_TIMEOUT_S = 15


class ApplyError(Exception):
    """Raised when a settings file cannot be modified safely."""


def settings_path(host: str) -> str:
    if host == "claude":
        return os.path.join(hosts.claude_root(), "settings.json")
    return os.path.join(hosts.copilot_root(), "hooks", "flightbox.json")


def _read_json(path: str) -> dict[str, Any] | None:
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ApplyError(f"cannot read {path}: {exc}") from None
    if not text.strip():
        return None
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ApplyError(f"{path} is not valid JSON ({exc}); fix it or edit by hand") from None
    if not isinstance(data, dict):
        raise ApplyError(f"{path} does not hold a JSON object; edit by hand")
    return data


def _write_json(path: str, data: dict[str, Any]) -> str | None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    backup: str | None = None
    mode = 0o644
    if os.path.exists(path):
        mode = os.stat(path).st_mode & 0o777
        backup = f"{path}.bak-{time.strftime('%Y%m%d-%H%M%S')}"
        config.atomic_write_text(Path(backup), Path(path).read_text(encoding="utf-8"), mode=0o600)
    config.atomic_write_text(Path(path), json.dumps(data, indent=2) + "\n", mode=mode)
    return backup


def _hooks_object(data: dict[str, Any], target: str) -> dict[str, Any]:
    hooks = data.get("hooks")
    if hooks is None:
        hooks = {}
        data["hooks"] = hooks
    if not isinstance(hooks, dict):
        raise ApplyError(f"{target}: 'hooks' is not a JSON object; edit by hand")
    return hooks


def _wanted(host: str) -> dict[str, dict[str, Any]]:
    """Event name -> the exact hook entry this installation needs."""
    if host == "claude":
        return {ev: launcher.claude_hook_entry(_TIMEOUT_S) for ev in CLAUDE_EVENTS}
    return {ev: launcher.copilot_hook_entry(ev, _TIMEOUT_S) for ev in COPILOT_EVENTS}


def _entries(hooks: Any, event: str) -> list[Any]:
    """All hook entries of one event. Claude Code nests them in groups; Copilot does not."""
    found: list[Any] = []
    items = hooks.get(event) if isinstance(hooks, dict) else None
    for item in items if isinstance(items, list) else []:
        nested = item.get("hooks") if isinstance(item, dict) else None
        found.extend(nested if isinstance(nested, list) else [item])
    return found


def missing_events(host: str) -> list[str]:
    """Events without our current hook; a hook that points to an old folder counts as missing."""
    hooks = (_read_json(settings_path(host)) or {}).get("hooks")
    return [ev for ev, entry in _wanted(host).items() if entry not in _entries(hooks, ev)]


def _strip(hooks: dict[str, Any], host: str) -> list[str]:
    """Take our entries out of `hooks`. Returns the events that had one."""
    removed = []
    for event in list(hooks):
        items = hooks[event]
        if not isinstance(items, list) or not any(launcher.is_ours(h, host) for h in _entries(hooks, event)):
            continue
        removed.append(event)
        kept = []
        for item in items:
            nested = item.get("hooks") if isinstance(item, dict) else None
            if isinstance(nested, list):
                rest = [h for h in nested if not launcher.is_ours(h, host)]
                if rest or not nested:
                    kept.append({**item, "hooks": rest})
            elif not launcher.is_ours(item, host):
                kept.append(item)
        if kept:
            hooks[event] = kept
        else:
            del hooks[event]
    return removed


def add_hooks(host: str) -> tuple[list[str], str | None]:
    """Add or update our hooks for `host`. Returns `(events changed, backup path)`."""
    changed = missing_events(host)
    if not changed:
        return [], None
    target = settings_path(host)
    data = _read_json(target) or ({} if host == "claude" else {"version": 1})
    hooks = _hooks_object(data, target)
    for event in _wanted(host):
        if event in hooks and not isinstance(hooks[event], list):
            raise ApplyError(f"{target}: hooks.{event} is not a list; edit it by hand")
    _strip(hooks, host)
    for event, entry in _wanted(host).items():
        hooks.setdefault(event, []).append({"hooks": [copy.deepcopy(entry)]} if host == "claude" else entry)
    return changed, _write_json(target, data)


def remove_hooks(host: str) -> tuple[list[str], str | None]:
    """Remove only our hooks for `host`. Returns `(events changed, backup path)`."""
    target = settings_path(host)
    data = _read_json(target)
    if data is None or not isinstance(data.get("hooks"), dict):
        return [], None
    removed = _strip(data["hooks"], host)
    if not removed:
        return [], None
    if not data["hooks"]:
        del data["hooks"]
        if host == "copilot" and set(data) <= {"version"}:
            os.unlink(target)  # the file was ours alone
            return removed, None
    return removed, _write_json(target, data)


def hook_status() -> dict[str, dict[str, Any]]:
    """Per host: the settings file and whether our hooks are in it."""
    out: dict[str, dict[str, Any]] = {}
    for host in HOST_LABELS:
        total = len(_wanted(host))
        try:
            missing = missing_events(host)
            status = "installed" if not missing else "not installed" if len(missing) == total else "partial"
        except ApplyError as exc:
            missing, status = list(_wanted(host)), f"error ({exc})"
        out[host] = {"path": settings_path(host), "status": status, "missing": missing}
    return out


def mode_warnings() -> list[str]:
    """POSIX: hook files or code that other accounts can change, and data they can read."""
    if sys.platform == "win32":
        return []
    code = Path(launcher.runner_path()).parent
    found = []
    for path in (*(Path(settings_path(h)) for h in HOST_LABELS), code, code / launcher.RUNNER, code / "flightbox"):
        for item in (path, path.parent):
            if item.exists() and item.stat().st_mode & 0o022:
                found.append(
                    f"{item} can be changed by other accounts, who could then run code as you: chmod go-w {item}"
                )
    data = config.data_dir()
    if data.is_dir():
        for item in (data, *sorted(data.iterdir())):
            if item.stat().st_mode & 0o077:
                found.append(f"{item} can be read by other accounts: chmod go-rwx {item}")
    return list(dict.fromkeys(found))


def purge_data() -> bool:
    """Delete the data folder: every record, the settings and the key for `raw_hmac`."""
    folder = config.data_dir()
    reason = config.unsafe_purge_reason(folder)
    if reason:
        raise ApplyError(reason)
    if not folder.exists():
        return False
    if not (folder / "segments").is_dir():
        raise ApplyError(f"{folder} does not look like a flightbox data folder")
    shutil.rmtree(folder)
    return True
