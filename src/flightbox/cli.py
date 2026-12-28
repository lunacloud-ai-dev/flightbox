"""Command line of FlightBox.

Recorded text is untrusted: everything printed here goes through `display`, or through `json.dumps`,
which escapes control characters itself.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import (
    __version__,
    anchor,
    bundle,
    config,
    display,
    hook,
    install,
    launcher,
    ledger,
    programs,
    redact,
    report,
    segments,
    signing,
    story,
)

MIN_PYTHON = (3, 10)
COMMAND = "luna-app-flightbox"  # what `scripts/install.py` calls the command
_cell = display.cell


def _utf8_stdio() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure and (getattr(stream, "encoding", "") or "").lower().replace("-", "") != "utf8":
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):  # pragma: no cover
                pass


def _say(line: str = "") -> None:
    print(display.text(line))


def _err(line: str) -> None:
    print(display.text(line), file=sys.stderr)


def _out_json(obj: Any, *, recorded: bool = False) -> None:
    if recorded:  # on stderr, so that stdout stays the same JSON
        _err(display.UNTRUSTED_NOTE)
    print(json.dumps(obj, indent=2, sort_keys=True))


def _signing_text(cfg: dict[str, Any]) -> str:
    reason = signing.problem(cfg)
    return "on" if reason is None else f"off ({reason})"


def _record_change(cfg: dict[str, Any], changed: dict[str, Any]) -> None:
    """Weaker settings must leave a trace in the record they weaken."""
    if cfg["enabled"] and changed:
        payload, _, _ = redact.prepare_payload(changed, max_bytes=2048, salt=config.get_salt())
        ledger.append_event(
            flight_id="system", client="flightbox", kind="config_changed", actor="user", payload=payload, cfg=cfg
        )


def _save_config(cfg: dict[str, Any]) -> None:
    before = config.load_config()
    config.save_config(cfg)
    _record_change(cfg, {k: v for k, v in config.load_config().items() if before.get(k) != v})


# ---- set up -----------------------------------------------------------------


def _ask(question: str) -> str:
    try:
        return input(question).strip()
    except EOFError:
        return ""


def _set_up_signing(cfg: dict[str, Any], tool: str | None, key: str | None, *, ask: bool) -> None:
    """Turn signing on, or say why it stays off. Recording works either way."""
    if tool is None and ask:
        tool = programs.find("ssh-keygen")
        if tool:
            _say(f"Signing is optional. It would use {tool}.")
        else:
            _say("Warning: ssh-keygen was not found. Signing is optional and needs it (OpenSSH 8.1 or later).")
            tool = _ask("Path to ssh-keygen (leave blank to turn signing off): ")
    if tool and key is None and ask:
        key = _ask("Path to the SSH private key to sign with (leave blank to turn signing off): ")
    if tool is None and key is None:
        return  # nothing asked, nothing changed
    settings: dict[str, str] = {}
    if not tool or not key:
        reason = (
            "no ssh-keygen path was given" if not tool else signing.tool_problem(tool) or "no signing key was given"
        )
    else:
        try:
            settings, reason = signing.configure(tool, key), ""
        except (signing.SigningError, OSError) as exc:
            reason = str(exc)
    cfg["signing"] = settings
    _save_config(cfg)
    if reason:
        _say(f"Signing is off: {reason}. Recording works without it.")
    else:
        _say(f"Signing is on, with {settings['ssh_key']}.")


def _hosts(args: argparse.Namespace) -> list[str]:
    return args.host or install.wanted_hosts()


def _cmd_init(args: argparse.Namespace) -> int:
    if args.dry_run:
        for host in _hosts(args):
            newer = install.supported_newer_events() if host == "claude" else ()
            missing = install.missing_events(host, newer)
            what = f"would add {', '.join(missing)}" if missing else "nothing to add"
            _say(f"{install.HOST_LABELS[host]}: {what} ({install.settings_path(host)})")
        return 0
    for host in _hosts(args):
        changed, backup = install.add_hooks(host)
        what = f"added {len(changed)} hooks" if changed else "hooks are already in place"
        _say(f"{install.HOST_LABELS[host]}: {what} ({install.settings_path(host)})")
        if backup:
            _say(f"  Earlier version saved as {backup}")
    cfg = config.load_config()
    ask = not args.yes and sys.stdin.isatty() and signing.problem(cfg) is not None
    _set_up_signing(cfg, args.ssh_keygen, args.signing_key, ask=ask)
    for warning in install.mode_warnings():
        _err(f"warning: {warning}")
    cfg = config.load_config()
    _say(f"Signing:   {_signing_text(cfg)}")
    _say(f"Recording: {'on' if cfg['enabled'] else 'off. Turn it on with the command `on`'}")
    return 0


def _cmd_uninstall(args: argparse.Namespace) -> int:
    for host in _hosts(args):
        removed, backup = install.remove_hooks(host)
        _say(f"{install.HOST_LABELS[host]}: {f'removed {len(removed)} hooks' if removed else 'no hooks to remove'}")
        if backup:
            _say(f"  Earlier version saved as {backup}")
    folder = config.data_dir()
    if not args.purge:
        _say(f"Your records are still in {folder}")
        return 0
    if not args.yes and _ask(display.text(f"Type DELETE to delete every record in {folder}: ")) != "DELETE":
        _say("Nothing was deleted.")
        return 1
    _say(f"Deleted {folder}" if install.purge_data() else f"There is no {folder}")
    return 0


def _cmd_toggle(args: argparse.Namespace) -> int:
    enable = args.cmd == "on"
    cfg = config.load_config()
    if cfg["enabled"] == enable:
        _say(f"Recording is already {args.cmd}.")
        return 0
    resumed = ledger.ledger_head()[0] > 0
    gaps = [{"what": "everything since recording was paused", "cause": "recording_off"}] if enable and resumed else []
    cfg["enabled"] = enable
    if enable:
        cfg["enabled_at"] = config.now_iso()
    config.save_config(cfg)
    kind = ("recording_resumed" if resumed else "recording_started") if enable else "recording_paused"
    rec = ledger.append_event(
        flight_id="system",
        client="flightbox",
        kind=kind,
        actor="user",
        payload={"enabled": enable, "preset": cfg["preset"]},
        meta={"gaps": gaps} if gaps else None,
        cfg=cfg,
    )
    for text in anchor.write_anchor(cfg=cfg)[2]:
        _err(f"warning: {text}")
    _say(f"Recording is {args.cmd} (event #{rec['seq']}).")
    if enable:
        _say(f"Signing is {_signing_text(cfg)}.")
        if all(info["status"] == "not installed" for info in install.hook_status().values()):
            _err("warning: no hooks are installed yet, so nothing will be recorded. Run `init`.")
    return 0


# ---- state ------------------------------------------------------------------


def _status() -> dict[str, Any]:
    cfg = config.load_config()
    seq, head = ledger.ledger_head()
    stats = ledger.stats_summary() if seq else {}
    return {
        "version": __version__,
        "enabled": cfg["enabled"],
        "bypassed": config.env_bypass(),
        "preset": cfg["preset"],
        "fail_closed": cfg["fail_closed"],
        "git_checkpoints": cfg["git_checkpoints"],
        "data_dir": str(config.data_dir()),
        "hooks": install.hook_status(),
        **{k: stats.get(k, 0) for k in ("events", "flights", "errors", "segments", "disk_bytes")},
        "pinned_flights": len(ledger.load_pins()["flights"]),
        "head_seq": seq,
        "head_hash": head,
        "retention": {"max_mb": cfg["retention_max_mb"], "max_days": cfg["retention_max_days"]},
        "anchor": anchor.anchor_config(cfg),
        "anchor_problems": anchor.all_configured_anchors(cfg)[1],
        "signing": {"on": signing.problem(cfg) is None, "reason": signing.problem(cfg)},
        "gaps": ledger.gap_counts() if stats else [],
        "newer_hooks_missing": install.missing_newer_events(),
        "recent_errors": config.read_recent_errors(3),
    }


def _cmd_status(args: argparse.Namespace) -> int:
    s = _status()
    if args.json:
        _out_json(s)
        return 0
    bypass = ", but FLIGHTBOX turns it off in this shell" if s["bypassed"] and s["enabled"] else ""
    _say(f"Recording: {'on' if s['enabled'] else 'off'}{bypass} (preset {s['preset']})")
    _say(f"Signing:   {'on' if s['signing']['on'] else 'off (' + s['signing']['reason'] + ')'}")
    if s["enabled"] and not s["signing"]["on"]:
        _say("           Warning: records are hash-chained but not signed.")
    for host, info in s["hooks"].items():
        optional = host in install.OPT_IN_HOSTS and host not in install.wanted_hosts()
        status = "not added (`init --host antigravity` adds them)" if optional else info["status"]
        _say(f"Hooks:     {install.HOST_LABELS[host]}: {status}")
    if s["hooks"]["claude"]["status"] == "installed" and s["newer_hooks_missing"]:
        _say(
            f"           Not used, because your Claude Code is older or was not found: {', '.join(s['newer_hooks_missing'])}"
        )
        _say("           Run `init` again after an update of Claude Code.")
    _say(
        f"Records:   {s['events']} events, {s['flights']} flights, {s['pinned_flights']} pinned, last event #{s['head_seq']}"
    )
    _say(f"Data:      {s['data_dir']} ({s['disk_bytes']} bytes)")
    if s["gaps"]:
        _say(f"Gaps:      {sum(g['count'] for g in s['gaps'])} recorded, most often:")
        for g in s["gaps"][:5]:
            _say(f"           {g['count']} x {_cell(story.gap_text(g))}")
    limits = s["retention"]
    _say(f"Retention: {limits['max_mb'] or 'no'} MB limit, {limits['max_days'] or 'no'} day limit")
    _say(f"Anchors:   {', '.join(f'{k} {v}' for k, v in s['anchor'].items()) or 'none'}")
    if s["anchor"].get("git"):
        _say("           Git anchors are committed locally. `anchor push` sends them to the remote.")
    for text in [*s["anchor_problems"], *s["recent_errors"]]:
        _say(f"Problem:   {_cell(text)}")
    return 0


def _check_ledger(*, strict: bool = False) -> dict[str, Any]:
    """The hash chain, the configured anchors and their newest signature."""
    cfg = config.load_config()
    anchors, problems = anchor.all_configured_anchors(cfg)
    res = ledger.verify_ledger(anchors=anchors, strict=strict)
    sig = anchor.check_signature(anchors, signers=cfg["signing"].get("allowed_signers"), tool=signing.find_tool(cfg))
    if sig["problem"]:
        problems.append(sig["problem"])
    res["problems"] = [*problems, *res["problems"]]
    res["ok"] = res["ok"] and not problems
    res["anchor_signature"] = sig["status"]
    return res


def _cmd_doctor(args: argparse.Namespace) -> int:
    cfg = config.load_config()
    issues: list[str] = []
    warnings = install.mode_warnings()
    if sys.version_info < MIN_PYTHON:
        issues.append(f"Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]} or later is needed")
    hooks = install.hook_status()
    for host, info in hooks.items():
        if info["status"].startswith("error") and host in install.wanted_hosts():
            issues.append(f"{install.HOST_LABELS[host]}: {info['status']}")
        elif info["status"] != "installed" and host in install.wanted_hosts():
            warnings.append(f"{install.HOST_LABELS[host]}: hooks {info['status']}")
    for path in launcher.missing_files(*(info["path"] for info in hooks.values())):
        issues.append(f"a hook starts a file that no longer exists: {path}. Run the install script again")
    if signing.problem(cfg):
        warnings.append(f"signing is {_signing_text(cfg)}")
    elif (reason := signing.tool_problem(cfg["signing"]["ssh_keygen"])) is not None:
        issues.append(f"signing: {reason}")
    check = _check_ledger()
    issues.extend(check["problems"])
    warnings.extend(check["warnings"])
    errors = config.read_recent_errors(3)
    if errors:
        warnings.append(f"recent errors in {config.errors_log_path()}")
    out = {
        "ok": not issues,
        "python": sys.version.split()[0],
        "hooks": hooks,
        "integrity": check,
        "recent_errors": errors,
        "warnings": warnings,
        "issues": issues,
    }
    if args.json:
        _out_json(out)
        return 0 if out["ok"] else 1
    _say(f"FlightBox {__version__}, Python {out['python']}: {'OK' if out['ok'] else 'PROBLEMS FOUND'}")
    for label, items in (("Problem", issues), ("Warning", warnings), ("Log", errors)):
        for item in items:
            _say(f"  {label}: {_cell(item)}")
    return 0 if out["ok"] else 1


def _cmd_verify(args: argparse.Namespace) -> int:
    res = _check_ledger(strict=args.strict)
    if args.json:
        _out_json(res)
        return 0 if res["ok"] else 1
    _say(
        f"verify: {'OK' if res['ok'] else 'FAILED'} ({res['events']} events, {res['anchors_checked']} anchors, "
        f"anchor signature: {res['anchor_signature']}, head {res['head'][:12]})"
    )
    for item in res["warnings"]:
        _err(f"  warning: {_cell(item)}")
    for item in res["problems"]:
        _err(f"  problem: {_cell(item)}")
    return 0 if res["ok"] else 1


# ---- reading ----------------------------------------------------------------


def _flight(selector: str) -> str:
    found = ledger.resolve_flight_id(selector)
    if not found:
        raise ValueError(f"no flight {selector!r}")
    return found


def _cmd_flights(args: argparse.Namespace) -> int:
    rows = ledger.list_flights(days=args.days, repo=args.repo, pinned_only=args.pinned, limit=args.limit)
    if args.json:
        _out_json(rows)
        return 0
    if not rows:
        _say("No flights recorded.")
        return 0
    _say(f"{'Flight':<38} {'Client':<13} {'Repo':<24} {'Events':>6} {'Errors':>6} {'Pin':<3} Last event")
    for r in rows:
        _say(
            f"{_cell(r['flight_id'], 38):<38} {_cell(r['client'], 13):<13} {_cell(r['repo'] or '-', 24):<24} "
            f"{r['event_count']:>6} {r['error_count']:>6} {'yes' if r['pinned'] else '-':<3} {_cell(r['ended_at'])}"
        )
    return 0


def _cmd_timeline(args: argparse.Namespace) -> int:
    events = ledger.flight_timeline(_flight(args.flight), kind=args.kind)
    if args.json:
        _out_json(events, recorded=True)
        return 0
    if not events:
        _say("No events.")
        return 0
    _say(display.UNTRUSTED_NOTE)
    for rec in events:
        summary = _cell(report.summary_text(rec), 100)
        _say(f"#{rec['seq']:<5} {_cell(rec['ts'])} {_cell(rec['kind']):<18} {_cell(rec['actor']):<10} {summary}")
    return 0


def _cmd_trace(args: argparse.Namespace) -> int:
    around = None
    if args.event:
        rec = ledger.get_event(args.event)
        if not rec:
            raise ValueError(f"no event {args.event!r}")
        fid, around = str(rec["flight_id"]), int(rec["seq"])
    else:
        fid = _flight(args.flight)
    lines = story.tell(ledger.flight_timeline(fid), around)
    if args.json:
        _out_json([{"depth": n.depth, "seq": n.seq, "text": n.text} for n in lines], recorded=True)
        return 0
    _say(display.UNTRUSTED_NOTE)
    for line in lines:
        mark = ">" if line.seq == around else " "
        _say(f"{mark}#{line.seq:<5} {'  ' * line.depth}{_cell(line.text, None if args.full else 200)}")
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    rec = ledger.get_event(args.event)
    if not rec:
        raise ValueError(f"no event {args.event!r}")
    if not args.json:
        _say(display.UNTRUSTED_NOTE)
    _out_json(rec, recorded=args.json)
    return 0


def _cmd_search(args: argparse.Namespace) -> int:
    fid = _flight(args.flight) if args.flight else None
    rows = ledger.search_events(args.query, flight_id=fid, kind=args.kind, days=args.days, limit=args.limit)
    if args.json:
        _out_json(rows, recorded=True)
        return 0
    if not rows:
        _say("No matching events.")
        return 0
    _say(display.UNTRUSTED_NOTE)
    for r in rows:
        _say(f"#{r['seq']:<5} {_cell(r['ts'])} {_cell(r['kind'])} {_cell(r['flight_id'])}: {_cell(r['summary'])}")
    return 0


def _cmd_files(args: argparse.Namespace) -> int:
    fid = _flight(args.flight) if args.flight else None
    rows = ledger.query_files(flight_id=fid, path_substr=args.path, days=args.days)
    if args.json:
        _out_json(rows, recorded=True)
        return 0
    if not rows:
        _say("No file hashes recorded.")
        return 0
    _say(display.UNTRUSTED_NOTE)
    for r in rows:
        before, after = (_cell(r[k] or "-")[:12] for k in ("before_sha256", "after_sha256"))
        _say(
            f"#{r['seq']:<5} {_cell(r['ts'])} {_cell(r['tool_name'] or '-'):<10} {_cell(r['path'])} ({before} to {after})"
        )
    return 0


# ---- marks and pins ---------------------------------------------------------


def _cmd_mark(args: argparse.Namespace) -> int:
    fid = _flight(args.flight) if args.flight else ledger.resolve_flight_id("last") or "manual"
    tag = redact.clean_label(args.tag)
    tags = [t for t in dict.fromkeys((tag, "incident" if args.severity == "incident" else None)) if t]
    payload, redactions, truncated = redact.prepare_payload(
        {"message": args.message, "severity": args.severity, "tag": tag}, max_bytes=16384, salt=config.get_salt()
    )
    rec = ledger.append_event(
        flight_id=fid,
        client="flightbox",
        kind="mark",
        actor="user",
        meta={"tags": tags, "redactions": redactions, "truncated": truncated},
        payload=payload,
    )
    if args.json:
        _out_json(rec)
    else:
        _say(f"Marked flight {_cell(fid)} (event #{rec['seq']}).")
    return 0


def _cmd_pin(args: argparse.Namespace) -> int:
    fid = _flight(args.flight)
    pin = args.cmd == "pin"
    res = ledger.pin_flight(fid, reason=args.reason, tag=args.tag) if pin else ledger.unpin_flight(fid)
    if args.json:
        _out_json(res)
    else:
        _say(f"{'Pinned' if pin else 'Unpinned'} flight {_cell(fid)} (event #{res['seq']}).")
    return 0


# ---- evidence ---------------------------------------------------------------


def _cmd_anchor(args: argparse.Namespace) -> int:
    action = args.anchor_cmd or "show"
    if action == "set":
        if not args.file and not args.git:
            _err("anchor set needs --file PATH or --git REPOSITORY")
            return 2
        places, problems = anchor.set_anchor(file=args.file, git=args.git)
        _record_change(config.load_config(), {"anchor": places})
        out: dict[str, Any] = {"anchor": places, "problems": problems}
        lines = [f"Anchors go to {', '.join(places.values()) or 'nowhere'}"]
    elif action == "clear":
        anchor.clear_anchor()
        _record_change(config.load_config(), {"anchor": "cleared"})
        out, lines = {"anchor": {}, "problems": []}, ["Anchors are off. Existing anchor files were kept."]
    elif action == "push":
        reason = anchor.push()
        out, lines = {"pushed": reason is None, "problems": [reason] if reason else []}, []
        if reason is None:
            lines = ["Pushed the anchor repository."]
    elif action == "now":
        entry, written, problems = anchor.write_anchor()
        out = {"entry": entry, "written": written, "problems": problems}
        if entry is None:
            lines = ["Nothing written: no anchor is set, or nothing is recorded yet."]
        else:
            lines = [f"Anchored event #{entry['seq']} in {', '.join(written) or 'no new place, it was there already'}"]
    else:
        places = anchor.anchor_config()
        rows, problems = anchor.all_configured_anchors()
        out = {"anchor": places, "entries": rows, "problems": problems}
        lines = [f"Anchors: {', '.join(places.values()) or 'none'}"]
        lines += [f"  #{r['seq']} {_cell(r['head'], 13)} {_cell(r.get('at'))}" for r in rows[-5:]]
    if args.json:
        _out_json(out)
    else:
        for line in lines:
            _say(line)
        for text in out["problems"]:
            _err(f"  problem: {_cell(text)}")
    return 1 if out["problems"] else 0


def _cmd_bundle(args: argparse.Namespace) -> int:
    res = bundle.create_bundle(
        args.output or f"flightbox-bundle-{time.strftime('%Y%m%d-%H%M%S')}.zip",
        flight=args.flight,
        tag=args.tag,
        repo=args.repo,
        since=args.since,
        until=args.until,
        last=args.last,
        mode=args.mode,
        sign=True if args.sign else False if args.no_sign else None,
    )
    if args.json:
        _out_json(res)
        return 0
    _say(f"Wrote {res['path']} ({res['events']} events, {res['mode']}, {'signed' if res['signed'] else 'not signed'})")
    if not res["signed"]:
        _say(f"Signing is {_signing_text(config.load_config())}.")
    return 0


def _trust_args(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "allowed_signers": args.allowed_signers,
        "require_signature": args.require_signature,
        "anchor_file": args.anchor_file,
    }


def _trust_lines(res: dict[str, Any]) -> None:
    _say(f"  signature: {_cell(res['signature_status'])}")
    _say(f"  your anchor file: {res['outside_anchor']}")
    if res["ok"] and res["outside_anchor"] != "matches" and not res["signature_status"].startswith("signed by"):
        _say("  Only the bundle's own consistency was checked. Nothing yet shows who made it or when.")


def _cmd_verify_bundle(args: argparse.Namespace) -> int:
    res = bundle.verify_bundle(args.bundle_path, **_trust_args(args))
    if args.json:
        _out_json(res)
        return 0 if res["ok"] else 1
    _say(f"verify-bundle: {'OK' if res['ok'] else 'FAILED'} ({res['events']} events, {_cell(res['mode'])})")
    _trust_lines(res)
    for text in res["problems"]:
        _err(f"  problem: {_cell(text)}")
    return 0 if res["ok"] else 1


def _cmd_disclose(args: argparse.Namespace) -> int:
    doc = bundle.disclose_event(args.event, out_path=args.output)
    if args.output:
        _say(f"Wrote event #{doc['seq']} to {args.output}")
    else:
        _out_json(doc)
    return 0


def _cmd_verify_disclosure(args: argparse.Namespace) -> int:
    res = bundle.verify_disclosure(args.bundle_path, args.disclosure_path, **_trust_args(args))
    if args.json:
        _out_json(res)
        return 0 if res["ok"] else 1
    _say(f"verify-disclosure: {'OK' if res['ok'] else 'FAILED'}")
    if res["ok"]:
        _trust_lines(res)
    for text in res["problems"]:
        _err(f"  problem: {_cell(text)}")
    return 0 if res["ok"] else 1


def _cmd_report(args: argparse.Namespace) -> int:
    since = None
    if args.days and args.days > 0:
        since = (datetime.now(timezone.utc) - timedelta(days=args.days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    matched, _, _ = bundle.select_events(flight=args.flight, tag=args.tag, repo=args.repo, since=since, last=args.last)
    if not matched:
        raise bundle.BundleError("no matching events")
    meta = {
        "exported_at": config.now_iso(),
        "exported_by": config.username(),
        "hostname": config.hostname(),
        "tool_version": __version__,
        "mode": "report",
        "first_seq": matched[0]["seq"],
        "last_seq": matched[-1]["seq"],
        "head_chain_hash": matched[-1]["chain_hash"],
    }
    render = report.render_html if args.format == "html" else report.render_markdown
    text = render(matched, meta=meta, verify_result=_check_ledger())
    if args.output:
        config.atomic_write_text(Path(args.output).expanduser(), text, mode=0o600)
        _say(f"Wrote {args.output}")
    else:
        _say(text)
    return 0


# ---- settings and upkeep ----------------------------------------------------


def _cmd_config(args: argparse.Namespace) -> int:
    cfg = config.load_config()
    what = args.config_cmd
    if what is None:
        _out_json(cfg)
        return 0
    if what == "signing":
        if args.off:
            cfg["signing"] = {}
            _save_config(cfg)
        else:
            _set_up_signing(cfg, args.ssh_keygen, args.signing_key, ask=sys.stdin.isatty())
        cfg = config.load_config()
        _say(f"Signing: {_signing_text(cfg)}")
        return 0 if args.off or signing.problem(cfg) is None else 1
    if what == "preset":
        cfg["preset"] = args.value
    elif what == "retention":
        if args.max_mb is not None:
            cfg["retention_max_mb"] = max(0, args.max_mb)
        if args.max_days is not None:
            cfg["retention_max_days"] = max(0, args.max_days)
    else:
        cfg[what.replace("-", "_")] = args.value == "on"
    _save_config(cfg)
    _say("Saved.")
    return 0


def _cmd_prune(args: argparse.Namespace) -> int:
    cfg = config.load_config()
    max_days = cfg["retention_max_days"] if args.older_than is None else args.older_than
    max_mb = cfg["retention_max_mb"] if args.max_mb is None else args.max_mb
    res = ledger.prune_segments(
        max_mb=max_mb if max_mb > 0 else None, max_days=max_days if max_days > 0 else None, dry_run=not args.yes
    )
    if args.json:
        _out_json(res)
        return 0
    did = "Would delete" if res["dry_run"] else "Deleted"
    _say(
        f"{did} {len(res['removed_segments'])} segments ({res['freed_bytes']} bytes). Pinned and kept: {res['skipped_pinned']}."
    )
    if res["dry_run"] and res["removed_segments"]:
        _say("Run again with --yes to delete them.")
    return 0


def _cmd_pack(args: argparse.Namespace) -> int:
    done = segments.pack_finished()
    waiting = [s.name for s in segments.list_plain()[:-1]]
    if args.json:
        _out_json({"packed": done, "not_packed": waiting})
        return 1 if waiting else 0
    for pack, names in done.items():
        _say(f"Packed {len(names)} files into {config.segments_dir() / pack}")
    if not done and not waiting:
        _say("Nothing to pack. The file being written stays plain until it is full or the month ends.")
    if waiting:
        _err(f"warning: not packed: {', '.join(waiting)}. Another session may be packing; `doctor` shows errors.")
    return 1 if waiting else 0


def _cmd_reindex(args: argparse.Namespace) -> int:
    _say(f"Indexed {ledger.reindex()['events_indexed']} events.")
    return 0


# ---- arguments --------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=COMMAND,
        description="A local, tamper-evident record of what AI coding agents did.",
    )
    p.add_argument("-V", "--version", action="version", version=f"FlightBox {__version__}")
    sub = p.add_subparsers(dest="cmd", metavar="command")

    def add(name: str, func: Any, text: str, *, as_json: bool = True) -> argparse.ArgumentParser:
        parser = sub.add_parser(name, help=text, description=text)
        parser.set_defaults(func=func)
        if as_json:
            parser.add_argument("--json", action="store_true", help="print JSON")
        return parser

    def add_scope(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--flight", help="flight ID, unique start of one, or `last`")
        parser.add_argument("--last", action="store_true", help="the newest flight")
        parser.add_argument("--tag")
        parser.add_argument("--repo")

    def add_signing(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--ssh-keygen", metavar="PATH", help="ssh-keygen to sign with; empty turns signing off")
        parser.add_argument("--signing-key", metavar="PATH", help="SSH private key to sign with")

    def add_trust(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--allowed-signers", metavar="FILE", help="OpenSSH allowed-signers file you trust")
        parser.add_argument("--require-signature", action="store_true", help="fail unless a trusted key signed it")
        parser.add_argument("--anchor-file", metavar="FILE", help="anchors you got separately from the bundle")

    c = add("init", _cmd_init, "add the hooks to Claude Code, Copilot CLI and VS Code", as_json=False)
    c.add_argument("--host", action="append", choices=tuple(install.HOST_LABELS), help="only this host; repeatable")
    c.add_argument("--dry-run", action="store_true", help="show what would change")
    c.add_argument("--yes", action="store_true", help="ask nothing")
    add_signing(c)
    c = add("uninstall", _cmd_uninstall, "remove the hooks; records are kept unless --purge", as_json=False)
    c.add_argument("--host", action="append", choices=tuple(install.HOST_LABELS), help="only this host; repeatable")
    c.add_argument("--purge", action="store_true", help="also delete every record")
    c.add_argument("--yes", action="store_true", help="ask nothing")

    add("on", _cmd_toggle, "start recording", as_json=False)
    add("off", _cmd_toggle, "pause recording", as_json=False)
    add("status", _cmd_status, "show whether recording and signing are on")
    add("doctor", _cmd_doctor, "check hooks, file permissions, integrity and recent errors")

    c = add("flights", _cmd_flights, "list recorded sessions")
    c.add_argument("--days", type=int)
    c.add_argument("--repo")
    c.add_argument("--pinned", action="store_true")
    c.add_argument("--limit", type=int, default=50)
    c = add("timeline", _cmd_timeline, "list the events of one flight")
    c.add_argument("flight", help="flight ID, unique start of one, or `last`")
    c.add_argument("--kind")
    c = add("trace", _cmd_trace, "follow a flight from prompt to reasoning, tool calls, permissions, results and files")
    c.add_argument("flight", nargs="?", default="last", help="flight ID, unique start of one, or `last`")
    c.add_argument("--event", metavar="N", help="only what belongs to the same prompt as this event")
    c.add_argument("--full", action="store_true", help="do not shorten long texts")
    c = add("show", _cmd_show, "show one event")
    c.add_argument("event", help="event number, start of an event ID, or `last`")
    c = add("search", _cmd_search, "search the first 2,000 characters of every recorded text")
    c.add_argument("query")
    c.add_argument("--flight")
    c.add_argument("--kind")
    c.add_argument("--days", type=int)
    c.add_argument("--limit", type=int, default=30)
    c = add("files", _cmd_files, "list file changes with SHA-256 before and after")
    c.add_argument("--flight")
    c.add_argument("--path", help="part of the path")
    c.add_argument("--days", type=int)

    c = add("mark", _cmd_mark, "add a note to a flight")
    c.add_argument("message")
    c.add_argument("--flight")
    c.add_argument("--tag")
    c.add_argument("--severity", choices=("info", "warn", "incident"), default="info")
    c = add("pin", _cmd_pin, "keep a flight when old records are deleted")
    c.add_argument("flight")
    c.add_argument("--reason", default="")
    c.add_argument("--tag")
    c = add("unpin", _cmd_pin, "remove a pin")
    c.add_argument("flight")

    c = add("verify", _cmd_verify, "check the hash chain, the anchors and their signature")
    c.add_argument("--strict", action="store_true", help="treat warnings as problems")
    c = add("anchor", _cmd_anchor, "keep copies of the chain head outside the ledger")
    places = c.add_subparsers(dest="anchor_cmd", metavar="action")
    places.add_parser("show", help="show the destinations and newest anchors")
    a = places.add_parser("set", help="choose where anchors go")
    a.add_argument("--file", metavar="PATH")
    a.add_argument("--git", metavar="REPOSITORY", help="local clone to commit anchors to")
    places.add_parser("now", help="write an anchor")
    places.add_parser("push", help="push the git anchor repository")
    places.add_parser("clear", help="stop writing anchors")
    c = add("bundle", _cmd_bundle, "export evidence as a .zip that others can check")
    add_scope(c)
    c.add_argument("--since", metavar="TIME")
    c.add_argument("--until", metavar="TIME")
    c.add_argument("--mode", choices=("full", "proof-only"), default="full", help="proof-only leaves out all content")
    c.add_argument("-o", "--output", metavar="FILE")
    group = c.add_mutually_exclusive_group()
    group.add_argument("--sign", action="store_true", help="fail if it cannot be signed")
    group.add_argument("--no-sign", action="store_true")
    c = add("verify-bundle", _cmd_verify_bundle, "check an exported bundle")
    c.add_argument("bundle_path", metavar="bundle")
    add_trust(c)
    c = add("disclose", _cmd_disclose, "export the content of one event from a proof-only bundle", as_json=False)
    c.add_argument("event")
    c.add_argument("-o", "--output", metavar="FILE")
    c = add("verify-disclosure", _cmd_verify_disclosure, "check a disclosed event against its bundle")
    c.add_argument("bundle_path", metavar="bundle")
    c.add_argument("disclosure_path", metavar="disclosure")
    add_trust(c)
    c = add("report", _cmd_report, "write a readable report", as_json=False)
    add_scope(c)
    c.add_argument("--days", type=int)
    c.add_argument("--format", choices=("md", "html"), default="md")
    c.add_argument("-o", "--output", metavar="FILE")

    c = add("config", _cmd_config, "show or change settings", as_json=False)
    keys = c.add_subparsers(dest="config_cmd", metavar="setting")
    keys.add_parser("preset", help="minimal stores no text").add_argument("value", choices=tuple(config.PRESETS))
    for name, text in (
        ("fail-closed", "block Claude Code and Copilot actions that cannot be recorded"),
        ("git-checkpoints", "record commit and changed files at session start and stop"),
    ):
        keys.add_parser(name, help=text).add_argument("value", choices=("on", "off"))
    k = keys.add_parser("retention", help="when old records are deleted; 0 means never")
    k.add_argument("--max-mb", type=int)
    k.add_argument("--max-days", type=int)
    k = keys.add_parser("signing", help="turn signing on or off")
    add_signing(k)
    k.add_argument("--off", action="store_true")
    c = add("prune", _cmd_prune, "delete old records that are not pinned; shows what it would do unless --yes")
    c.add_argument("--older-than", type=int, metavar="DAYS")
    c.add_argument("--max-mb", type=int)
    c.add_argument("--yes", action="store_true")
    add("pack", _cmd_pack, "pack finished record files into one zip per month now; this also happens by itself")
    add("reindex", _cmd_reindex, "rebuild the search index", as_json=False)
    return p


def main(argv: list[str] | None = None) -> int:
    args_in = sys.argv[1:] if argv is None else argv
    _utf8_stdio()
    if args_in[:1] == ["hook"]:  # before argparse, which exits with 2: hosts read that as "block"
        return hook.run_hook(args_in[1:])
    parser = build_parser()
    args = parser.parse_args(args_in)
    if args.cmd is None:
        parser.print_help()
        return 0
    try:
        return int(args.func(args))
    except BrokenPipeError:  # `luna-app-flightbox timeline last | head`
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0
    except (bundle.BundleError, install.ApplyError, signing.SigningError, sqlite3.Error, OSError, ValueError) as exc:
        _err(f"{COMMAND} {args.cmd}: {_cell(exc)}")
        return 1
    except KeyboardInterrupt:
        return 130
