"""Follow tool calls from request to result, across separate hook runs.

Claude Code gives most hooks a `tool_use_id`. Copilot and VS Code give none, and Claude Code's
permission request has none either. Those are matched by session, tool and input, and the match is
labelled `inferred`: it is likely, not certain.

A call is a dictionary in the recorder's `state.json`: `flight`, `sig`, `tool`, `agent`, `asked`
(a permission request was seen) and `started` (the call itself was seen).
"""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

from . import hosts

Calls = dict[str, Any]


def _signature(event: hosts.Event) -> str:
    raw = json.dumps([event.tool_name, event.tool_input], sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:32]


def _find(calls: Calls, event: hosts.Event, *, started: bool | None = None, asked: bool | None = None) -> str | None:
    """The oldest open call that fits: same input first, then same tool, as a hook may change the input."""
    if event.tool_use_id:
        if event.tool_use_id in calls:
            return event.tool_use_id
        if started is None:
            return None
    open_calls = [
        (key, call)
        for key, call in calls.items()
        if call["flight"] == event.flight_id
        and call["tool"] == event.tool_name
        and (started is None or call["started"] == started)
        and (asked is None or call["asked"] == asked)
    ]
    sig = _signature(event)
    exact = [key for key, call in open_calls if call["sig"] == sig]
    if exact:
        return exact[0]
    return open_calls[0][0] if len(open_calls) == 1 and started is None else None


def _add(calls: Calls, event: hosts.Event, key: str, *, started: bool, asked: bool) -> None:
    calls[key] = {
        "flight": event.flight_id,
        "sig": _signature(event),
        "tool": event.tool_name,
        "agent": event.subagent_id,
        "started": started,
        "asked": asked,
    }


def start(calls: Calls, event: hosts.Event) -> tuple[str, str]:
    """A call begins. Returns `(call id, "recorded" or "inferred")`."""
    early = _find(calls, event, started=False)  # its permission request came first
    asked = bool(early and calls.pop(early)["asked"])
    key = event.tool_use_id or early or f"fb-{uuid.uuid4().hex[:16]}"
    _add(calls, event, key, started=True, asked=asked)
    return key, "recorded" if event.tool_use_id else "inferred"


def ask(calls: Calls, event: hosts.Event) -> tuple[str, str]:
    """The host is about to decide on, or ask for, a permission."""
    key = _find(calls, event, asked=False)
    if key is None:
        key = event.tool_use_id or f"fb-{uuid.uuid4().hex[:16]}"
        _add(calls, event, key, started=False, asked=True)
    calls[key]["asked"] = True
    return key, "recorded" if event.tool_use_id else "inferred"


def finish(calls: Calls, event: hosts.Event) -> tuple[str | None, str, dict[str, Any] | None]:
    """A result arrived. Returns the call id, how it was linked, and the call if its start was seen."""
    key = _find(calls, event)
    call = calls.pop(key) if key else None
    return event.tool_use_id or key, "recorded" if event.tool_use_id else "inferred", call


def refused(calls: Calls, flight: str, ids: list[str]) -> tuple[str | None, str]:
    """A refusal read from a transcript. Without a known id it fits only if one asked call is open."""
    for key in ids:
        if key in calls:
            calls.pop(key)
            return key, "recorded"
    waiting = [key for key, call in calls.items() if call["flight"] == flight and call["asked"]]
    if len(waiting) == 1 and waiting[0].startswith("fb-"):
        calls.pop(waiting[0])
        return waiting[0], "inferred"
    return (ids[0], "recorded") if ids else (None, "inferred")


def unfinished(calls: Calls, flight: str, *, everything: bool) -> list[tuple[str, dict[str, Any]]]:
    """Take out the calls that never got a result. A subagent's calls can outlast the main turn."""
    keys = [k for k, c in calls.items() if c["flight"] == flight and (everything or not c["agent"])]
    return [(key, calls.pop(key)) for key in keys]
