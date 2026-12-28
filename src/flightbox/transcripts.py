"""Read assistant replies and token counts from the transcript files the hosts write.

The hosts do not put token counts in hook payloads, so they come from here. Neither vendor promises
a stable transcript format: unknown lines are skipped and missing fields stay empty. A parser is a
function from one JSON line to a reply or None; a new host adds its own.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

MAX_CHUNK_BYTES = 4 * 1024 * 1024

TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")


@dataclass
class Reply:
    """One assistant message, or another fact that only the transcript holds: see `kind`.

    Kinds: `assistant_turn`, `session_usage`, `permission_decision`, `permission_mode`. The last two
    keep their content in `facts`.
    """

    key: str
    ts: str | None
    model: str | None = None
    texts: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    tokens: dict[str, int] = field(default_factory=dict)
    stop_reason: str | None = None
    kind: str = "assistant_turn"
    reasoning: list[str] = field(default_factory=list)
    reasoning_form: str | None = None
    reasoning_withheld: bool = False  # the host says there was reasoning but leaves out its text
    call_ids: list[str] = field(default_factory=list)
    facts: dict[str, Any] = field(default_factory=dict)


Parser = Callable[[dict[str, Any]], list[Reply]]


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _tokens(source: dict[str, Any], names: dict[str, str]) -> dict[str, int]:
    """Counts that are present and plausible, under our names."""
    out: dict[str, int] = {}
    for ours, theirs in names.items():
        value = source.get(theirs)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            out[ours] = value
    return out


def _claude_refusals(entry: dict[str, Any]) -> list[Reply]:
    """Tool calls that were refused. No hook reports the user's own "no", so it comes from here.

    `toolUseResult` is written by Claude Code itself, so a tool cannot fake it with its output.
    """
    label = _str(entry.get("toolDenialKind"))
    by_user = entry.get("toolUseResult") == "User rejected tool use"
    if entry.get("type") != "user" or not (label or by_user):
        return []
    found = []
    content = _dict(entry.get("message")).get("content")
    for block in content if isinstance(content, list) else []:
        block = _dict(block)
        if block.get("type") == "tool_result" and _str(block.get("tool_use_id")):
            facts = {
                "decision": "denied",
                "decided_by": "user" if by_user else "not reported",
                "host_label": label,
                "host_message": _str(block.get("content")),
                "source": "transcript",
            }
            found.append(
                Reply(
                    key=f"refused:{block['tool_use_id']}",
                    ts=_str(entry.get("timestamp")),
                    kind="permission_decision",
                    call_ids=[block["tool_use_id"]],
                    facts=facts,
                )
            )
    return found


def parse_claude(entry: dict[str, Any]) -> list[Reply]:
    if entry.get("type") == "user":
        return _claude_refusals(entry)
    msg = _dict(entry.get("message"))
    if entry.get("type") != "assistant" or not msg or msg.get("model") == "<synthetic>":
        return []
    reply = Reply(
        key=_str(msg.get("id")) or _str(entry.get("uuid")) or "",
        ts=_str(entry.get("timestamp")),
        model=_str(msg.get("model")),
        stop_reason=_str(msg.get("stop_reason")),
        tokens=_tokens(
            _dict(msg.get("usage")),
            {
                "input_tokens": "input_tokens",
                "output_tokens": "output_tokens",
                "cache_read_tokens": "cache_read_input_tokens",
                "cache_write_tokens": "cache_creation_input_tokens",
            },
        ),
    )
    content = msg.get("content")
    for block in content if isinstance(content, list) else []:
        block = _dict(block)
        if block.get("type") == "text" and _str(block.get("text")):
            reply.texts.append(block["text"])
        elif block.get("type") == "tool_use" and _str(block.get("name")):
            reply.tools.append(block["name"])
            if _str(block.get("id")):
                reply.call_ids.append(block["id"])
        elif block.get("type") in ("thinking", "redacted_thinking"):
            if _str(block.get("thinking")):
                reply.reasoning.append(block["thinking"])
                reply.reasoning_form = "summary"  # Claude 4 and later return a summary, not the full text
            else:
                reply.reasoning_withheld = True
    return [reply]


def parse_antigravity(entry: dict[str, Any]) -> list[Reply]:
    """Antigravity's conversation log: one step per line.

    Google does not document it. Field names come from third-party readers of the files and have not
    been checked against a real install.
    """
    if entry.get("type") != "PLANNER_RESPONSE" or entry.get("status") == "RUNNING":
        return []
    requests = entry.get("tool_calls")
    calls = [_dict(r) for r in requests] if isinstance(requests, list) else []
    reasoning = _str(entry.get("thinking"))
    return [
        Reply(
            key=f"step:{entry.get('step_index')}",
            ts=_str(entry.get("created_at")),
            model=_str(entry.get("model")),
            texts=[entry["content"]] if _str(entry.get("content")) else [],
            tools=[c["name"] for c in calls if _str(c.get("name"))],
            reasoning=[reasoning] if reasoning else [],
            reasoning_form="not reported" if reasoning else None,
            tokens=_tokens(
                entry,
                {
                    "input_tokens": "input_tokens",
                    "output_tokens": "output_tokens",
                    "cache_read_tokens": "cache_read_tokens",
                },
            ),
        )
    ]


# `permission.completed` result -> decision. Kinds that are not listed are stored as `host_label` only.
_COPILOT_DECISIONS = {
    "approved": "allowed",
    "approved-for-session": "allowed",
    "approved-for-location": "allowed",
    "approved-read-only-for-session": "allowed",
    "cancelled": "cancelled",
    "denied-by-rules": "denied",
    "denied-interactively-by-user": "denied",
    "denied-no-approval-rule-and-could-not-request-from-user": "denied",
    "denied-by-content-exclusion-policy": "denied",
    "denied-by-permission-request-hook": "denied",
}
_COPILOT_DECIDERS = {
    "human_response": "user",
    "assisted_approval": "Copilot's assisted approval",
    "host_policy": "policy",
    "denied-interactively-by-user": "user",
    "denied-by-rules": "rule",
    "denied-by-content-exclusion-policy": "policy",
    "denied-by-permission-request-hook": "hook",
}


def _copilot_decision(data: dict[str, Any], ts: str | None) -> Reply:
    result = _dict(data.get("result"))
    label = _str(result.get("kind")) or ""
    source = _str(data.get("decisionSource")) or ""
    return Reply(
        key=f"permission:{data.get('requestId')}",
        ts=ts,
        kind="permission_decision",
        call_ids=[data["toolCallId"]] if _str(data.get("toolCallId")) else [],
        facts={
            "decision": _COPILOT_DECISIONS.get(label, "not reported"),
            "decided_by": _COPILOT_DECIDERS.get(source) or _COPILOT_DECIDERS.get(label) or "not reported",
            "host_label": label or None,
            "feedback": _str(result.get("feedback")) or _str(result.get("message")) or _str(result.get("reason")),
            "rules": result.get("rules"),
            "source": "transcript",
        },
    )


def parse_copilot(entry: dict[str, Any]) -> list[Reply]:
    """Copilot CLI: replies carry output tokens; the shutdown event carries totals per model.

    Event names and fields: `session-events.d.ts` in GitHub's `@github/copilot-sdk` 1.0.34.

    Copilot counts cached tokens inside `inputTokens`; they are taken out so that all hosts agree.
    """
    data = _dict(entry.get("data"))
    ts = _str(entry.get("timestamp"))
    if entry.get("type") == "assistant.message":
        reasoning = _str(data.get("reasoningText"))
        requests = data.get("toolRequests")
        calls = [_dict(r) for r in requests] if isinstance(requests, list) else []
        return [
            Reply(
                key=_str(data.get("messageId")) or _str(entry.get("id")) or "",
                ts=ts,
                model=_str(data.get("model")),
                texts=[data["content"]] if _str(data.get("content")) else [],
                tokens=_tokens(data, {"output_tokens": "outputTokens"}),
                tools=[c["name"] for c in calls if _str(c.get("name"))],
                call_ids=[c["toolCallId"] for c in calls if _str(c.get("toolCallId"))],
                reasoning=[reasoning] if reasoning else [],
                reasoning_form="not reported" if reasoning else None,
                reasoning_withheld=not reasoning and bool(data.get("reasoningOpaque") or data.get("encryptedContent")),
            )
        ]
    if entry.get("type") == "permission.completed":
        return [_copilot_decision(data, ts)]
    if entry.get("type") == "session.permissions_changed":
        facts = {"from_mode": _str(data.get("previousMode")), "to_mode": _str(data.get("mode")), "source": "transcript"}
        return [Reply(key=str(entry.get("id")), ts=ts, kind="permission_mode", facts=facts)]
    if entry.get("type") != "session.shutdown":
        return []
    replies = []
    for model, metrics in _dict(data.get("modelMetrics")).items():
        tokens = _tokens(
            _dict(_dict(metrics).get("usage")),
            {
                "input_tokens": "inputTokens",
                "output_tokens": "outputTokens",
                "cache_read_tokens": "cacheReadTokens",
                "cache_write_tokens": "cacheWriteTokens",
            },
        )
        if "input_tokens" in tokens:
            cached = tokens.get("cache_read_tokens", 0) + tokens.get("cache_write_tokens", 0)
            tokens["input_tokens"] = max(0, tokens["input_tokens"] - cached)
        replies.append(Reply(key=f"shutdown:{model}", ts=ts, model=str(model), tokens=tokens, kind="session_usage"))
    return replies


def allowed_path(raw: Any, root: str) -> str | None:
    """The transcript path if it is a regular `.jsonl` file under the host's own folder.

    The payload names this file. Without the check a crafted payload could copy any file's lines
    into the ledger.
    """
    if not isinstance(raw, str) or not raw.endswith(".jsonl") or "\0" in raw:
        return None
    path = Path(os.path.expanduser(raw))
    try:
        if path.is_symlink() or not path.is_file():
            return None
        real = path.resolve()
        return str(real) if real.is_relative_to(Path(root).expanduser().resolve()) else None
    except OSError:
        return None


def read_new(path: str, offset: int) -> tuple[list[dict[str, Any]], int, bool, bool]:
    """JSON objects on the whole lines after `offset`, and the offset to continue from.

    A last line still being written is left for next time. A line longer than the chunk is skipped.
    The two flags say that a line was skipped, and that the file holds more than one chunk could take.
    """
    with open(path, "rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        if size < offset:
            offset = 0  # the file was replaced
        handle.seek(offset)
        chunk = handle.read(MAX_CHUNK_BYTES)
    full = len(chunk) == MAX_CHUNK_BYTES
    more = full and offset + len(chunk) < size
    end = chunk.rfind(b"\n") + 1
    if end == 0:
        return [], offset + len(chunk) if full else offset, full, more
    entries = []
    for line in chunk[:end].split(b"\n"):
        try:
            entry = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries, offset + end, False, more


def _time(value: str | None) -> datetime | None:
    try:
        parsed = datetime.fromisoformat((value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else None


def replies(entries: list[dict[str, Any]], parser: Parser, since: str | None) -> list[Reply]:
    """Replies written after recording was turned on, with the parts of one message joined.

    Claude Code writes one line per content block and repeats the token counts on each, so adding
    the lines up would count them several times.
    """
    start = _time(since)
    out: list[Reply] = []
    for entry in entries:
        for reply in parser(entry):
            when = _time(reply.ts)
            if start is not None and (when is None or when < start):
                continue
            last = out[-1] if out else None
            if last is not None and reply.key and last.key == reply.key:
                last.texts += reply.texts
                last.tools += reply.tools
                last.call_ids += reply.call_ids
                last.reasoning += reply.reasoning
                last.reasoning_form = reply.reasoning_form or last.reasoning_form
                last.reasoning_withheld = last.reasoning_withheld or reply.reasoning_withheld
                last.tokens.update(reply.tokens)
                last.stop_reason = reply.stop_reason or last.stop_reason
            else:
                out.append(reply)
    return out
