"""Evidence bundles (.zip): export, offline verification, and disclosure of single events."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sys
import tempfile
import zipfile
from pathlib import Path, PureWindowsPath
from typing import Any

from . import __version__, anchor, config, ledger, report, signing

BUNDLE_VERSION = 1
MAX_BUNDLE_MEMBERS = 2000
MAX_BUNDLE_BYTES = 200 * 1024 * 1024


class BundleError(RuntimeError):
    """Raised when bundle creation or verification fails."""


def _record_matches(
    rec: dict[str, Any],
    *,
    flight_id: str | None,
    tag: str | None,
    repo: str | None,
    since: str | None,
    until: str | None,
    pinned_flights_by_tag: set[str],
) -> bool:
    fid = str(rec.get("flight_id") or "")
    ts = str(rec.get("ts") or "")
    raw_meta = rec.get("meta")
    meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
    raw_payload = rec.get("payload")
    payload: dict[str, Any] = raw_payload if isinstance(raw_payload, dict) else {}
    rec_repo = str(meta.get("repo") or payload.get("repo") or "")

    if flight_id and fid != flight_id:
        return False
    if tag:
        raw_tags = meta.get("tags")
        rec_tags = raw_tags if isinstance(raw_tags, list) else []
        if tag not in rec_tags and fid not in pinned_flights_by_tag:
            return False
    if repo and rec_repo != repo:
        return False
    if since and ts < since:
        return False
    return not (until and ts > until)


def select_events(
    *,
    flight: str | None = None,
    tag: str | None = None,
    repo: str | None = None,
    since: str | None = None,
    until: str | None = None,
    last: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Select canonical records matching filters, returning `(matched, all_records, scope)`."""
    all_records = [rec for _, rec in ledger.iter_all_records()]
    resolved_flight = flight
    if last and not resolved_flight:
        for rec in reversed(all_records):
            if rec.get("flight_id") != "system":
                resolved_flight = str(rec["flight_id"])
                break
    elif resolved_flight:
        resolved = ledger.resolve_flight_id(resolved_flight)
        if resolved:
            resolved_flight = resolved

    pins = ledger.load_pins()
    pinned_flights_by_tag: set[str] = set()
    if tag:
        for fid, info in pins.get("flights", {}).items():
            if isinstance(info, dict) and tag in (info.get("tags") or []):
                pinned_flights_by_tag.add(str(fid))

    matched = [
        rec
        for rec in all_records
        if _record_matches(
            rec,
            flight_id=resolved_flight,
            tag=tag,
            repo=repo,
            since=since,
            until=until,
            pinned_flights_by_tag=pinned_flights_by_tag,
        )
    ]
    scope = {
        "flight": resolved_flight,
        "tag": tag,
        "repo": repo,
        "since": since,
        "until": until,
        "last": last,
    }
    return matched, all_records, scope


def _proof_only_record(rec: dict[str, Any]) -> dict[str, Any]:
    out = dict(rec)
    out["payload"] = None
    out["payload_omitted"] = True
    return out


def _proof_rows(records: list[dict[str, Any]], first: int, last: int) -> list[dict[str, Any]]:
    """Hashes that link `first` to `last`. Where retention removed records, its checkpoint is the link."""
    rows = [
        {key: rec[key] for key in ("seq", "prev_hash", "event_hash", "chain_hash")}
        for rec in records
        if first <= int(rec["seq"]) <= last
    ]
    present = {int(row["seq"]) for row in rows}
    bridges = {
        c["pruned_from_seq"]: {
            k: c.get(k) for k in ("pruned_from_seq", "pruned_through_seq", "prev_hash", "chain_hash")
        }
        for c in ledger.read_checkpoints()
        if first < c["pruned_from_seq"] and c["pruned_through_seq"] <= last and c["pruned_from_seq"] not in present
    }
    return sorted([*rows, *bridges.values()], key=lambda r: int(r.get("seq") or r["pruned_from_seq"]))


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def create_bundle(
    out_path: str | Path,
    *,
    flight: str | None = None,
    tag: str | None = None,
    repo: str | None = None,
    since: str | None = None,
    until: str | None = None,
    last: bool = False,
    mode: str = "full",
    sign: bool | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create a verifiable `.zip` evidence bundle and return summary metadata."""
    if mode not in ("full", "proof-only"):
        raise BundleError(f"unsupported bundle mode {mode!r}; choose 'full' or 'proof-only'")
    cfg = config.load_config() if cfg is None else cfg
    matched, all_records, scope = select_events(flight=flight, tag=tag, repo=repo, since=since, until=until, last=last)
    if not matched:
        raise BundleError("no matching events found for bundle")

    first_seq = int(matched[0]["seq"])
    last_seq = int(matched[-1]["seq"])
    anchors, _ = anchor.all_configured_anchors(cfg)
    matching_anchors = [a for a in anchors if int(a["seq"]) >= first_seq]
    max_proof_seq = max(last_seq, max((int(a["seq"]) for a in matching_anchors), default=last_seq))

    proof_records = _proof_rows(all_records, first_seq, max_proof_seq)
    exported_records = [_proof_only_record(r) for r in matched] if mode == "proof-only" else matched

    manifest_meta = {
        "bundle_version": BUNDLE_VERSION,
        "exported_at": config.now_iso(),
        "exported_by": config.username(),
        "hostname": config.hostname(),
        "tool_version": __version__,
        "mode": mode,
        "scope": scope,
        "event_count": len(exported_records),
        "first_seq": first_seq,
        "last_seq": last_seq,
        "head_chain_hash": str(matched[-1]["chain_hash"]),
        "proof_head_seq": int(proof_records[-1].get("seq") or proof_records[-1]["pruned_through_seq"]),
        "removed_ranges": sum(1 for r in proof_records if "seq" not in r),
        "proof_head_hash": str(proof_records[-1]["chain_hash"]),
    }

    local_verify = ledger.verify_ledger(anchors=matching_anchors)
    report_md = report.render_markdown(exported_records, meta=manifest_meta, verify_result=local_verify)
    report_html = report.render_html(exported_records, meta=manifest_meta, verify_result=local_verify)

    files_bytes: dict[str, bytes] = {
        "events.jsonl": ("\n".join(ledger.canonical_json(r) for r in exported_records) + "\n").encode("utf-8"),
        "chain_proof.jsonl": ("\n".join(ledger.canonical_json(r) for r in proof_records) + "\n").encode("utf-8"),
        "anchors.jsonl": (
            ("\n".join(ledger.canonical_json(a) for a in matching_anchors) + "\n") if matching_anchors else ""
        ).encode("utf-8"),
        "report.md": report_md.encode("utf-8"),
        "report.html": report_html.encode("utf-8"),
    }
    manifest = {
        **manifest_meta,
        "files": {name: _sha256_bytes(data) for name, data in sorted(files_bytes.items())},
    }
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")

    sig_bytes: bytes | None = None
    if sign or (sign is None and signing.problem(cfg) is None):
        try:
            sig_bytes = signing.sign(manifest_bytes, cfg, interactive=True).encode("ascii")
        except signing.SigningError as exc:
            raise BundleError(f"{exc}. Use --no-sign to export without a signature") from None

    target = Path(out_path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".bundle-", suffix=".zip")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for name, data in files_bytes.items():
                zf.writestr(name, data)
            zf.writestr("manifest.json", manifest_bytes)
            if sig_bytes is not None:
                zf.writestr("manifest.json.sig", sig_bytes)
        if sys.platform != "win32":
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
    finally:
        if tmp_path.exists():
            with contextlib.suppress(OSError):
                tmp_path.unlink()

    return {
        "path": str(target),
        "mode": mode,
        "events": len(exported_records),
        "first_seq": first_seq,
        "last_seq": last_seq,
        "head_chain_hash": manifest_meta["head_chain_hash"],
        "anchors": len(matching_anchors),
        "signed": sig_bytes is not None,
    }


def _safe_zip_members(zf: zipfile.ZipFile) -> dict[str, bytes]:
    infos = zf.infolist()
    if len(infos) > MAX_BUNDLE_MEMBERS:
        raise BundleError(f"bundle exceeds max member limit ({MAX_BUNDLE_MEMBERS})")
    total_bytes = 0
    members: dict[str, bytes] = {}
    for info in infos:
        name = info.filename
        if not name or "\x00" in name or name.startswith(("/", "\\")):
            raise BundleError(f"unsafe bundle member path: {name!r}")
        win = PureWindowsPath(name)
        if win.drive or win.is_absolute():
            raise BundleError(f"unsafe bundle member path: {name!r}")
        if ".." in name.replace("\\", "/").split("/"):
            raise BundleError(f"path traversal in bundle member: {name!r}")
        if (info.external_attr >> 16) & 0o170000 == 0o120000:
            raise BundleError(f"unsafe symlink in bundle: {name!r}")
        if info.is_dir():
            continue
        if name in members:
            raise BundleError(f"duplicate bundle member: {name!r}")
        chunks: list[bytes] = []
        with zf.open(info, "r") as src:
            while True:
                chunk = src.read(65536)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > MAX_BUNDLE_BYTES:
                    raise BundleError(f"bundle exceeds maximum uncompressed size ({MAX_BUNDLE_BYTES} bytes)")
                chunks.append(chunk)
        members[name] = b"".join(chunks)
    return members


def _json_lines(members: dict[str, bytes], name: str) -> list[dict[str, Any]]:
    """The JSON objects in one member; anything else in it is an error."""
    rows = []
    for lineno, line in enumerate(members.get(name, b"").decode("utf-8", "replace").split("\n"), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            raise BundleError(f"{name}:{lineno}: invalid JSON") from None
        if not isinstance(row, dict):
            raise BundleError(f"{name}:{lineno}: not a JSON object")
        rows.append(row)
    return rows


def _check_proof(rows: list[dict[str, Any]]) -> tuple[dict[int, dict[str, Any]], dict[int, str]]:
    """Follow the hash links. Returns the rows by seq, and the chain hash at every seq that has one."""
    by_seq: dict[int, dict[str, Any]] = {}
    heads: dict[int, str] = {}
    prev_seq: int | None = None
    prev_chain: str | None = None
    for row in rows:
        bridge = "seq" not in row
        start, end = (row.get("pruned_from_seq"), row.get("pruned_through_seq")) if bridge else (row["seq"], row["seq"])
        before, after = row.get("prev_hash"), row.get("chain_hash")
        if not (isinstance(start, int) and isinstance(end, int) and start <= end):
            raise BundleError("chain_proof.jsonl: malformed row")
        if not (isinstance(before, str) and isinstance(after, str)):
            raise BundleError(f"chain_proof.jsonl: malformed row at #{start}")
        if prev_seq is not None and (start != prev_seq + 1 or before != prev_chain):
            raise BundleError(f"chain_proof.jsonl: the chain is broken between #{prev_seq} and #{start}")
        if not bridge:
            if ledger.compute_chain_hash(before, str(row.get("event_hash"))) != after:
                raise BundleError(f"chain_proof.jsonl: chain_hash mismatch at #{start}")
            by_seq[start] = row
        heads[end] = after
        prev_seq, prev_chain = end, after
    return by_seq, heads


def _check_events(rows: list[dict[str, Any]], proof: dict[int, dict[str, Any]], manifest: dict[str, Any]) -> None:
    seqs = [rec.get("seq") for rec in rows]
    if not rows or len(set(seqs)) != len(seqs):
        raise BundleError("events.jsonl: no events, or the same event twice")
    if (len(rows), seqs[0], seqs[-1]) != tuple(manifest.get(k) for k in ("event_count", "first_seq", "last_seq")):
        raise BundleError("events.jsonl: the events are not the ones the manifest describes")
    for rec in rows:
        seq = rec.get("seq")
        if any(key not in rec for key in ledger.REQUIRED_FIELDS):
            raise BundleError(f"events.jsonl: #{seq} has missing fields")
        if rec.get("payload_omitted"):
            if rec.get("payload") is not None or manifest.get("mode") != "proof-only":
                raise BundleError(f"events.jsonl: #{seq} is marked as omitted but should not be")
        elif not isinstance(rec.get("payload"), dict) or (
            ledger.compute_payload_hash(rec["payload"]) != rec["payload_hash"]
        ):
            raise BundleError(f"events.jsonl: #{seq} payload_hash mismatch")
        if ledger.compute_event_hash(rec) != rec["event_hash"]:
            raise BundleError(f"events.jsonl: #{seq} event_hash mismatch")
        link = proof.get(seq) if isinstance(seq, int) else None
        if link is None or any(link[key] != rec[key] for key in ("prev_hash", "event_hash", "chain_hash")):
            raise BundleError(f"events.jsonl: #{seq} does not match chain_proof.jsonl")


def _check_anchors(rows: list[dict[str, Any]], heads: dict[int, str], where: str) -> int:
    """Count the anchors that match the chain; one that contradicts it is an error."""
    matched = 0
    for row in rows:
        seq = row.get("seq")
        if isinstance(seq, int) and seq in heads:
            if heads[seq] != row.get("head"):
                raise BundleError(f"{where}: anchor #{seq} differs from the chain in this bundle")
            matched += 1
    return matched


def verify_bundle(
    bundle_path: str | Path,
    *,
    allowed_signers: str | Path | None = None,
    require_signature: bool = False,
    anchor_file: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify an exported bundle without the ledger.

    On its own a bundle only shows that it is consistent: whoever made it could have made up all of
    it. A signature you trust, or `anchor_file`, a copy of the anchors you got some other way, ties
    it to something outside.
    """
    path = Path(bundle_path).expanduser()
    res: dict[str, Any] = {
        "ok": False, "path": str(path), "mode": None, "events": 0, "anchors_checked": 0,
        "outside_anchor": "not given", "signature_status": "unsigned", "removed_ranges": 0, "problems": [],
    }  # fmt: skip
    cfg = config.load_config() if cfg is None else cfg
    try:
        with zipfile.ZipFile(path) as zf:
            members = _safe_zip_members(zf)
        raw = members.pop("manifest.json", None)
        sig = members.pop("manifest.json.sig", None)
        if raw is None:
            raise BundleError("missing manifest.json")
        manifest = json.loads(raw)
        hashes = manifest.get("files") if isinstance(manifest, dict) else None
        if not isinstance(hashes, dict):
            raise BundleError("manifest.json has no list of files")
        res["mode"] = manifest.get("mode")
        for name in sorted({*hashes, *members}):
            if name not in members:
                raise BundleError(f"missing file: {name}")
            if name not in hashes:
                raise BundleError(f"file not listed in the manifest: {name}")
            if _sha256_bytes(members[name]) != hashes[name]:
                raise BundleError(f"file checksum mismatch: {name}")

        proof_rows = _json_lines(members, "chain_proof.jsonl")
        proof, heads = _check_proof(proof_rows)
        events = _json_lines(members, "events.jsonl")
        _check_events(events, proof, manifest)
        res["events"] = len(events)
        res["removed_ranges"] = len(proof_rows) - len(proof)
        anchors = _json_lines(members, "anchors.jsonl")
        res["anchors_checked"] = _check_anchors(anchors, heads, "anchors.jsonl")
        if res["anchors_checked"] != len(anchors):
            raise BundleError("anchors.jsonl: an anchor lies outside the chain in this bundle")
        if anchor_file:
            rows, errors = anchor.read_anchors_checked(Path(anchor_file).expanduser())
            if errors:
                raise BundleError(errors[0])
            last = manifest["last_seq"]
            _check_anchors(rows, heads, "your anchor file")
            if not any(row["seq"] in heads and row["seq"] >= last for row in rows):
                raise BundleError(f"your anchor file has no anchor in this bundle that covers all events up to #{last}")
            res["outside_anchor"] = "matches"

        if sig is not None:
            signers = str(allowed_signers) if allowed_signers else (cfg.get("signing") or {}).get("allowed_signers")
            tool = signing.find_tool(cfg)
            if signers and tool:
                ok, detail = signing.verify(raw, sig.decode("utf-8", "replace"), os.path.expanduser(signers), tool)
                res["signature_status"] = f"signed by {detail}" if ok else "invalid"
                if not ok:
                    raise BundleError(f"signature: {detail}")
            else:
                res["signature_status"] = "not checked"
        if require_signature and not str(res["signature_status"]).startswith("signed by"):
            raise BundleError(f"a verified signature is required, but this one is: {res['signature_status']}")
    except (
        BundleError,
        zipfile.BadZipFile,
        OSError,
        ValueError,
        RecursionError,
        NotImplementedError,
        RuntimeError,
    ) as exc:
        res["problems"].append(str(exc) or type(exc).__name__)
        return res
    res["ok"] = True
    return res


def disclose_event(selector: str, *, out_path: str | Path | None = None) -> dict[str, Any]:
    """Export a single event's payload for selective disclosure against a `proof-only` bundle."""
    rec = ledger.get_event(selector)
    if rec is None:
        raise BundleError(f"event not found: {selector}")
    doc = {
        "v": 1,
        "seq": rec["seq"],
        "event_id": rec["event_id"],
        "flight_id": rec["flight_id"],
        "payload_hash": rec["payload_hash"],
        "event_hash": rec["event_hash"],
        "chain_hash": rec["chain_hash"],
        "payload": rec["payload"],
    }
    if out_path is not None:
        target = Path(out_path).expanduser()
        config.atomic_write_text(target, json.dumps(doc, indent=2, sort_keys=True) + "\n", mode=0o600)
    return doc


def verify_disclosure(
    bundle_path: str | Path,
    disclosure_path: str | Path,
    *,
    allowed_signers: str | Path | None = None,
    require_signature: bool = False,
    anchor_file: str | Path | None = None,
) -> dict[str, Any]:
    """Verify that a disclosed event JSON matches its sealed commitment inside `bundle_path`."""
    bver = verify_bundle(
        bundle_path, allowed_signers=allowed_signers, require_signature=require_signature, anchor_file=anchor_file
    )
    if not bver["ok"]:
        return {"ok": False, "problems": ["bundle verification failed", *bver["problems"]]}
    dpath = Path(disclosure_path).expanduser()
    try:
        disc = json.loads(dpath.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        return {"ok": False, "problems": [f"unreadable disclosure file: {exc}"]}
    if not isinstance(disc, dict) or not isinstance(disc.get("payload"), dict):
        return {"ok": False, "problems": ["malformed disclosure object"]}

    seq = disc.get("seq")
    with zipfile.ZipFile(Path(bundle_path).expanduser()) as zf:
        events = _json_lines(_safe_zip_members(zf), "events.jsonl")
    target = next((rec for rec in events if rec["seq"] == seq and rec["event_id"] == disc.get("event_id")), None)
    if target is None:
        return {"ok": False, "problems": [f"event seq={seq} id={disc.get('event_id')} not found in bundle"]}

    computed_ph = ledger.compute_payload_hash(disc["payload"])
    if computed_ph != target["payload_hash"] or computed_ph != disc.get("payload_hash"):
        return {"ok": False, "problems": ["disclosed payload does not match sealed payload_hash"]}
    if target["event_hash"] != disc.get("event_hash") or target["chain_hash"] != disc.get("chain_hash"):
        return {"ok": False, "problems": ["disclosed event/chain hash does not match bundle"]}
    return {
        "ok": True,
        "seq": seq,
        "event_id": disc["event_id"],
        "payload_hash": computed_ph,
        "signature_status": bver["signature_status"],
        "outside_anchor": bver["outside_anchor"],
        "problems": [],
    }
