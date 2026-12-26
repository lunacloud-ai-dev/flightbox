"""One adapter per host. It turns the host's hook payload into an `Event` the recorder understands.

To add a host: write a `parse_*` function, a transcript parser if the host has transcripts, an entry
in `HOSTS`, and its hook file in `install.py`. The recorder and the ledger stay as they are.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from . import transcripts

# Host event name (lower case) -> what happened. Names that are not listed are ignored.
KINDS = {
    "sessionstart": "session_start",
    "userpromptsubmit": "user_prompt",
    "userpromptsubmitted": "user_prompt",
    "pretooluse": "tool_pre",
    "posttooluse": "tool_post",
    "posttoolusefailure": "tool_error",
    "permissionrequest": "permission_request",
    "permissiondenied": "permission_decision",
    "elicitationresult": "user_answer",
    "configchange": "host_config_changed",
    "subagentstart": "subagent_start",
    "subagentstop": "subagent_stop",
    "stop": "turn_stop",
    "agentstop": "turn_stop",
    "stopfailure": "turn_error",
    "erroroccurred": "turn_error",
    "sessionend": "session_end",
}
WRITE_TOOLS = frozenset(
    {
        "write", "edit", "multiedit", "notebookedit",  # Claude Code
        "create", "str_replace_editor", "write_file",  # Copilot CLI
        "create_file", "replace_string_in_file", "insert_edit_into_file", "edit_notebook_file",  # VS Code
    }
)  # fmt: skip
_PATH_KEYS = ("file_path", "path", "filePath", "notebook_path")
_FLIGHT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_RESERVED_FLIGHTS = {"system", "manual", "last"}


@dataclass
class Event:
    kind: str
    client: str
    name: str  # the host's own event name
    flight_id: str
    payload: dict[str, Any]
    cwd: str | None = None
    prompt: str = ""
    tool_name: str = ""
    tool_input: Any = None
    tool_output: Any = None
    tool_use_id: str = ""
    failed: bool = False
    error_type: str | None = None
    reason: str | None = None
    final_response: str | None = None
    subagent_id: str | None = None
    subagent_type: str | None = None
    prompt_id: str | None = None
    permission_mode: str | None = None
    duration_ms: int | None = None
    transcript: str | None = None

    @property
    def file_path(self) -> str | None:
        if isinstance(self.tool_input, dict):
            for key in _PATH_KEYS:
                value = self.tool_input.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        return None

    @property
    def writes_file(self) -> bool:
        return self.tool_name.lower() in WRITE_TOOLS


def safe_flight_id(raw: Any, client: str) -> str:
    """The host's session id, or a hash of it if it is odd or would pass for one of our own ids."""
    text = str(raw) if raw else f"{client}-unknown"
    if _FLIGHT_RE.fullmatch(text) and text not in _RESERVED_FLIGHTS:
        return text
    return "id-" + hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:32]


def _pick(payload: dict[str, Any], *names: str) -> Any:
    return next((payload[n] for n in names if payload.get(n) not in (None, "")), None)


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _tool_input(value: Any) -> Any:
    """Copilot CLI sends the arguments as a JSON string."""
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return value
        return parsed if isinstance(parsed, dict) else value
    return value


def _event(payload: dict[str, Any], name: str, client: str) -> Event | None:
    kind = KINDS.get(name.lower())
    if kind is None:
        return None
    error = payload.get("error")
    duration = payload.get("duration_ms")
    output = _pick(payload, "tool_response", "toolResult", "tool_result")
    if output is None and kind in ("tool_post", "tool_error"):
        output = error
    result_type = output.get("resultType") if isinstance(output, dict) else None
    failed = kind in ("tool_error", "turn_error") or bool(payload.get("is_error"))
    failed = failed or (kind == "tool_post" and (bool(error) or result_type not in (None, "success")))
    return Event(
        kind="tool_error" if kind == "tool_post" and failed else kind,
        client=client,
        name=name,
        flight_id=safe_flight_id(_pick(payload, "session_id", "sessionId"), client),
        payload=payload,
        cwd=_text(payload.get("cwd")),
        prompt=_text(payload.get("prompt")) or "",
        tool_name=str(_pick(payload, "tool_name", "toolName") or ""),
        tool_input=_tool_input(_pick(payload, "tool_input", "toolArgs", "toolInput")),
        tool_output=output,
        tool_use_id=str(payload.get("tool_use_id") or ""),
        failed=failed,
        error_type=_text(error.get("name")) if isinstance(error, dict) else _text(error),
        reason=_text(_pick(payload, "reason", "stopReason", "stop_reason")),
        final_response=_text(_pick(payload, "last_assistant_message", "response")),
        subagent_id=_text(_pick(payload, "agent_id", "agentId")),
        subagent_type=_text(_pick(payload, "agent_type", "agentType", "agentName")),
        prompt_id=_text(payload.get("prompt_id")),
        permission_mode=_text(payload.get("permission_mode")),
        duration_ms=duration if isinstance(duration, int) and not isinstance(duration, bool) else None,
    )


def claude_root() -> str:
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")


def copilot_root() -> str:
    return os.environ.get("COPILOT_HOME") or os.path.expanduser("~/.copilot")


def parse_claude(payload: dict[str, Any], hint: str | None) -> Event | None:
    # VS Code's Local agent can also run the hooks in Claude Code's settings. Its payloads have a
    # timestamp, which Claude Code's do not, and its transcript lies elsewhere. The Copilot hook file
    # already covers VS Code, so recording these too would store every event twice.
    main = transcripts.allowed_path(payload.get("transcript_path"), claude_root())
    if "sessionId" in payload or ("timestamp" in payload and main is None):
        return None
    event = _event(payload, str(payload.get("hook_event_name") or hint or ""), "claude-code")
    if event is not None:
        event.transcript = main
        if event.kind == "subagent_stop":
            event.transcript = transcripts.allowed_path(payload.get("agent_transcript_path"), claude_root())
    return event


def parse_copilot(payload: dict[str, Any], hint: str | None) -> Event | None:
    """Copilot CLI and VS Code read the same hook file.

    VS Code's Local agent is recognised by its snake_case payload. With the shared Copilot agent both
    apps send the same payload, so the client is recorded as `copilot`: it could be either.
    """
    local = "hook_event_name" in payload and "sessionId" not in payload
    event = _event(payload, hint or str(payload.get("hook_event_name") or ""), "vscode-local" if local else "copilot")
    if event is not None and not local:
        event.transcript = transcripts.allowed_path(_pick(payload, "transcriptPath", "transcript_path"), copilot_root())
    return event


@dataclass(frozen=True)
class Host:
    parse: Callable[[dict[str, Any], str | None], Event | None]
    transcript: transcripts.Parser


HOSTS: dict[str, Host] = {
    "claude": Host(parse_claude, transcripts.parse_claude),
    "copilot": Host(parse_copilot, transcripts.parse_copilot),
}


_NO = "not provided by the host"
_FROM_TRANSCRIPT = "from the transcript, if it has them"
_COVERAGE: dict[str, dict[str, str]] = {
    "claude-code": {
        "prompts": "recorded",
        "tool calls, parameters and results": "recorded",
        "tool duration": "recorded",
        "replies": _FROM_TRANSCRIPT,
        "tokens": _FROM_TRANSCRIPT,
        "reasoning": "a summary from the transcript; Claude Code often withholds it",
        "permission mode": "recorded",
        "permission requests": "recorded",
        "permission denials": "recorded: auto mode from a hook, the user's own from the transcript",
        "permission approvals": _NO,
        "answers to the agent's questions": "recorded, in the result of the question tool",
    },
    "copilot": {
        "prompts": "recorded",
        "tool calls, parameters and results": "recorded",
        "tool duration": _NO,
        "replies": _FROM_TRANSCRIPT,
        "tokens": _FROM_TRANSCRIPT,
        "reasoning": _FROM_TRANSCRIPT,
        "permission mode": "changes, from the transcript, if it has them",
        "permission requests": "recorded in Copilot CLI; VS Code does not provide them",
        "permission denials": _FROM_TRANSCRIPT,
        "permission approvals": _FROM_TRANSCRIPT,
        "answers to the agent's questions": "recorded, in the result of the question tool",
    },
    "vscode-local": {
        "prompts": "recorded",
        "tool calls, parameters and results": "recorded",
        "tool duration": _NO,
        "replies": _NO,
        "tokens": _NO,
        "reasoning": _NO,
        "permission mode": _NO,
        "permission requests": _NO,
        "permission denials": _NO,
        "permission approvals": _NO,
        "answers to the agent's questions": "recorded, in the result of the question tool",
    },
}
# What needs a hook that older versions of Claude Code do not have.
_NEEDS_HOOK = {"permission requests": "PermissionRequest", "permission denials": "PermissionDenied"}


def coverage(client: str, missing_hooks: list[str]) -> tuple[dict[str, str], list[str]]:
    """What can be recorded for this client, and the names of what its host does not provide."""
    table = dict(_COVERAGE[client])
    if client == "claude-code":
        for name, hook in _NEEDS_HOOK.items():
            if hook in missing_hooks:
                table[name] = f"incomplete: the {hook} hook is not installed"
    return table, [name for name, text in table.items() if text == _NO or text.startswith("incomplete")]


def deny_response(host: str, kind: str, message: str) -> dict[str, Any] | None:
    """What to print to stop the action when recording failed and `fail-closed` is on."""
    if kind == "tool_pre":
        decision = {"permissionDecision": "deny", "permissionDecisionReason": message}
        nested = {"hookSpecificOutput": {"hookEventName": "PreToolUse", **decision}}
        return nested if host == "claude" else {**decision, **nested}
    if kind == "user_prompt" and host == "claude":
        return {"decision": "block", "reason": message}
    return None  # the host offers no way to stop this event
