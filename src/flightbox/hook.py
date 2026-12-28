"""The hook entry point: read one payload from stdin, append what happened to the ledger.

It always exits 0 and prints nothing, so recorded text can never reach the agent through a hook.
If recording fails, the next successful hook writes a visible `recorder_gap` event. With
`config fail-closed on` a failure stops the prompt or tool call instead, where the host allows that.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import sys
import uuid
from collections.abc import Iterable
from typing import Any

from . import anchor, calls, config, filelock, gitinfo, hosts, install, ledger, redact, segments, transcripts

MAX_STDIN_BYTES = 32 * 1024 * 1024
_MAX_PENDING = 200
# seen_input: hash of the latest input of a host without a prompt event. calls: open tool calls. prompts: the current prompt of a session. covered: when it was first recorded.
_STATE_TABLES = ("transcripts", "session_transcripts", "before_hashes", "calls", "prompts", "covered", "seen_input")
# Kinds whose text the preset `minimal` leaves out.
_TEXT_KINDS = frozenset(
    {"user_prompt", "assistant_turn", "tool_pre", "tool_post", "tool_error", "permission_request", "user_answer"}
)
# Quotes inside a JSON string are escaped, so this matches a key and not recorded text.
_EVENT_NAME = re.compile(r'"hook_event_name"\s*:\s*"([A-Za-z]{1,40})"')
_FAIL_CLOSED = "FlightBox could not record this action and fail-closed is on. Run `luna-app-flightbox doctor`."


# ---- state kept between hook runs ------------------------------------------


def _load_state() -> dict[str, Any]:
    try:
        parsed = json.loads(config.state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        parsed = {}
    parsed = parsed if isinstance(parsed, dict) else {}
    state: dict[str, Any] = {
        name: dict(parsed[name]) if isinstance(parsed.get(name), dict) else {} for name in _STATE_TABLES
    }
    state["gap"] = parsed["gap"] if isinstance(parsed.get("gap"), dict) else None
    return state


def _save_state(state: dict[str, Any]) -> None:
    for name in _STATE_TABLES:
        for key in list(state[name])[:-_MAX_PENDING]:
            del state[name][key]
    # Not sorted: dictionaries keep the oldest entries first, and those are dropped above.
    config.atomic_write_text(config.state_path(), json.dumps(state) + "\n", mode=0o600)


def _locked_state() -> Any:
    config.ensure_dirs()
    return filelock.locked(config.data_dir() / "state.lock")


def _note_gap(context: str, exc: BaseException) -> None:
    try:
        with _locked_state():
            state = _load_state()
            gap = state["gap"] or {"at": config.now_iso(), "context": context, "count": 0}
            gap["count"] = int(gap.get("count") or 0) + 1
            gap["detail"] = config.describe_error(exc)[:240]
            state["gap"] = gap
            _save_state(state)
    except Exception:  # noqa: BLE001 - errors.log already has the first failure
        pass


def _flush_gap(cfg: dict[str, Any]) -> None:
    gap = _load_state()["gap"]
    if gap is None:
        return
    ledger.append_event(
        flight_id="system",
        client="flightbox",
        kind="recorder_gap",
        payload={
            "gap_at": gap.get("at"),
            "gap_context": gap.get("context"),
            "gap_count": gap.get("count"),
            "detail": gap.get("detail"),
        },
        meta={"gaps": [{"what": "events", "cause": "recorder_failed"}]},
        cfg=cfg,
    )
    with _locked_state():
        state = _load_state()
        state["gap"] = None
        _save_state(state)


# ---- recording --------------------------------------------------------------


class _Recorder:
    """Writes the records of one hook event with the same metadata, links and redaction."""

    def __init__(self, event: hosts.Event, cfg: dict[str, Any]) -> None:
        self.event = event
        self.cfg = cfg
        git = gitinfo.read_git_meta(event.cwd)
        self.meta: dict[str, Any] = {
            "repo": redact.clean_label(git["repo"]),
            "branch": redact.clean_label(git["branch"]),
            "hook_event": event.name,
        }
        if event.permission_mode:
            self.meta["permission_mode"] = redact.clean_label(event.permission_mode, 40)
        if event.subagent_id:
            self.meta["agent_id"] = redact.clean_label(event.subagent_id, 100)
        if event.parent_flight:
            self.meta["parent_flight"] = event.parent_flight
        self.links: dict[str, str] = {}
        self.turns_found = 0  # assistant messages read from the transcript

    def set_prompt(self, state: dict[str, Any]) -> None:
        """Tie what follows to a prompt: the host's own id, else the latest prompt of this session."""
        known = state["prompts"].get(self.event.flight_id)
        prompt = redact.clean_label(self.event.prompt_id, 100) or known
        if self.event.kind == "user_prompt" and not self.event.prompt_id:
            prompt = f"fb-{uuid.uuid4().hex[:16]}"
        if prompt:
            self.meta["prompt_id"] = prompt
            own = self.event.prompt_id or self.event.kind == "user_prompt"
            self.links["prompt"] = "recorded" if own else "inferred"
            state["prompts"].pop(self.event.flight_id, None)
            state["prompts"][self.event.flight_id] = prompt

    def write(
        self,
        kind: str,
        actor: str,
        payload: dict[str, Any],
        *,
        gaps: Iterable[tuple[str, str]] = (),
        links: dict[str, str] | None = None,
        **meta: Any,
    ) -> None:
        limit = config.max_field_bytes(self.cfg)
        stored, redactions, truncated = redact.prepare_payload(
            {k: v for k, v in payload.items() if v is not None}, max_bytes=limit, salt=config.get_salt()
        )
        missing = [{"what": what, "cause": cause} for what, cause in gaps]
        missing += [{"what": f"rest of {name}", "cause": "cut_at_limit"} for name in stored.get("truncated_fields", [])]
        if not limit and kind in _TEXT_KINDS:
            missing.append({"what": "text", "cause": "left_out_by_setting"})
        extra = {**self.meta, **meta, "links": {**self.links, **(links or {})}, "gaps": missing}
        ledger.append_event(
            flight_id=self.event.flight_id,
            client=self.event.client,
            kind=kind,
            actor=actor,
            meta={**{k: v for k, v in extra.items() if v}, "redactions": redactions, "truncated": truncated},
            payload=stored,
            cfg=self.cfg,
        )

    def checkpoint(self, stage: str) -> None:
        if self.cfg.get("git_checkpoints", True):
            found = gitinfo.git_checkpoint(self.event.cwd)
            gaps = []
            if found.get("skipped"):
                gaps.append(("Git changes", "skipped_for_safety"))
            elif found["head"] and found["dirty"] is None:
                gaps.append(("Git changes", "recorder_failed"))
            self.write("git_checkpoint", "system", {**found, "stage": stage}, gaps=gaps)

    def replies(self, path: str, parser: transcripts.Parser, *, last: bool = False) -> list[tuple[str, str]]:
        """Record what the transcript holds since the last look: replies, reasoning, tokens, decisions.

        Returns the gaps: what will never be read. `last` says that no later look follows.
        """
        with _locked_state():
            state = _load_state()
            seen = state["transcripts"].pop(path, None) or {}
            # Antigravity has no session start to skip old lines at. A long log met for the first time is
            # read from near its end, where the new lines are.
            start = int(seen.get("offset") or 0)
            if not seen and self.event.client == "antigravity":
                start = max(0, _size(path) - transcripts.MAX_CHUNK_BYTES)
            entries, offset, skipped, more = transcripts.read_new(path, start)
            skipped = skipped or (not seen and start > 0)
            found = transcripts.replies(entries, parser, self.cfg.get("enabled_at"))
            turns = [r for r in found if r.kind == "assistant_turn"]
            last_key = turns[-1].key if turns else seen.get("last_key")
            state["transcripts"][path] = {"offset": offset, "last_key": last_key}
            linked = {
                id(r): calls.refused(state["calls"], self.event.flight_id, r.call_ids)
                for r in found
                if r.kind == "permission_decision" and r.facts["decision"] in ("denied", "cancelled")
            }
            _save_state(state)
        for reply in found:
            when = {"host_time": redact.clean_label(reply.ts, 40)}
            if reply.kind in ("permission_decision", "permission_mode"):
                call, link = linked.get(id(reply), (next(iter(reply.call_ids), None), "recorded"))
                self.write(
                    reply.kind,
                    "user" if reply.facts.get("decided_by") == "user" else "system",
                    reply.facts,
                    links={"call": link} if call else {},
                    call_id=redact.clean_label(call, 100),
                    gaps=[
                        (k, "not_reported") for k in ("decision", "decided_by") if reply.facts.get(k) == "not reported"
                    ],
                    **when,
                )
            else:
                # The rest of a message whose first part was recorded already: its tokens were counted then.
                self.reply(
                    reply, continued=reply is found[0] and bool(reply.key) and reply.key == seen.get("last_key"), **when
                )
        self.turns_found = len(turns)
        return [("part of the transcript", "cut_at_limit")] if skipped or (last and more) else []

    def reply(self, reply: transcripts.Reply, *, continued: bool, **meta: Any) -> None:
        gaps = []
        if reply.kind == "assistant_turn" and not continued:
            if reply.reasoning_withheld:
                gaps.append(("reasoning", "withheld_by_host"))
            elif not reply.reasoning:
                gaps.append(("reasoning", "none_reported"))
            if not reply.tokens:
                gaps.append(("tokens", "not_reported"))
        self.write(
            reply.kind,
            "assistant",
            {
                "reasoning": "\n".join(reply.reasoning) or None,
                "reasoning_form": reply.reasoning_form,
                "response": "\n".join(reply.texts) or None,
                "model": reply.model,
                "stop_reason": reply.stop_reason,
                "tool_uses": reply.tools or None,
                "message_id": reply.key or None,
                "continued": True if continued else None,
                "subagent_id": self.event.subagent_id,
                **({} if continued else reply.tokens),
            },
            gaps=gaps,
            calls=[redact.clean_label(c, 100) for c in reply.call_ids[:100]],
            **meta,
        )

    def unfinished_calls(self, *, everything: bool) -> None:
        """A call without a result must not look like a call that did nothing."""
        with _locked_state():
            state = _load_state()
            found = calls.unfinished(state["calls"], self.event.flight_id, everything=everything)
            if found:
                _save_state(state)
        for key, call in found:
            self.write(
                "tool_unfinished",
                "system",
                {"tool_name": call["tool"], "status": "unknown"},
                gaps=[
                    ("tool result", "not_reported"),
                    *([("permission decision", "not_reported")] if call["asked"] else []),
                ],
                call_id=redact.clean_label(key, 100),
                links={"call": "recorded"},
            )

    def coverage(self) -> None:
        """Once per session: what this host lets us record, and whether we saw it from the start."""
        since = str(self.cfg.get("enabled_at"))
        with _locked_state():
            state = _load_state()
            if state["covered"].get(self.event.flight_id) == since:
                return
            state["covered"][self.event.flight_id] = since
            _save_state(state)
        missing_hooks = install.missing_newer_events() if self.event.client == "claude-code" else []
        table, absent = hosts.coverage(self.event.client, missing_hooks)
        gaps = [(what, "not_provided") for what in absent]
        late = self.event.kind != "session_start" or self.event.payload.get("source") in ("resume", "compact")
        if late and self.event.client != "antigravity":  # no session start there: the coverage row says so
            gaps.append(("earlier events of this session", "recording_off"))
        self.write("coverage", "system", {"coverage": table}, gaps=gaps)

    def skip_existing(self, path: str) -> None:
        """A session that starts or resumes: leave out what was written while it was not recorded."""
        with _locked_state():
            state = _load_state()
            state["transcripts"].pop(path, None)
            state["transcripts"][path] = {"offset": _size(path), "last_key": None}
            _save_state(state)


def _size(path: str) -> int:
    with open(path, "rb") as handle:
        return handle.seek(0, 2)


def _remember_transcript(event: hosts.Event) -> None:
    """Copilot names the transcript when a turn stops but not when the session ends."""
    with _locked_state():
        state = _load_state()
        known = state["session_transcripts"].get(event.flight_id)
        if event.transcript and event.transcript != known:
            state["session_transcripts"][event.flight_id] = event.transcript
            _save_state(state)
        elif not event.transcript and isinstance(known, str) and event.kind in ("session_end", "user_prompt"):
            roots = {"claude-code": hosts.claude_root, "antigravity": hosts.antigravity_root}
            root = roots.get(event.client, hosts.copilot_root)()
            event.transcript = transcripts.allowed_path(known, root)


def _new_input(event: hosts.Event) -> bool:
    """For a host without a prompt event: is the latest input one we have not recorded?"""
    digest = hashlib.sha256(event.prompt.encode("utf-8", "replace")).hexdigest()[:32]
    with _locked_state():
        state = _load_state()
        if state["seen_input"].get(event.flight_id) == digest:
            return False
        state["seen_input"].pop(event.flight_id, None)
        state["seen_input"][event.flight_id] = digest
        _save_state(state)
    return True


def _forget_input(flight: str) -> None:
    """The turn is over, so the same text sent again is a new prompt."""
    with _locked_state():
        state = _load_state()
        if state["seen_input"].pop(flight, None) is not None:
            _save_state(state)


def _tool_payload(event: hosts.Event) -> dict[str, Any]:
    path = event.file_path
    payload: dict[str, Any] = {
        "tool_name": event.tool_name,
        "tool_input": event.tool_input,
        "file_path": path,
        "duration_ms": event.duration_ms,
    }
    if event.tool_use_id:
        payload["tool_use_id"] = event.tool_use_id
    if event.kind != "tool_pre":
        payload["tool_output"] = event.tool_output
        payload["status"] = "error" if event.failed else "ok"
        payload["error_type"] = event.error_type if event.failed else None
    if not path or not event.writes_file:
        return payload

    current = gitinfo.hash_workspace_file(path, event.cwd)
    if current.get("outside_workspace"):
        payload["outside_workspace"] = True
        return payload
    key = event.tool_use_id or f"{event.flight_id}:{event.tool_name}:{path}"
    with _locked_state():
        state = _load_state()
        if event.kind == "tool_pre":
            payload["before_sha256"] = current["sha256"]
            payload["size"] = current["size"]
            state["before_hashes"][key] = current["sha256"]
            _save_state(state)
        elif key in state["before_hashes"]:
            before = state["before_hashes"].pop(key)
            payload.update(before_sha256=before, after_sha256=current["sha256"], changed=before != current["sha256"])
            _save_state(state)
        else:
            payload["after_sha256"] = current["sha256"]
    return payload


def _record_call(rec: _Recorder) -> None:
    """A tool call, its permission request, its result or its refusal."""
    event = rec.event
    kind = event.kind
    gaps: list[tuple[str, str]] = []
    call: dict[str, Any] | None = None
    key: str | None
    with _locked_state():
        state = _load_state()
        if kind == "tool_pre":
            key, link = calls.start(state["calls"], event)
        elif kind == "permission_request":
            key, link = calls.ask(state["calls"], event)
        else:
            key, link, call = calls.finish(state["calls"], event)
            if call is None:
                gaps.append(("start of this tool call", "not_reported"))
        _save_state(state)

    if kind == "permission_request":
        # Only observed: FlightBox never answers a permission request.
        payload: dict[str, Any] = {
            "tool_name": event.tool_name,
            "tool_input": event.tool_input,
            "file_path": event.file_path,
            "suggestions": event.payload.get("permission_suggestions"),
        }
    elif kind == "permission_decision":
        payload = {
            "tool_name": event.tool_name,
            "tool_input": event.tool_input,
            "decision": "denied",
            "decided_by": "auto mode",
            "reason": event.reason,
            "source": "hook",
        }
    else:
        payload = _tool_payload(event)
        if event.client == "antigravity" and kind != "tool_pre" and event.tool_output is None:
            gaps.append(("tool result", "not_reported"))
        if call and call["asked"]:
            payload["permission"] = {
                "outcome": "let through",
                "basis": "inferred: the tool ran after the request",
                "decided_by": "not reported",
            }
            gaps.append(("who allowed this tool call", "not_reported"))
    actor = {"tool_pre": "assistant", "permission_request": "assistant", "permission_decision": "system"}.get(
        kind, "tool"
    )
    rec.write(
        kind,
        actor,
        payload,
        gaps=gaps,
        links={"call": link} if key else {},
        call_id=redact.clean_label(key, 100),
        tool_name=redact.clean_label(event.tool_name),
    )


def record(event: hosts.Event, parser: transcripts.Parser, cfg: dict[str, Any]) -> None:
    """Write everything one hook event tells us."""
    _flush_gap(cfg)
    if event.client == "antigravity" and event.kind != "user_prompt" and event.prompt and _new_input(event):
        record(dataclasses.replace(event, kind="user_prompt"), parser, cfg)
    rec = _Recorder(event, cfg)
    kind = event.kind
    if (event.transcript and kind != "subagent_stop") or kind in ("session_end", "user_prompt"):
        _remember_transcript(event)

    if kind == "session_start":
        if event.transcript and event.payload.get("source") != "compact":  # compaction: same session goes on
            rec.skip_existing(event.transcript)
        rec.write(kind, "system", {"cwd": event.cwd, "source": event.payload.get("source")})
        rec.coverage()
        rec.checkpoint(kind)
        return
    rec.coverage()
    if kind == "model_call":
        return

    lost: list[tuple[str, str]] = []
    if kind == "user_prompt":
        # What an interrupted turn left behind belongs to the prompt before this one.
        with _locked_state():
            before = _load_state()["prompts"].get(event.flight_id)
        if before and before != event.prompt_id:
            rec.meta["prompt_id"], rec.links["prompt"] = before, "inferred"
            if event.transcript:
                lost = rec.replies(event.transcript, parser)
            rec.unfinished_calls(everything=False)
    with _locked_state():
        state = _load_state()
        rec.set_prompt(state)
        _save_state(state)

    if kind == "user_prompt":
        # Without a prompt event, where one prompt ends and the next begins is our reading.
        boundary = "inferred" if event.client == "antigravity" else None
        rec.write(kind, "user", {"prompt": event.prompt, "model": event.model}, gaps=lost, prompt_boundary=boundary)
    elif kind in ("tool_pre", "tool_post", "tool_error", "permission_request", "permission_decision"):
        _record_call(rec)
    elif kind == "user_answer":
        rec.write(
            kind,
            "user",
            {
                "server": event.payload.get("mcp_server_name"),
                "decision": event.payload.get("action"),
                "answer": event.payload.get("content"),
            },
        )
    elif kind == "host_config_changed":
        rec.write(kind, "system", {"source": event.payload.get("source"), "file_path": event.payload.get("file_path")})
    elif kind in ("subagent_start", "subagent_stop"):
        if kind == "subagent_stop" and event.transcript:
            lost = rec.replies(event.transcript, parser)
        rec.write(
            kind,
            "assistant",
            {
                "subagent_id": event.subagent_id,
                "subagent_type": event.subagent_type,
                "final_response": event.final_response,
            },
            gaps=lost,
        )
    else:
        gaps = []
        if event.transcript:
            # Antigravity reports no session end, so any stop may be the last look.
            last = kind == "session_end" or event.client == "antigravity"
            gaps += rec.replies(event.transcript, parser, last=last)
        unread = event.client == "antigravity" and not rec.turns_found  # its log format is not documented
        if kind == "turn_stop" and (unread or not event.transcript):
            cause = "not_reported" if event.transcript else "not_provided"
            gaps.append(("replies, reasoning and tokens of this turn", cause))
        rec.unfinished_calls(everything=kind == "session_end")
        payload = {"reason": event.reason, "error_type": event.error_type, "final_response": event.final_response}
        if kind == "session_end":
            rec.write(kind, "system", {**payload, "status": "closed"}, gaps=gaps)
            anchor.write_anchor(cfg=cfg)
        else:
            rec.write(kind, "system", {**payload, "status": "error" if event.failed else "done"}, gaps=gaps)
        rec.checkpoint(kind)
        if event.client == "antigravity" and kind != "session_end":  # no session end to anchor at
            anchor.write_anchor(cfg=cfg)
            if event.idle:
                _forget_input(event.flight_id)


def _read_stdin() -> bytes:
    return sys.stdin.buffer.read(MAX_STDIN_BYTES + 1)  # one byte more shows that it is too large


def run_hook(args: list[str], stdin_text: str | None = None) -> int:
    """`hook <host> [event]`. Always returns 0."""
    name = args[0] if args else ""
    hint = args[1] if len(args) > 1 else None
    kind = hosts.KINDS.get((hint or "").lower(), "")
    cfg: dict[str, Any] = {}
    try:
        host = hosts.HOSTS.get(name)
        cfg = config.load_config()
        if host is None or config.env_bypass() or not cfg["enabled"]:
            return 0
        raw = _read_stdin() if stdin_text is None else stdin_text.encode("utf-8", "replace")
        text = raw.decode("utf-8", "replace")
        # Claude Code names the event only in the payload. `fail-closed` needs it even if the rest cannot be read.
        if not kind and (named := _EVENT_NAME.search(text)):
            kind = hosts.KINDS.get(named[1].lower(), "")
        if len(raw) > MAX_STDIN_BYTES:
            raise ValueError(f"hook payload is larger than {MAX_STDIN_BYTES} bytes")
        payload = json.loads(text)
        if not isinstance(payload, dict):
            raise ValueError("hook payload is not a JSON object")
        kind = kind or hosts.KINDS.get(str(payload.get("hook_event_name") or "").lower(), "")
        event = host.parse(payload, hint)
        if event is not None:
            record(event, host.transcript, cfg)
            # No tool call waits for these.
            if event.kind in ("session_start", "turn_stop", "turn_error", "session_end"):
                segments.pack_finished(limit=1)
    except Exception as exc:  # noqa: BLE001 - a recorder must not break the session it records
        config.log_error(f"hook:{name}:{kind}", exc)
        _note_gap(f"{name}:{kind}", exc)
        response = hosts.deny_response(name, kind, _FAIL_CLOSED) if cfg.get("fail_closed") else None
        if response is not None:
            print(json.dumps(response), flush=True)
    return 0
