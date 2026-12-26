"""The hook entry point: read one payload from stdin, append what happened to the ledger.

It always exits 0 and prints nothing, so recorded text can never reach the agent through a hook.
If recording fails, the next successful hook writes a visible `recorder_gap` event. With
`config fail-closed on` a failure stops the prompt or tool call instead, where the host allows that.
"""

from __future__ import annotations

import json
import sys
from typing import Any

from . import anchor, config, filelock, gitinfo, hosts, ledger, redact, transcripts

MAX_STDIN_BYTES = 32 * 1024 * 1024
_MAX_PENDING = 200
_FAIL_CLOSED = "flightbox could not record this action and fail-closed is on. Run `flightbox doctor`."


# ---- state kept between hook runs ------------------------------------------


def _load_state() -> dict[str, Any]:
    try:
        parsed = json.loads(config.state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        parsed = {}
    parsed = parsed if isinstance(parsed, dict) else {}
    state: dict[str, Any] = {
        name: dict(parsed[name]) if isinstance(parsed.get(name), dict) else {}
        for name in ("transcripts", "session_transcripts", "before_hashes")
    }
    state["gap"] = parsed["gap"] if isinstance(parsed.get("gap"), dict) else None
    return state


def _save_state(state: dict[str, Any]) -> None:
    for name in ("transcripts", "session_transcripts", "before_hashes"):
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
        cfg=cfg,
    )
    with _locked_state():
        state = _load_state()
        state["gap"] = None
        _save_state(state)


# ---- recording --------------------------------------------------------------


class _Recorder:
    """Writes the records of one hook event with the same metadata and redaction."""

    def __init__(self, event: hosts.Event, cfg: dict[str, Any]) -> None:
        self.event = event
        self.cfg = cfg
        git = gitinfo.read_git_meta(event.cwd)
        self.meta = {
            "repo": redact.clean_label(git["repo"]),
            "branch": redact.clean_label(git["branch"]),
            "hook_event": event.name,
        }

    def write(self, kind: str, actor: str, payload: dict[str, Any], **meta: Any) -> None:
        stored, redactions, truncated = redact.prepare_payload(
            {k: v for k, v in payload.items() if v is not None},
            max_bytes=config.max_field_bytes(self.cfg),
            salt=config.get_salt(),
        )
        ledger.append_event(
            flight_id=self.event.flight_id,
            client=self.event.client,
            kind=kind,
            actor=actor,
            meta={**self.meta, **meta, "redactions": redactions, "truncated": truncated},
            payload=stored,
            cfg=self.cfg,
        )

    def checkpoint(self, stage: str) -> None:
        if self.cfg.get("git_checkpoints", True):
            self.write("git_checkpoint", "system", {**gitinfo.git_checkpoint(self.event.cwd), "stage": stage})

    def replies(self, path: str, parser: transcripts.Parser) -> None:
        """Record what the assistant wrote since the last look at this transcript."""
        with _locked_state():
            state = _load_state()
            seen = state["transcripts"].pop(path, None) or {}
            entries, offset = transcripts.read_new(path, int(seen.get("offset") or 0))
            found = transcripts.replies(entries, parser, self.cfg.get("enabled_at"))
            last_key = found[-1].key if found else seen.get("last_key")
            state["transcripts"][path] = {"offset": offset, "last_key": last_key}
            _save_state(state)
        for index, reply in enumerate(found):
            # The rest of a message whose first part was recorded already: its tokens were counted then.
            continued = index == 0 and bool(reply.key) and reply.key == seen.get("last_key")
            self.write(
                reply.kind,
                "assistant",
                {
                    "response": "\n".join(reply.texts) or None,
                    "model": reply.model,
                    "stop_reason": reply.stop_reason,
                    "tool_uses": reply.tools or None,
                    "message_id": reply.key or None,
                    "continued": True if continued else None,
                    "subagent_id": self.event.subagent_id,
                    **({} if continued else reply.tokens),
                },
            )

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
        elif not event.transcript and isinstance(known, str) and event.kind == "session_end":
            root = hosts.claude_root() if event.client == "claude-code" else hosts.copilot_root()
            event.transcript = transcripts.allowed_path(known, root)


def _tool_payload(event: hosts.Event) -> dict[str, Any]:
    path = event.file_path
    payload: dict[str, Any] = {"tool_name": event.tool_name, "tool_input": event.tool_input, "file_path": path}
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


def record(event: hosts.Event, parser: transcripts.Parser, cfg: dict[str, Any]) -> None:
    """Write everything one hook event tells us."""
    _flush_gap(cfg)
    rec = _Recorder(event, cfg)
    kind = event.kind
    if event.transcript and kind != "subagent_stop" or kind == "session_end":
        _remember_transcript(event)

    if kind == "session_start":
        if event.transcript and event.payload.get("source") != "compact":  # compaction: same session goes on
            rec.skip_existing(event.transcript)
        rec.write(kind, "system", {"cwd": event.cwd, "source": event.payload.get("source")})
        rec.checkpoint(kind)
    elif kind == "user_prompt":
        rec.write(kind, "user", {"prompt": event.prompt})
    elif kind in ("tool_pre", "tool_post", "tool_error"):
        payload = _tool_payload(event)
        actor = "assistant" if kind == "tool_pre" else "tool"
        rec.write(kind, actor, payload, tool_name=redact.clean_label(event.tool_name))
    elif kind in ("subagent_start", "subagent_stop"):
        if kind == "subagent_stop" and event.transcript:
            rec.replies(event.transcript, parser)
        rec.write(
            kind,
            "assistant",
            {
                "subagent_id": event.subagent_id,
                "subagent_type": event.subagent_type,
                "final_response": event.final_response,
            },
        )
    else:
        if event.transcript:
            rec.replies(event.transcript, parser)
        payload = {"reason": event.reason, "error_type": event.error_type, "final_response": event.final_response}
        if kind == "session_end":
            rec.write(kind, "system", {**payload, "status": "closed"})
            anchor.write_anchor(cfg=cfg)
        else:
            rec.write(kind, "system", {**payload, "status": "error" if event.failed else "done"})
        rec.checkpoint(kind)


def _read_stdin() -> str:
    raw = sys.stdin.buffer.read(MAX_STDIN_BYTES + 1)
    if len(raw) > MAX_STDIN_BYTES:
        raise ValueError(f"hook payload is larger than {MAX_STDIN_BYTES} bytes")
    return raw.decode("utf-8", "replace")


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
        payload = json.loads(_read_stdin() if stdin_text is None else stdin_text)
        if not isinstance(payload, dict):
            raise ValueError("hook payload is not a JSON object")
        kind = kind or hosts.KINDS.get(str(payload.get("hook_event_name") or "").lower(), "")
        event = host.parse(payload, hint)
        if event is not None:
            record(event, host.transcript, cfg)
    except Exception as exc:  # noqa: BLE001 - a recorder must not break the session it records
        config.log_error(f"hook:{name}:{kind}", exc)
        _note_gap(f"{name}:{kind}", exc)
        response = hosts.deny_response(name, kind, _FAIL_CLOSED) if cfg.get("fail_closed") else None
        if response is not None:
            print(json.dumps(response), flush=True)
    return 0
