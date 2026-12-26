"""Put the events of a session back together: prompt, reasoning, tool call, permission, result, files.

The ledger lists events in the order in which they were stored, and replies arrive late because they
are read from the transcript at the end of a turn. Here everything stands under what led to it.

Each link is either `recorded` (the host gave the same id to both events) or `inferred` (only session,
input or time connect them). Inferred links are marked, because one thing after another does not prove
that the first caused the second.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from . import ledger

CAUSES = {
    "not_provided": "the host does not provide it",
    "not_reported": "the host did not report it",
    "none_reported": "the host reported none",
    "withheld_by_host": "the host says it exists but leaves it out",
    "cut_at_limit": "cut at the size limit",
    "left_out_by_setting": "left out by the preset `minimal`",
    "skipped_for_safety": "left out, because reading it could start a program from the repository",
    "recording_off": "recording was off",
    "recorder_failed": "recording failed",
}
_CALL_KINDS = ("tool_pre", "permission_request", "permission_decision", "tool_post", "tool_error", "tool_unfinished")
_INFERRED = " [inferred link]"


@dataclass
class Line:
    depth: int
    seq: int
    text: str


def gap_text(gap: dict[str, str]) -> str:
    return f"{gap['what']}: {CAUSES.get(gap['cause'], gap['cause'])}"


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _show(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)


def _time(rec: dict[str, Any]) -> str:
    return str(_dict(rec.get("meta")).get("host_time") or rec.get("ts") or "")


def _gaps(rec: dict[str, Any], depth: int) -> list[Line]:
    return [Line(depth, rec["seq"], f"GAP {gap_text(g)}") for g in ledger.gaps_of(rec)]


def _call_line(rec: dict[str, Any], depth: int) -> list[Line]:
    payload, meta = _dict(rec.get("payload")), _dict(rec.get("meta"))
    seq, kind = rec["seq"], rec["kind"]
    mark = _INFERRED if _dict(meta.get("links")).get("call") == "inferred" else ""
    if kind == "permission_request":
        mode = f" (mode {meta['permission_mode']})" if meta.get("permission_mode") else ""
        text = f"permission needed{mode}"
    elif kind == "permission_decision":
        text = f"permission {payload.get('decision') or 'decided'}, by {payload.get('decided_by') or 'not shown'}"
        why = payload.get("reason") or payload.get("feedback")
        text += f": {_show(why)}" if why else ""
    elif kind == "tool_unfinished":
        text = "no result"
    else:
        took = f" in {payload['duration_ms']} ms" if "duration_ms" in payload else ""
        text = f"{'error' if kind == 'tool_error' else 'result'}{took}"
        if payload.get("tool_output") is not None:
            text += f": {_show(payload['tool_output'])}"
    lines = [Line(depth, seq, text + mark)]
    if _dict(payload.get("permission")).get("outcome"):
        lines.append(Line(depth, seq, "permission let through [inferred: the tool ran after the request]"))
    if payload.get("after_sha256") or payload.get("before_sha256"):
        change = {True: "changed", False: "unchanged"}.get(payload.get("changed"), "recorded")  # type: ignore[arg-type]
        if kind != "tool_pre":
            before, after = (str(payload.get(k) or "none")[:12] for k in ("before_sha256", "after_sha256"))
            lines.append(Line(depth, seq, f"file {change}: {_show(payload.get('file_path'))} ({before} to {after})"))
    return lines + _gaps(rec, depth)


def _call(events: list[dict[str, Any]], depth: int) -> list[Line]:
    first = next((e for e in events if e["kind"] == "tool_pre"), events[0])
    payload, meta = _dict(first.get("payload")), _dict(first.get("meta"))
    name = payload.get("tool_name") or meta.get("tool_name") or "tool"
    given = payload.get("tool_input")
    agent = f" (subagent {meta['agent_id']})" if meta.get("agent_id") else ""
    lines = [Line(depth, first["seq"], f"CALL {name}{agent}" + (f" {_show(given)}" if given is not None else ""))]
    for rec in events:
        lines += _gaps(rec, depth + 1) if rec["kind"] == "tool_pre" else _call_line(rec, depth + 1)
    return lines


def _other(rec: dict[str, Any], depth: int) -> list[Line]:
    payload, kind = _dict(rec.get("payload")), rec["kind"]
    if kind == "git_checkpoint":
        if not payload.get("changed_files_count"):
            return _gaps(rec, depth)
        names = _show(payload.get("changed_files") or payload["changed_files_count"])
        text = f"GIT uncommitted changes at {payload.get('stage')}: {names}{_INFERRED}"
    else:
        keep = ("message", "reason", "error_type", "source", "file_path", "decision", "answer", "subagent_type",
                "final_response", "from_mode", "to_mode")  # fmt: skip
        parts = [f"{k} {_show(payload[k])}" for k in keep if payload.get(k) is not None]
        text = kind.replace("_", " ").upper() + (f" {', '.join(parts)}" if parts else "")
    return [Line(depth, rec["seq"], text), *_gaps(rec, depth + 1)]


def _reply(rec: dict[str, Any], depth: int) -> list[Line]:
    payload, seq = _dict(rec.get("payload")), rec["seq"]
    lines = []
    if payload.get("reasoning"):
        lines.append(Line(depth, seq, f"REASONING ({payload.get('reasoning_form')}) {_show(payload['reasoning'])}"))
    if payload.get("response"):
        lines.append(Line(depth, seq, f"REPLY {_show(payload['response'])}"))
    if not lines:
        lines.append(Line(depth, seq, "REPLY without text"))
    return lines + _gaps(rec, depth + 1)


def tell(events: list[dict[str, Any]], around: int | None = None) -> list[Line]:
    """The lines of one session, oldest prompt first. `around` keeps only the prompt that led to that event."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for rec in events:
        groups.setdefault(str(_dict(rec.get("meta")).get("prompt_id") or ""), []).append(rec)
    lines: list[Line] = []
    for prompt_id, group in groups.items():
        if around is not None and all(rec["seq"] != around for rec in group):
            continue
        lines += _group(prompt_id, group)
    return lines


def _group(prompt_id: str, group: list[dict[str, Any]]) -> list[Line]:
    call_events: dict[str, list[dict[str, Any]]] = {}
    for rec in group:
        if rec["kind"] in _CALL_KINDS:
            call_events.setdefault(str(_dict(rec.get("meta")).get("call_id") or f"#{rec['seq']}"), []).append(rec)

    prompt = next((rec for rec in group if rec["kind"] == "user_prompt"), None)
    if prompt:
        words = _dict(prompt.get("payload")).get("prompt")
        lines = [Line(0, prompt["seq"], f"PROMPT {_show(words) if words else '(not shown)'}"), *_gaps(prompt, 1)]
    else:
        lines = [Line(0, group[0]["seq"], "PROMPT not recorded" if prompt_id else "OUTSIDE ANY PROMPT")]

    # Replies and everything that no reply claims, in the order in which it happened.
    top: list[tuple[str, int, list[Line]]] = []
    claimed: set[str] = set()
    for rec in group:
        if rec["kind"] == "assistant_turn":
            block = _reply(rec, 1)
            for call_id in _dict(rec.get("meta")).get("calls") or []:
                if call_id in call_events and call_id not in claimed:
                    claimed.add(call_id)
                    block += _call(call_events[call_id], 2)
            top.append((_time(rec), rec["seq"], block))
        elif rec is not prompt and rec["kind"] not in _CALL_KINDS:
            top.append((_time(rec), rec["seq"], _other(rec, 1)))
    for call_id, found in call_events.items():
        if call_id not in claimed:
            block = _call(found, 1)
            block[0].text += " [not linked to a reply, placed by time]"
            top.append((_time(found[0]), found[0]["seq"], block))
    for _, _, block in sorted(top, key=lambda item: item[:2]):
        lines += block
    return lines
