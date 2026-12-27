"""Append-only segmented JSONL hash-chain ledger, pins, ring-buffer retention, and SQLite index."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, BinaryIO

from . import config, filelock, redact, segments

GENESIS = "0" * 64
RECORD_VERSION = 1

_INDEX_SCHEMA = """
CREATE TABLE IF NOT EXISTS flights (
  flight_id   TEXT PRIMARY KEY,
  client      TEXT NOT NULL,
  repo        TEXT,
  branch      TEXT,
  username    TEXT,
  started_at  TEXT NOT NULL,
  ended_at    TEXT NOT NULL,
  event_count INTEGER NOT NULL DEFAULT 0,
  tool_count  INTEGER NOT NULL DEFAULT 0,
  error_count INTEGER NOT NULL DEFAULT 0,
  status      TEXT NOT NULL DEFAULT 'open',
  pinned      INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS events (
  seq          INTEGER PRIMARY KEY,
  segment      TEXT NOT NULL,
  event_id     TEXT NOT NULL UNIQUE,
  flight_id    TEXT NOT NULL,
  ts           TEXT NOT NULL,
  client       TEXT NOT NULL,
  kind         TEXT NOT NULL,
  actor        TEXT NOT NULL,
  repo         TEXT,
  tool_name    TEXT,
  status       TEXT,
  summary      TEXT,
  search_text  TEXT,
  tags_json    TEXT,
  payload_hash TEXT NOT NULL,
  event_hash   TEXT NOT NULL,
  chain_hash   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_events_flight ON events(flight_id, seq);
CREATE INDEX IF NOT EXISTS ix_events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS ix_events_kind ON events(kind);
CREATE TABLE IF NOT EXISTS gaps (
  seq           INTEGER NOT NULL,
  flight_id     TEXT NOT NULL,
  what          TEXT NOT NULL,
  cause         TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS file_touches (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  seq           INTEGER NOT NULL,
  flight_id     TEXT NOT NULL,
  ts            TEXT NOT NULL,
  path          TEXT NOT NULL,
  tool_name     TEXT,
  phase         TEXT,
  before_sha256 TEXT,
  after_sha256  TEXT
);
CREATE INDEX IF NOT EXISTS ix_files_flight ON file_touches(flight_id, seq);
CREATE INDEX IF NOT EXISTS ix_files_path ON file_touches(path);
"""


def canonical_json(obj: Any) -> str:
    """Deterministic ASCII JSON serialization without insignificant whitespace."""
    return json.dumps(obj, sort_keys=True, ensure_ascii=True, separators=(",", ":"))


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compute_payload_hash(payload: dict[str, Any]) -> str:
    return sha256_text(canonical_json(payload))


def compute_event_hash(rec: dict[str, Any]) -> str:
    envelope = [
        rec["v"],
        rec["seq"],
        rec["ts"],
        rec["event_id"],
        rec["flight_id"],
        rec["client"],
        rec["kind"],
        rec["actor"],
        rec["meta"],
        rec["payload_hash"],
    ]
    return sha256_text(canonical_json(envelope))


def compute_chain_hash(prev_hash: str, event_hash: str) -> str:
    return hashlib.sha256(f"{prev_hash}\n{event_hash}".encode("ascii")).hexdigest()


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _parse_iso(ts: str | None) -> datetime | None:
    if not isinstance(ts, str) or not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def list_segments() -> list[segments.Segment]:
    """Every record file, packed or not, oldest first."""
    return segments.list_all()


def _active_path() -> Path:
    """The file new records go to."""
    plain = segments.list_plain()
    if plain:
        return config.segments_dir() / plain[-1].name
    packed = segments.list_all()
    return config.segments_dir() / segments.file_name(packed[-1].number + 1 if packed else 1)


def read_checkpoints() -> list[dict[str, Any]]:
    """Read pruning checkpoints from checkpoints.jsonl."""
    path = config.checkpoints_path()
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if (
            isinstance(obj, dict)
            and _is_int(obj.get("pruned_from_seq"))
            and _is_int(obj.get("pruned_through_seq"))
            and isinstance(obj.get("chain_hash"), str)
        ):
            out.append(obj)
    return out


def _append_bytes(path: Path, data: bytes) -> None:
    """Append to an owner-only file and flush it to disk before returning."""
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "ab") as handle:
        if sys.platform != "win32":
            os.fchmod(handle.fileno(), 0o600)
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def _append_checkpoint(entry: dict[str, Any]) -> None:
    config.ensure_dirs()
    _append_bytes(config.checkpoints_path(), ("\n" + canonical_json(entry) + "\n").encode("utf-8"))


def _last_record(fh: BinaryIO) -> dict[str, Any] | None:
    """The last intact record of a segment, however long its line is.

    Damaged lines are passed over so recording can go on; `verify` still stops at them.
    """
    window = 64 * 1024
    size = fh.seek(0, os.SEEK_END)
    while True:
        start = max(0, size - window)
        fh.seek(start)
        lines = fh.read(size - start).split(b"\n")
        for line in reversed(lines if start == 0 else lines[1:]):  # the first line may be cut in half
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict) and _is_int(rec.get("seq")) and isinstance(rec.get("chain_hash"), str):
                return rec
        if start == 0:
            return None
        window *= 4


def _repair_torn_tail_locked(path: Path) -> dict[str, Any] | None:
    """Move aside a half-written last line, left by a crash or a full disk, so recording can go on.

    Returns what was moved; the caller records it in the chain, so the repair itself is visible.
    """
    if not path.is_file():
        return None
    data = b""
    with path.open("rb+") as fh:
        size = fh.seek(0, os.SEEK_END)
        if size == 0:
            return None
        fh.seek(size - 1)
        if fh.read(1) == b"\n":
            return None
        fh.seek(0)
        whole = fh.read()
        keep = whole.rfind(b"\n") + 1
        data = whole[keep:]
        torn = config.data_dir() / f"torn-{uuid.uuid4().hex[:12]}.bin"
        _append_bytes(torn, data)
        fh.truncate(keep)
        fh.flush()
        os.fsync(fh.fileno())
    return {
        "gap_context": "torn_write",
        "torn_bytes": len(data),
        "torn_sha256": hashlib.sha256(data).hexdigest(),
        "torn_file": torn.name,
    }


def _read_segment_records(seg: segments.Segment) -> list[dict[str, Any]]:
    with seg.open() as fh:
        found = [json.loads(line) for line in fh if line.strip()]
    return [rec for rec in found if isinstance(rec, dict)]


def iter_all_records() -> list[tuple[str, dict[str, Any]]]:
    """Read `(segment_name, record)` pairs across all segments in order."""
    items: list[tuple[str, dict[str, Any]]] = []
    for seg in list_segments():
        for rec in _read_segment_records(seg):
            items.append((seg.name, rec))
    return items


def ledger_head() -> tuple[int, str]:
    """Return `(last_seq, last_chain_hash)` across segments/checkpoints."""
    for listed in (segments.list_plain, segments.list_all):  # the zips are almost never needed
        for seg in reversed(listed()):
            with seg.open() as fh:
                rec = _last_record(fh)
            if rec is not None:
                return int(rec["seq"]), str(rec["chain_hash"])
    cps = read_checkpoints()
    if cps:
        last = cps[-1]
        return int(last["pruned_through_seq"]), str(last["chain_hash"])
    return 0, GENESIS


# ---- pins / legal hold -----------------------------------------------------


def load_pins() -> dict[str, Any]:
    """Load `pins.json` containing pinned flights and tags."""
    path = config.pins_path()
    empty: dict[str, Any] = {"flights": {}, "tags": {}}
    if not path.is_file():
        return empty
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty
    if not isinstance(parsed, dict):
        return empty
    flights = parsed.get("flights")
    tags = parsed.get("tags")
    return {
        "flights": dict(flights) if isinstance(flights, dict) else {},
        "tags": dict(tags) if isinstance(tags, dict) else {},
    }


def save_pins(pins: dict[str, Any]) -> None:
    config.ensure_dirs()
    config.atomic_write_text(
        config.pins_path(),
        json.dumps(pins, indent=2, sort_keys=True) + "\n",
        mode=0o600,
    )


def _flight_tags_set(rec: dict[str, Any]) -> set[str]:
    meta = rec.get("meta")
    if not isinstance(meta, dict):
        return set()
    tags = meta.get("tags")
    if isinstance(tags, list):
        return {str(t) for t in tags if isinstance(t, str)}
    return set()


# ---- SQLite index ----------------------------------------------------------


def _precreate_private(target: Path) -> None:
    """Create a new database file as 0600 before SQLite opens it (POSIX only)."""
    if sys.platform != "win32" and not target.exists():
        fd = os.open(str(target), os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0), 0o600)
        os.close(fd)


def _open_rw_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    _precreate_private(db_path)
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(_INDEX_SCHEMA)
        if sys.platform != "win32":
            for candidate in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
                with contextlib.suppress(OSError):
                    os.chmod(candidate, 0o600)
        return conn
    except BaseException:
        conn.close()
        raise


def _open_ro_db(db_path: Path) -> sqlite3.Connection | None:
    if not db_path.is_file():
        return None
    try:
        return sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
    except sqlite3.Error:
        return None


def _as_dict(val: Any) -> dict[str, Any]:
    return val if isinstance(val, dict) else {}


# What `search` looks through. The full text stays in the segments; the index must not double the disk use.
_SEARCH_KEYS = (
    "prompt", "response", "reasoning", "feedback", "decision", "decided_by", "final_response", "message", "reason", "file_path", "tool_input", "tool_output",
    "error_type", "branch",
)  # fmt: skip
_SEARCH_CHARS = 2000


def _summarize_record(rec: dict[str, Any]) -> tuple[str | None, str | None, str, str]:
    """Return `(tool_name, status, summary, search_text)` from a canonical event record."""
    kind = str(rec.get("kind") or "")
    payload = _as_dict(rec.get("payload"))
    meta = _as_dict(rec.get("meta"))
    tool_name = payload.get("tool_name") or meta.get("tool_name")
    tool_s = str(tool_name) if isinstance(tool_name, str) and tool_name else None
    status = payload.get("status") or meta.get("status")
    status_s = str(status) if isinstance(status, str) and status else None

    parts: list[str] = [kind]
    for key in _SEARCH_KEYS:
        val = payload.get(key)
        if val:
            parts.append((val if isinstance(val, str) else canonical_json(val))[:_SEARCH_CHARS])
    if tool_s:
        parts.insert(1, tool_s)
    summary = " | ".join(p[:200] for p in parts[1:3])[:240] if len(parts) > 1 else kind
    search_text = " ".join(parts)
    return tool_s, status_s, summary, search_text


def gaps_of(rec: dict[str, Any]) -> list[dict[str, str]]:
    """What this event says is missing. It is part of `meta`, so the hash chain covers it."""
    found = _as_dict(rec.get("meta")).get("gaps")
    return [
        {"what": str(g.get("what")), "cause": str(g.get("cause"))}
        for g in (found if isinstance(found, list) else [])
        if isinstance(g, dict)
    ]


def _index_record(conn: sqlite3.Connection, seg_name: str, rec: dict[str, Any], pinned_flights: set[str]) -> None:
    seq = int(rec["seq"])
    fid = str(rec["flight_id"])
    ts = str(rec["ts"])
    client = str(rec["client"])
    kind = str(rec["kind"])
    actor = str(rec["actor"])
    meta = _as_dict(rec.get("meta"))
    payload = _as_dict(rec.get("payload"))
    repo = meta.get("repo") or payload.get("repo")
    branch = meta.get("branch") or payload.get("branch")
    username = meta.get("username")
    tool_name, status, summary, search_text = _summarize_record(rec)
    raw_tags = meta.get("tags")
    tags = raw_tags if isinstance(raw_tags, list) else []

    conn.execute(
        """INSERT OR REPLACE INTO events
           (seq, segment, event_id, flight_id, ts, client, kind, actor, repo,
            tool_name, status, summary, search_text, tags_json, payload_hash, event_hash, chain_hash)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            seq,
            seg_name,
            str(rec["event_id"]),
            fid,
            ts,
            client,
            kind,
            actor,
            str(repo) if repo else None,
            tool_name,
            status,
            summary,
            search_text,
            json.dumps(tags),
            str(rec["payload_hash"]),
            str(rec["event_hash"]),
            str(rec["chain_hash"]),
        ),
    )

    conn.executemany("INSERT INTO gaps VALUES (?,?,?,?)", [(seq, fid, g["what"], g["cause"]) for g in gaps_of(rec)])

    is_tool = 1 if kind in {"tool_pre", "tool_post", "tool_error"} else 0
    is_err = 1 if (kind in {"tool_error", "turn_error", "error", "recorder_gap"} or status == "error") else 0
    flight_status = "closed" if kind in {"session_end", "flight_end"} else ("error" if is_err else "open")
    pinned = 1 if fid in pinned_flights else 0

    existing = conn.execute("SELECT status, pinned FROM flights WHERE flight_id=?", (fid,)).fetchone()
    if existing is None:
        conn.execute(
            """INSERT INTO flights
               (flight_id, client, repo, branch, username, started_at, ended_at,
                event_count, tool_count, error_count, status, pinned)
               VALUES (?,?,?,?,?,?,?,1,?,?,?,?)""",
            (fid, client, repo, branch, username, ts, ts, is_tool, is_err, flight_status, pinned),
        )
    else:
        next_status = "closed" if flight_status == "closed" else existing[0]
        next_pinned = max(pinned, int(existing[1]))
        if kind == "pin_added":
            next_pinned = 1
        elif kind == "pin_removed":
            next_pinned = 1 if fid in pinned_flights else 0
        conn.execute(
            """UPDATE flights
               SET repo=COALESCE(?, repo),
                   branch=COALESCE(?, branch),
                   username=COALESCE(?, username),
                   ended_at=?,
                   event_count=event_count+1,
                   tool_count=tool_count+?,
                   error_count=error_count+?,
                   status=?,
                   pinned=?
               WHERE flight_id=?""",
            (repo, branch, username, ts, is_tool, is_err, next_status, next_pinned, fid),
        )

    fpath = payload.get("file_path")
    if (
        isinstance(fpath, str)
        and fpath
        and (
            payload.get("before_sha256")
            or payload.get("after_sha256")
            or kind in {"tool_pre", "tool_post", "file_touch"}
        )
    ):
        phase = "post" if "after_sha256" in payload or kind == "tool_post" else "pre"
        conn.execute(
            """INSERT INTO file_touches
               (seq, flight_id, ts, path, tool_name, phase, before_sha256, after_sha256)
               VALUES (?,?,?,?,?,?,?,?)""",
            (
                seq,
                fid,
                ts,
                fpath,
                tool_name,
                phase,
                payload.get("before_sha256"),
                payload.get("after_sha256"),
            ),
        )


def _rebuild_index_unlocked() -> dict[str, Any]:
    config.ensure_dirs()
    db_path = config.index_db_path()
    pins = load_pins()
    pinned_flights = set(pins["flights"].keys())
    fd, tmp_name = tempfile.mkstemp(dir=str(db_path.parent), prefix=".index-", suffix=".db")
    os.close(fd)
    tmp_path = Path(tmp_name)
    count = 0
    try:
        conn = _open_rw_db(tmp_path)
        try:
            with conn:
                for seg in list_segments():
                    for rec in _read_segment_records(seg):
                        _index_record(conn, seg.name, rec, pinned_flights)
                        count += 1
        finally:
            conn.close()
        if sys.platform != "win32":
            os.chmod(tmp_path, 0o600)
        for suffix in ("-wal", "-shm"):
            with contextlib.suppress(OSError):
                db_path.with_name(db_path.name + suffix).unlink()
        os.replace(tmp_path, db_path)
    finally:
        if tmp_path.exists():
            with contextlib.suppress(OSError):
                tmp_path.unlink()
    return {"events_indexed": count, "db_path": str(db_path)}


def reindex() -> dict[str, Any]:
    """Rebuild SQLite index.db atomically from canonical JSONL segments."""
    config.ensure_dirs()
    with filelock.locked(config.lock_path()):
        return _rebuild_index_unlocked()


def _index_current(db_path: Path) -> bool:
    """True if the index holds every record that is on disk; a hook may have skipped an update."""
    conn = _open_ro_db(db_path)
    if conn is None:
        return False
    try:
        count, last = conn.execute("SELECT COUNT(*), COALESCE(MAX(seq), 0) FROM events").fetchone()
        conn.execute("SELECT COUNT(*) FROM flights").fetchone()
    except sqlite3.Error:
        return False
    finally:
        conn.close()
    removed = {(c["pruned_from_seq"], c["pruned_through_seq"]) for c in read_checkpoints()}
    head = ledger_head()[0]
    on_disk = head - sum(end - start + 1 for start, end in removed)
    return bool(last == head and count == on_disk)


def _ensure_index_conn() -> sqlite3.Connection:
    db_path = config.index_db_path()
    if not _index_current(db_path):
        reindex()
    conn = _open_ro_db(db_path)
    if conn is None:  # pragma: no cover - guarded by reindex
        raise OSError("unable to open index.db")
    return conn


# ---- append & ring-buffer rotation -----------------------------------------


def _write_record_locked(
    *,
    seg_path: Path,
    seq: int,
    prev_hash: str,
    ts: str,
    flight_id: str,
    client: str,
    kind: str,
    actor: str,
    meta: dict[str, Any],
    payload: dict[str, Any],
) -> dict[str, Any]:
    payload_hash = compute_payload_hash(payload)
    rec: dict[str, Any] = {
        "v": RECORD_VERSION,
        "seq": seq,
        "ts": ts,
        "event_id": uuid.uuid4().hex[:16],
        "flight_id": flight_id,
        "client": client,
        "kind": kind,
        "actor": actor,
        "meta": meta,
        "payload_hash": payload_hash,
        "prev_hash": prev_hash,
        "payload": payload,
    }
    rec["event_hash"] = compute_event_hash(rec)
    rec["chain_hash"] = compute_chain_hash(prev_hash, rec["event_hash"])
    line = canonical_json(rec) + "\n"
    _append_bytes(seg_path, line.encode("utf-8"))
    return rec


def _best_effort_index(seg_name: str, rec: dict[str, Any], pinned_flights: set[str]) -> None:
    try:
        conn = _open_rw_db(config.index_db_path())
        try:
            with conn:
                _index_record(conn, seg_name, rec, pinned_flights)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        config.log_error("index_update", exc)


def _mentions_pinned(fh: BinaryIO, pins: dict[str, Any]) -> bool:
    """True if a pinned flight or tag has a record in this segment. Only lines that mention one are parsed."""
    flights, tags = set(pins["flights"]), set(pins["tags"])
    needles = [json.dumps(name).encode("ascii") for name in flights | tags]
    for line in fh if needles else ():
        if any(n in line for n in needles):
            rec = json.loads(line)
            if str(rec.get("flight_id")) in flights or _flight_tags_set(rec) & tags:
                return True
    return False


def _prune_segments_locked(*, max_mb: int | None, max_days: int | None, dry_run: bool) -> dict[str, Any]:
    """Remove old sealed segments. The caller holds the ledger lock and the pack lock.

    Only segments that may be over a limit are read, so this stays cheap in a hook.
    """
    result: dict[str, Any] = {
        "dry_run": dry_run,
        "removed_segments": [],
        "freed_bytes": 0,
        "skipped_pinned": 0,
        "checkpoints": [],
    }
    unreadable: list[str] = []
    segs = segments.list_all(unreadable)
    for text in unreadable:
        config.log_error("prune", text)  # kept as evidence
    pins = load_pins()
    remaining = sum(s.size for s in segs)
    cap = max_mb * 1024 * 1024 if max_mb else None
    cutoff = datetime.now(timezone.utc) - timedelta(days=max_days) if max_days else None
    doomed: list[segments.Segment] = []
    checkpoints: dict[int, dict[str, Any]] = {}

    for seg in segs[:-1]:  # never the active segment
        over_cap = cap is not None and remaining > cap
        if not over_cap and cutoff is None:
            break
        try:
            fh = seg.open()
        except (OSError, ValueError) as exc:
            config.log_error("prune", exc)  # damaged inside its zip: kept as evidence
            continue
        with fh:
            last = _last_record(fh)
            # Every segment is sealed when the next one opens, so the seal's time is the newest in it.
            when = _parse_iso(last.get("ts")) if last else None
            if cutoff is not None and when is not None and when >= cutoff:
                cutoff = None  # the segments after this one are newer still
            over_age = cutoff is not None and when is not None
            if not over_age and not over_cap:
                continue
            if last is None and seg.size:
                continue  # damaged: keep it as evidence
            fh.seek(0)
            if _mentions_pinned(fh, pins):
                result["skipped_pinned"] += 1
                continue
            fh.seek(0)
            line = fh.readline()
        if last is not None and segments.month_of(line) is None:
            continue  # damaged as well
        doomed.append(seg)
        remaining -= seg.size
        if last is not None:
            first = json.loads(line)
            checkpoints[seg.number] = {
                "at": config.now_iso(),
                "pruned_from_seq": first["seq"],
                "pruned_through_seq": last["seq"],
                "prev_hash": first["prev_hash"],
                "chain_hash": last["chain_hash"],
            }

    if not dry_run:
        # One checkpoint per segment, written first: a crash at any point leaves a chain that verifies.
        for checkpoint in checkpoints.values():
            _append_checkpoint(checkpoint)
        doomed = segments.remove(doomed)
        result["checkpoints"] = [checkpoints[s.number] for s in doomed if s.number in checkpoints]
    result["removed_segments"] = [s.name for s in doomed]
    result["freed_bytes"] = sum(s.size for s in doomed)

    if dry_run or not result["removed_segments"]:
        return result

    # The chain itself names what was removed, so a checkpoint added by hand can be told apart.
    seq, prev_hash = ledger_head()
    rec = _write_record_locked(
        seg_path=_active_path(),
        seq=seq + 1,
        prev_hash=prev_hash,
        ts=config.now_iso(),
        flight_id="system",
        client="flightbox",
        kind="retention_prune",
        actor="system",
        meta={"username": config.username(), "hostname": config.hostname()},
        payload={
            "segments_removed": result["removed_segments"],
            "freed_bytes": result["freed_bytes"],
            "removed_ranges": [
                [c["pruned_from_seq"], c["pruned_through_seq"], c["chain_hash"]] for c in result["checkpoints"]
            ],
        },
    )
    result["prune_event_seq"] = rec["seq"]
    _drop_index()  # rebuilt by the next command that reads it, not inside a hook
    return result


def _drop_index() -> None:
    db_path = config.index_db_path()
    for suffix in ("", "-wal", "-shm"):
        with contextlib.suppress(OSError):
            db_path.with_name(db_path.name + suffix).unlink()


def prune_segments(*, max_mb: int | None = None, max_days: int | None = None, dry_run: bool = True) -> dict[str, Any]:
    """Prune eligible sealed segments (respecting pinned flights/tags) and emit checkpoints."""
    config.ensure_dirs()
    with filelock.locked(config.pack_lock_path()), filelock.locked(config.lock_path()):
        return _prune_segments_locked(max_mb=max_mb, max_days=max_days, dry_run=dry_run)


def _prune_after_append(max_mb: int, max_days: int) -> None:
    """The event is on disk already, so a failure here must not look like a lost event."""
    try:
        # Taken the other way round than in `prune_segments`, so it must not wait.
        with filelock.locked(config.pack_lock_path(), timeout=0):
            _prune_segments_locked(
                max_mb=max_mb if max_mb > 0 else None, max_days=max_days if max_days > 0 else None, dry_run=False
            )
    except TimeoutError:
        pass  # a session is packing; the next session start tries again
    except (OSError, ValueError) as exc:
        config.log_error("prune", exc)


def _is_finished(active: Path, max_bytes: int) -> bool:
    """A file is finished when it is full or when a new month starts, so that a month fits one zip."""
    if not active.exists():
        return False
    if active.stat().st_size >= max_bytes:
        return True
    with active.open("rb") as fh:
        month = segments.month_of(fh.readline())
    return month is not None and month < config.now_iso()[:7]


def append_event(
    *,
    flight_id: str,
    client: str,
    kind: str,
    actor: str = "system",
    meta: dict[str, Any] | None = None,
    payload: dict[str, Any] | None = None,
    ts: str | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Append a hash-chained event to the segmented JSONL ledger and update index.db best-effort."""
    config.ensure_dirs()
    cfg = config.load_config() if cfg is None else cfg
    max_seg = int(cfg.get("max_segment_bytes", config.DEFAULT_CONFIG["max_segment_bytes"]))
    ret_mb = int(cfg.get("retention_max_mb", config.DEFAULT_CONFIG["retention_max_mb"]))
    ret_days = int(cfg.get("retention_max_days", config.DEFAULT_CONFIG["retention_max_days"]))

    pins = load_pins()
    pinned_flights = set(pins["flights"].keys())
    clean_meta = dict(meta or {})
    clean_meta.setdefault("username", config.username())
    clean_meta.setdefault("hostname", config.hostname())
    clean_payload = dict(payload or {})
    event_ts = ts or config.now_iso()

    with filelock.locked(config.lock_path()):
        active = _active_path()
        torn = _repair_torn_tail_locked(active)
        seq, prev_hash = ledger_head()
        rotated = False
        if torn:
            gap = _write_record_locked(
                seg_path=active,
                seq=seq + 1,
                prev_hash=prev_hash,
                ts=config.now_iso(),
                flight_id="system",
                client="flightbox",
                kind="recorder_gap",
                actor="system",
                meta={
                    "username": config.username(),
                    "hostname": config.hostname(),
                    "gaps": [{"what": "an event", "cause": "recorder_failed"}],
                },
                payload=torn,
            )
            _best_effort_index(active.name, gap, pinned_flights)
            seq, prev_hash = int(gap["seq"]), str(gap["chain_hash"])
        if _is_finished(active, max_seg):
            seal_rec = _write_record_locked(
                seg_path=active,
                seq=seq + 1,
                prev_hash=prev_hash,
                ts=config.now_iso(),
                flight_id="system",
                client="flightbox",
                kind="segment_seal",
                actor="system",
                meta={"username": config.username(), "hostname": config.hostname()},
                payload={"segment": active.name, "sealed_at_seq": seq + 1},
            )
            _best_effort_index(active.name, seal_rec, pinned_flights)
            seq = int(seal_rec["seq"])
            prev_hash = str(seal_rec["chain_hash"])
            active = active.with_name(segments.file_name(int(active.name[4:10]) + 1))
            rotated = True

        rec = _write_record_locked(
            seg_path=active,
            seq=seq + 1,
            prev_hash=prev_hash,
            ts=event_ts,
            flight_id=flight_id,
            client=client,
            kind=kind,
            actor=actor,
            meta=clean_meta,
            payload=clean_payload,
        )
        _best_effort_index(active.name, rec, pinned_flights)

        if (rotated or kind == "session_start") and (ret_mb > 0 or ret_days > 0):
            _prune_after_append(ret_mb, ret_days)
        return rec


def pin_flight(flight_id: str, *, reason: str = "", tag: str | None = None) -> dict[str, Any]:
    """Pin a flight (and optional tag) for legal hold / retention immunity."""
    reason = redact.clean_label(reason, 1000) or ""
    tag = redact.clean_label(tag)
    pins = load_pins()
    entry = pins["flights"].get(flight_id, {"tags": []})
    tags = list(entry.get("tags") or [])
    if tag and tag not in tags:
        tags.append(tag)
    pins["flights"][flight_id] = {
        "reason": reason,
        "pinned_at": config.now_iso(),
        "tags": tags,
    }
    if tag:
        pins["tags"][tag] = {"reason": reason, "pinned_at": config.now_iso()}
    save_pins(pins)
    meta: dict[str, Any] = {"tags": tags} if tags else {}
    rec = append_event(
        flight_id=flight_id,
        client="flightbox",
        kind="pin_added",
        actor="user",
        meta=meta,
        payload={"flight_id": flight_id, "reason": reason, "tag": tag},
    )
    return {"flight_id": flight_id, "pinned": True, "seq": rec["seq"], "tags": tags}


def unpin_flight(flight_id: str) -> dict[str, Any]:
    """Remove legal-hold pin from `flight_id`."""
    pins = load_pins()
    existed = flight_id in pins["flights"]
    pins["flights"].pop(flight_id, None)
    save_pins(pins)
    rec = append_event(
        flight_id=flight_id,
        client="flightbox",
        kind="pin_removed",
        actor="user",
        payload={"flight_id": flight_id, "was_pinned": existed},
    )
    return {"flight_id": flight_id, "pinned": False, "was_pinned": existed, "seq": rec["seq"]}


# ---- verification ----------------------------------------------------------


REQUIRED_FIELDS = (
    "v",
    "seq",
    "ts",
    "event_id",
    "flight_id",
    "client",
    "kind",
    "actor",
    "meta",
    "payload_hash",
    "prev_hash",
    "event_hash",
    "chain_hash",
)


def verify_ledger(*, anchors: list[dict[str, Any]] | None = None, strict: bool = False) -> dict[str, Any]:
    """Verify the entire segmented JSONL hash chain, checkpoints, and optional external anchors."""
    problems: list[str] = []
    segs = segments.list_all(problems)
    unreadable = len(problems)
    cps = read_checkpoints()
    cp_by_start: dict[int, dict[str, Any]] = {}
    used_checkpoints: list[dict[str, Any]] = []
    named_ranges: set[tuple[int, int, str]] = set()
    seq_hashes: dict[int, str] = {}
    max_pruned_seq = 0

    for cp in cps:
        start = cp.get("pruned_from_seq")
        end = cp.get("pruned_through_seq")
        if isinstance(start, int) and isinstance(end, int) and end >= start:
            cp_by_start[start] = cp
            seq_hashes[end] = str(cp.get("chain_hash"))
            if end > max_pruned_seq:
                max_pruned_seq = end

    prev_seq = 0
    prev_chain = GENESIS
    count = 0
    first_seq: int | None = None
    last_seq: int | None = None

    for seg in segs:
        try:
            with seg.open() as fh:
                raw = fh.read()
            if seg.plain and seg.pack:
                with seg.open_packed() as fh:
                    if fh.read() != raw:
                        problems.append(f"{seg.name}: the plain file and the one in {seg.pack.name} differ")
            text = raw.decode("utf-8")
        except (OSError, ValueError) as exc:
            problems.append(f"{seg.name}: unreadable ({exc})")
            break
        for lineno, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError as exc:
                problems.append(f"{seg.name}:{lineno}: invalid JSON ({exc})")
                break
            if not isinstance(rec, dict) or any(k not in rec for k in REQUIRED_FIELDS):
                problems.append(f"{seg.name}:{lineno}: missing required record fields")
                break
            seq = rec["seq"]
            if not isinstance(seq, int) or isinstance(seq, bool):
                problems.append(f"{seg.name}:{lineno}: invalid seq")
                break

            gap_from = prev_seq
            while seq != prev_seq + 1:
                found_cp = cp_by_start.get(prev_seq + 1)
                if (
                    found_cp is None
                    or found_cp.get("prev_hash") != prev_chain
                    or int(found_cp["pruned_through_seq"]) >= seq
                ):
                    break
                used_checkpoints.append(found_cp)
                prev_seq = int(found_cp["pruned_through_seq"])
                prev_chain = str(found_cp["chain_hash"])
            if seq != prev_seq + 1:
                problems.append(f"{seg.name}:{lineno}: seq gap ({gap_from} -> {seq}) without matching checkpoint")
                break

            if rec["prev_hash"] != prev_chain:
                problems.append(f"{seg.name}:{lineno}: seq {seq} prev_hash mismatch")
                break

            payload = rec.get("payload")
            if not isinstance(payload, dict):
                problems.append(f"{seg.name}:{lineno}: seq {seq} missing payload object")
                break
            if compute_payload_hash(payload) != rec["payload_hash"]:
                problems.append(f"{seg.name}:{lineno}: seq {seq} payload_hash mismatch (record tampered)")
                break
            if compute_event_hash(rec) != rec["event_hash"]:
                problems.append(f"{seg.name}:{lineno}: seq {seq} event_hash mismatch (header tampered)")
                break
            expected_chain = compute_chain_hash(prev_chain, rec["event_hash"])
            if expected_chain != rec["chain_hash"]:
                problems.append(f"{seg.name}:{lineno}: seq {seq} chain_hash mismatch")
                break

            if rec["kind"] == "retention_prune" and isinstance(payload.get("removed_ranges"), list):
                named_ranges.update(tuple(r) for r in payload["removed_ranges"] if isinstance(r, list) and len(r) == 3)
            if first_seq is None:
                first_seq = seq
            last_seq = seq
            prev_seq = seq
            prev_chain = expected_chain
            seq_hashes[seq] = expected_chain
            count += 1
        if len(problems) > unreadable:
            break

    anchors_checked = 0
    max_anchored_seq = 0
    for a in anchors or []:
        anchors_checked += 1
        aseq = a.get("seq")
        ahead = a.get("head")
        if not isinstance(aseq, int) or not isinstance(ahead, str):
            problems.append(f"anchor {a.get('at')}: malformed anchor entry")
            break
        if aseq > max_anchored_seq:
            max_anchored_seq = aseq
        recorded = seq_hashes.get(aseq)
        if recorded is None:
            if aseq > (last_seq or 0):
                problems.append(
                    f"anchor {a.get('at')}: log stops at #{last_seq or 0}, missing anchored #{aseq} (truncated)"
                )
            else:
                problems.append(f"anchor {a.get('at')}: seq #{aseq} not found in log or checkpoints")
            break
        if recorded != ahead:
            problems.append(f"anchor {a.get('at')}: seq #{aseq} hash differs from anchored head (rewritten)")
            break

    warnings: list[str] = []
    for cp in used_checkpoints:
        key = (int(cp["pruned_from_seq"]), int(cp["pruned_through_seq"]), str(cp["chain_hash"]))
        if key not in named_ranges and not problems:
            warnings.append(
                f"records #{key[0]} to #{key[1]} are missing and no retention event in the chain names them"
            )
    if strict:
        problems.extend(warnings)

    if strict and max_pruned_seq > 0 and max_anchored_seq < max_pruned_seq:
        problems.append(f"strict mode: pruned history through #{max_pruned_seq} is not covered by any external anchor")

    return {
        "ok": not problems,
        "events": count,
        "segments": len(segs),
        "checkpoints": len(cps),
        "first_seq": first_seq,
        "last_seq": last_seq,
        "head": prev_chain,
        "anchors_checked": anchors_checked,
        "warnings": warnings,
        "problems": problems,
    }


# ---- query helpers (backed by index.db) ------------------------------------


def list_flights(
    *, days: int | None = None, repo: str | None = None, pinned_only: bool = False, limit: int = 50
) -> list[dict[str, Any]]:
    conn = _ensure_index_conn()
    try:
        clauses: list[str] = []
        params: list[Any] = []
        if days is not None and days > 0:
            since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
            clauses.append("ended_at >= ?")
            params.append(since)
        if repo:
            clauses.append("repo = ?")
            params.append(repo)
        if pinned_only:
            clauses.append("pinned = 1")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        # Only fixed text is joined in; every value is bound.
        sql = (
            f"SELECT flight_id, client, repo, branch, username, started_at, ended_at, "  # nosec B608
            f"event_count, tool_count, error_count, status, pinned FROM flights {where} "
            "ORDER BY ended_at DESC LIMIT ?"
        )
        rows = conn.execute(sql, (*params, limit)).fetchall()
        cols = (
            "flight_id",
            "client",
            "repo",
            "branch",
            "username",
            "started_at",
            "ended_at",
            "event_count",
            "tool_count",
            "error_count",
            "status",
            "pinned",
        )
        return [dict(zip(cols, row, strict=True)) for row in rows]
    finally:
        conn.close()


def resolve_flight_id(selector: str) -> str | None:
    """Resolve `last` or unique flight ID prefix to full `flight_id`."""
    conn = _ensure_index_conn()
    try:
        if selector == "last":
            row = conn.execute(
                "SELECT flight_id FROM flights WHERE flight_id <> 'system' ORDER BY ended_at DESC LIMIT 1"
            ).fetchone()
            return str(row[0]) if row else None
        exact = conn.execute("SELECT flight_id FROM flights WHERE flight_id=?", (selector,)).fetchone()
        if exact:
            return str(exact[0])
        matches = conn.execute(
            "SELECT flight_id FROM flights WHERE flight_id LIKE ? ORDER BY ended_at DESC LIMIT 2",
            (f"{selector}%",),
        ).fetchall()
        if len(matches) == 1:
            return str(matches[0][0])
        return None
    finally:
        conn.close()


def _load_records(rows: list[tuple[int, str]]) -> dict[int, dict[str, Any]]:
    """Full records for `(seq, segment name)` pairs from the index. Only those segments are read."""
    seqs, names = {seq for seq, _ in rows}, {name for _, name in rows}
    out: dict[int, dict[str, Any]] = {}
    for seg in list_segments() if rows else []:
        if seg.name in names:
            out.update((int(rec["seq"]), rec) for rec in _read_segment_records(seg) if int(rec["seq"]) in seqs)
    return out


def flight_timeline(flight_id: str, *, kind: str | None = None) -> list[dict[str, Any]]:
    conn = _ensure_index_conn()
    try:
        if kind:
            rows = conn.execute(
                "SELECT seq, segment FROM events WHERE flight_id=? AND kind=? ORDER BY seq",
                (flight_id, kind),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT seq, segment FROM events WHERE flight_id=? ORDER BY seq", (flight_id,)
            ).fetchall()
    finally:
        conn.close()
    by_seq = _load_records(rows)
    return [by_seq[s] for s in sorted(by_seq)]


def get_event(selector: str) -> dict[str, Any] | None:
    """Resolve `last`, integer `seq`, or `event_id` prefix to a full ledger record."""
    conn = _ensure_index_conn()
    try:
        row: tuple[Any, ...] | None = None
        if selector == "last":
            row = conn.execute("SELECT seq, segment FROM events ORDER BY seq DESC LIMIT 1").fetchone()
        else:
            if selector.isdigit():
                row = conn.execute("SELECT seq, segment FROM events WHERE seq=?", (int(selector),)).fetchone()
            if row is None:
                rows = conn.execute(
                    "SELECT seq, segment FROM events WHERE event_id LIKE ? ORDER BY seq DESC LIMIT 2",
                    (f"{selector}%",),
                ).fetchall()
                if len(rows) == 1:
                    row = rows[0]
        if row is None:
            return None
    finally:
        conn.close()
    return _load_records([(row[0], row[1])]).get(row[0])


def search_events(
    query: str,
    *,
    flight_id: str | None = None,
    kind: str | None = None,
    days: int | None = None,
    limit: int = 30,
) -> list[dict[str, Any]]:
    conn = _ensure_index_conn()
    try:
        clauses = ["instr(lower(search_text), lower(?)) > 0"]
        params: list[Any] = [query]
        if flight_id:
            clauses.append("flight_id = ?")
            params.append(flight_id)
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if days is not None and days > 0:
            since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
            clauses.append("ts >= ?")
            params.append(since)
        # Only fixed text is joined in; every value is bound.
        sql = (
            f"SELECT seq, event_id, flight_id, ts, client, kind, repo, tool_name, status, summary "  # nosec B608
            f"FROM events WHERE {' AND '.join(clauses)} ORDER BY seq DESC LIMIT ?"
        )
        rows = conn.execute(sql, (*params, limit)).fetchall()
        cols = ("seq", "event_id", "flight_id", "ts", "client", "kind", "repo", "tool_name", "status", "summary")
        return [dict(zip(cols, r, strict=True)) for r in rows]
    finally:
        conn.close()


def query_files(
    *, flight_id: str | None = None, path_substr: str | None = None, days: int | None = None, limit: int = 50
) -> list[dict[str, Any]]:
    conn = _ensure_index_conn()
    try:
        clauses: list[str] = []
        params: list[Any] = []
        if flight_id:
            clauses.append("flight_id = ?")
            params.append(flight_id)
        if path_substr:
            clauses.append("instr(lower(path), lower(?)) > 0")
            params.append(path_substr)
        if days is not None and days > 0:
            since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
            clauses.append("ts >= ?")
            params.append(since)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        # Only fixed text is joined in; every value is bound.
        sql = (
            f"SELECT seq, flight_id, ts, path, tool_name, phase, before_sha256, after_sha256 "  # nosec B608
            f"FROM file_touches {where} ORDER BY seq DESC LIMIT ?"
        )
        rows = conn.execute(sql, (*params, limit)).fetchall()
        cols = ("seq", "flight_id", "ts", "path", "tool_name", "phase", "before_sha256", "after_sha256")
        return [dict(zip(cols, r, strict=True)) for r in rows]
    finally:
        conn.close()


def gap_counts(flight_id: str | None = None) -> list[dict[str, Any]]:
    """How often each kind of gap was recorded, the most frequent first."""
    conn = _ensure_index_conn()
    try:
        rows = conn.execute(
            "SELECT what, cause, COUNT(*) FROM gaps WHERE ? IS NULL OR flight_id = ? "
            "GROUP BY what, cause ORDER BY COUNT(*) DESC, what",
            (flight_id, flight_id),
        ).fetchall()
    finally:
        conn.close()
    return [{"what": what, "cause": cause, "count": int(count)} for what, cause, count in rows]


def stats_summary() -> dict[str, int]:
    """Counts for `status`."""
    conn = _ensure_index_conn()
    try:
        events, errors = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(status = 'error' OR kind IN ('tool_error','turn_error','error','recorder_gap')), 0) "
            "FROM events"
        ).fetchone()
        flights = conn.execute("SELECT COUNT(*) FROM flights WHERE flight_id <> 'system'").fetchone()[0]
    finally:
        conn.close()
    segs = segments.list_all([])  # `verify` names a zip that cannot be read
    return {
        "events": int(events), "flights": int(flights), "errors": int(errors),
        "segments": len(segs), "disk_bytes": sum(s.size for s in segs),
    }  # fmt: skip
