"""Add FlightBox's hooks to the hosts' settings, and take them out again.

- A settings file that is not a JSON object is never overwritten.
- Existing hooks are never removed or reordered.
- An existing file is copied to a private `.bak-<time>` first, and replaced in one step.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from . import config, hosts, launcher, programs

CLAUDE_EVENTS = (
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "Stop",
    "SubagentStop",
    "SessionEnd",
)
# Event -> first version of Claude Code known to have it. An older version that meets an event it does
# not know ignores the whole settings file, the user's own hooks and rules included, so these are only
# added when the installed version is known to be new enough.
CLAUDE_NEWER_EVENTS = {
    "SubagentStart": (2, 0, 43),
    "PermissionRequest": (2, 0, 45),
    "PostToolUseFailure": (2, 0, 77),
    "ConfigChange": (2, 1, 49),
    "ElicitationResult": (2, 1, 76),
    "StopFailure": (2, 1, 78),
    "PermissionDenied": (2, 1, 89),
}
COPILOT_EVENTS = (
    "sessionStart",
    "userPromptSubmitted",
    "permissionRequest",
    "preToolUse",
    "postToolUse",
    "postToolUseFailure",
    "agentStop",
    "subagentStart",
    "subagentStop",
    "sessionEnd",
    "errorOccurred",
)
# Antigravity's file maps a name of our choice to the hooks. Tool events take matcher groups.
ANTIGRAVITY_EVENTS = ("PreInvocation", "PreToolUse", "PostToolUse", "Stop")
_ANTIGRAVITY_TOOL_EVENTS = ("PreToolUse", "PostToolUse")
_ANTIGRAVITY_NAME = "flightbox"
HOST_LABELS = {"claude": "Claude Code", "copilot": "Copilot CLI and VS Code", "antigravity": "Google Antigravity"}
# Added only when asked for: not yet tried on a real install.
OPT_IN_HOSTS = ("antigravity",)
_TIMEOUT_S = 15


class ApplyError(Exception):
    """Raised when a settings file cannot be modified safely."""


def settings_path(host: str) -> str:
    if host == "claude":
        return os.path.join(hosts.claude_root(), "settings.json")
    if host == "antigravity":
        return os.path.join(hosts.antigravity_root(), "config", "hooks.json")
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


def claude_version() -> tuple[int, ...] | None:
    """Version of the `claude` command, or None if there is none or it does not say."""
    tool = programs.find("claude")
    if not tool:
        return None
    try:
        done = subprocess.run(
            [tool, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    found = re.match(r"\s*(\d+)\.(\d+)\.(\d+)", done.stdout)
    return tuple(int(part) for part in found.groups()) if found else None


def _wanted(host: str, newer: tuple[str, ...] = ()) -> dict[str, dict[str, Any]]:
    """Event name -> the exact hook entry this installation needs."""
    if host == "claude":
        return {ev: launcher.claude_hook_entry(_TIMEOUT_S) for ev in (*CLAUDE_EVENTS, *newer)}
    if host == "antigravity":
        try:
            return {ev: launcher.antigravity_hook_entry(ev, _TIMEOUT_S) for ev in ANTIGRAVITY_EVENTS}
        except ValueError as exc:
            raise ApplyError(str(exc)) from None
    return {ev: launcher.copilot_hook_entry(ev, _TIMEOUT_S) for ev in COPILOT_EVENTS}


def _entries(hooks: Any, event: str) -> list[Any]:
    """All hook entries of one event. Claude Code nests them in groups; Copilot does not."""
    found: list[Any] = []
    items = hooks.get(event) if isinstance(hooks, dict) else None
    for item in items if isinstance(items, list) else []:
        nested = item.get("hooks") if isinstance(item, dict) else None
        found.extend(nested if isinstance(nested, list) else [item])
    return found


def missing_events(host: str, newer: tuple[str, ...] = ()) -> list[str]:
    """Events without our current hook; a hook that points to an old folder counts as missing."""
    data = _read_json(settings_path(host)) or {}
    hooks = data.get("hooks")
    if host == "antigravity":
        hooks = data.get(_ANTIGRAVITY_NAME)
        if isinstance(hooks, dict) and hooks.get("enabled") is False:
            hooks = None
    return [ev for ev, entry in _wanted(host, newer).items() if entry not in _entries(hooks, ev)]


def missing_newer_events() -> list[str]:
    """Events of newer Claude Code versions that have no hook, so what they report is not recorded."""
    try:
        missing = missing_events("claude", tuple(CLAUDE_NEWER_EVENTS))
    except ApplyError:
        return []
    return [ev for ev in missing if ev in CLAUDE_NEWER_EVENTS]


def supported_newer_events() -> tuple[str, ...]:
    """The newer events that the installed Claude Code accepts, and those that are in use already."""
    version = claude_version()
    unused = missing_newer_events()
    return tuple(ev for ev, first in CLAUDE_NEWER_EVENTS.items() if ev not in unused or (version and version >= first))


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


def wanted_hosts() -> list[str]:
    """The hosts that commands act on when none is named: the usual ones, and opt-in ones in use."""

    def in_use(host: str) -> bool:
        try:
            with open(settings_path(host), encoding="utf-8", errors="replace") as fh:
                return launcher.RUNNER in fh.read()
        except OSError:
            return False

    return [host for host in HOST_LABELS if host not in OPT_IN_HOSTS or in_use(host)]


def _is_our_antigravity_block(block: Any) -> bool:
    """True if every hook under our name starts FlightBox, so replacing it loses nothing."""
    if not isinstance(block, dict):
        return False
    found = [h for event in ANTIGRAVITY_EVENTS for h in _entries(block, event)]
    return (
        set(block) <= {*ANTIGRAVITY_EVENTS, "enabled"}
        and bool(found)
        and all(launcher.is_ours(h, "antigravity") for h in found)
    )


def _add_antigravity() -> str | None:
    target = settings_path("antigravity")
    data = _read_json(target) or {}
    if _ANTIGRAVITY_NAME in data and not _is_our_antigravity_block(data[_ANTIGRAVITY_NAME]):
        raise ApplyError(f"{target}: the hook named {_ANTIGRAVITY_NAME!r} is not FlightBox's alone; edit it by hand")
    data[_ANTIGRAVITY_NAME] = {
        event: [{"matcher": "*", "hooks": [entry]}] if event in _ANTIGRAVITY_TOOL_EVENTS else [entry]
        for event, entry in _wanted("antigravity").items()
    }
    return _write_json(target, data)


def _remove_antigravity() -> tuple[list[str], str | None]:
    target = settings_path("antigravity")
    data = _read_json(target) or {}
    block = data.get(_ANTIGRAVITY_NAME)
    if not _is_our_antigravity_block(block):
        return [], None
    removed = [event for event in ANTIGRAVITY_EVENTS if event in data[_ANTIGRAVITY_NAME]]
    del data[_ANTIGRAVITY_NAME]
    if not data:
        os.unlink(target)  # the file was ours alone
        return removed, None
    return removed, _write_json(target, data)


def add_hooks(host: str) -> tuple[list[str], str | None]:
    """Add or update our hooks for `host`. Returns `(events changed, backup path)`."""
    newer = supported_newer_events() if host == "claude" else ()
    changed = missing_events(host, newer)
    if not changed:
        return [], None
    if host == "antigravity":
        return changed, _add_antigravity()
    target = settings_path(host)
    data = _read_json(target) or ({} if host == "claude" else {"version": 1})
    hooks = _hooks_object(data, target)
    for event in _wanted(host, newer):
        if event in hooks and not isinstance(hooks[event], list):
            raise ApplyError(f"{target}: hooks.{event} is not a list; edit it by hand")
    _strip(hooks, host)
    for event, entry in _wanted(host, newer).items():
        hooks.setdefault(event, []).append({"hooks": [copy.deepcopy(entry)]} if host == "claude" else entry)
    return changed, _write_json(target, data)


def remove_hooks(host: str) -> tuple[list[str], str | None]:
    """Remove only our hooks for `host`. Returns `(events changed, backup path)`."""
    if host == "antigravity":
        return _remove_antigravity()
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
        try:
            total = len(_wanted(host))
            missing = missing_events(host)
            status = "installed" if not missing else "not installed" if len(missing) == total else "partial"
        except ApplyError as exc:
            missing, status = [], f"error ({exc})"
        out[host] = {"path": settings_path(host), "status": status, "missing": missing}
    return out


def mode_warnings() -> list[str]:
    """POSIX: hook files or code that other accounts can change, and data they can read."""
    if sys.platform == "win32":
        return []
    code = Path(launcher.runner_path()).parent
    found = []
    for path in (*(Path(settings_path(h)) for h in wanted_hosts()), code, code / launcher.RUNNER, code / "flightbox"):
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
        raise ApplyError(f"{folder} does not look like a FlightBox data folder")
    shutil.rmtree(folder)
    return True
