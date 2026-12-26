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
    """One assistant message, or with `kind` "session_usage" the totals of a whole session."""

    key: str
    ts: str | None
    model: str | None = None
    texts: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    tokens: dict[str, int] = field(default_factory=dict)
    stop_reason: str | None = None
    kind: str = "assistant_turn"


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


def parse_claude(entry: dict[str, Any]) -> list[Reply]:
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
    return [reply]


def parse_copilot(entry: dict[str, Any]) -> list[Reply]:
    """Copilot CLI: replies carry output tokens; the shutdown event carries totals per model.

    Copilot counts cached tokens inside `inputTokens`; they are taken out so that all hosts agree.
    """
    data = _dict(entry.get("data"))
    ts = _str(entry.get("timestamp"))
    if entry.get("type") == "assistant.message":
        return [
            Reply(
                key=_str(data.get("messageId")) or _str(entry.get("id")) or "",
                ts=ts,
                model=_str(data.get("model")),
                texts=[data["content"]] if _str(data.get("content")) else [],
                tokens=_tokens(data, {"output_tokens": "outputTokens"}),
            )
        ]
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


def read_new(path: str, offset: int) -> tuple[list[dict[str, Any]], int]:
    """JSON objects on the whole lines after `offset`, and the offset to continue from.

    A last line still being written is left for next time. A line longer than the chunk is skipped.
    """
    with open(path, "rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        if size < offset:
            offset = 0  # the file was replaced
        handle.seek(offset)
        chunk = handle.read(MAX_CHUNK_BYTES)
    end = chunk.rfind(b"\n") + 1
    if end == 0:
        return [], offset + len(chunk) if len(chunk) == MAX_CHUNK_BYTES else offset
    entries = []
    for line in chunk[:end].split(b"\n"):
        try:
            entry = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries, offset + end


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
                last.tokens.update(reply.tokens)
                last.stop_reason = reply.stop_reason or last.stop_reason
            else:
                out.append(reply)
    return out
