"""Copies of the chain head kept outside the ledger.

Whoever can rewrite the whole ledger can also recompute its hashes. An anchor somewhere they cannot
write, such as a synced folder or another repository, shows that it happened.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from . import config, gitinfo, ledger, programs, signing

ANCHOR_NAME = "flightbox-anchors.jsonl"


def anchor_config(cfg: dict[str, Any] | None = None) -> dict[str, str]:
    cfg = config.load_config() if cfg is None else cfg
    a = cfg.get("anchor")
    if not isinstance(a, dict):
        return {}
    return {k: str(v) for k, v in a.items() if k in {"file", "git"} and isinstance(v, str) and v}


def set_anchor(*, file: str | None = None, git: str | None = None) -> tuple[dict[str, str], list[str]]:
    """Save the destinations and write the first anchor. Returns `(destinations, problems)`."""
    cfg = config.load_config()
    a = anchor_config(cfg)
    if file:
        a["file"] = os.path.abspath(os.path.expanduser(file))
    if git:
        a["git"] = os.path.abspath(os.path.expanduser(git))
    if git and not os.path.isdir(a["git"]):
        return anchor_config(cfg), [f"no folder at {a['git']}"]
    cfg["anchor"] = a
    config.save_config(cfg)
    return a, write_anchor(cfg=cfg)[2]


def clear_anchor() -> None:
    cfg = config.load_config()
    cfg["anchor"] = {}
    config.save_config(cfg)


def anchor_paths(a: dict[str, str] | None = None) -> list[str]:
    a = anchor_config() if a is None else a
    paths: list[str] = []
    if a.get("file"):
        paths.append(a["file"])
    if a.get("git"):
        paths.append(os.path.join(a["git"], ANCHOR_NAME))
    return paths


def read_anchors_checked(path: str | Path) -> tuple[list[dict[str, Any]], list[str]]:
    """Read an external anchor JSONL file, returning `(entries, problems)`."""
    out: list[dict[str, Any]] = []
    problems: list[str] = []
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as exc:
        problems.append(f"anchor {p} unreadable: {exc}")
        return out, problems
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError as exc:
            problems.append(f"anchor {p} line {lineno}: invalid JSON ({exc})")
            continue
        if isinstance(obj, dict) and isinstance(obj.get("seq"), int) and isinstance(obj.get("head"), str):
            out.append(obj)
        else:
            problems.append(f"anchor {p} line {lineno}: missing seq or head")
    if not out and not problems:
        problems.append(f"anchor {p} is empty")
    return out, problems


def all_configured_anchors(cfg: dict[str, Any] | None = None) -> tuple[list[dict[str, Any]], list[str]]:
    """Read and merge entries from all configured anchor destinations."""
    entries: list[dict[str, Any]] = []
    problems: list[str] = []
    seen: set[tuple[int, str]] = set()
    for path in anchor_paths(anchor_config(cfg)):
        if not os.path.exists(path):
            if ledger.ledger_head()[0]:  # an empty ledger has nothing to anchor yet
                problems.append(f"anchor {path} is missing")
            continue
        rows, errs = read_anchors_checked(path)
        problems.extend(errs)
        for row in rows:
            key = (int(row["seq"]), str(row["head"]))
            if key not in seen:
                seen.add(key)
                entries.append(row)
    entries.sort(key=lambda r: int(r["seq"]))
    return entries, problems


def _entry_bytes(entry: dict[str, Any]) -> bytes:
    """What an anchor signature covers: the entry without the signature itself."""
    return ledger.canonical_json({k: v for k, v in entry.items() if k != "sig"}).encode("ascii")


def check_signature(entries: list[dict[str, Any]], *, signers: str | None, tool: str | None) -> dict[str, Any]:
    """Check the newest signed entry. The chain is cumulative, so it covers every record before it."""
    signed = [e for e in entries if isinstance(e.get("sig"), str)]
    if not signed:
        return {"status": "unsigned", "seq": None, "problem": None}
    newest = max(signed, key=lambda e: int(e["seq"]))
    if not signers or not tool:
        return {"status": "not checked", "seq": newest["seq"], "problem": None}
    ok, detail = signing.verify(_entry_bytes(newest), newest["sig"], signers, tool)
    return {
        "status": f"signed by {detail}" if ok else "invalid",
        "seq": newest["seq"],
        "problem": None if ok else f"anchor #{newest['seq']}: {detail}",
    }


def _git(repo: str, args: list[str], timeout: int) -> str | None:
    """Run git in the anchor repository. Returns None on success, else the reason."""
    git = programs.find("git")
    if git is None:
        return "git was not found"
    safe = ["-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false", "-c", "commit.gpgsign=false"]
    try:
        done = subprocess.run(
            [git, *safe, "-C", repo, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            stdin=subprocess.DEVNULL,
            env=gitinfo.git_env(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"git {args[0]}: {type(exc).__name__}"
    if done.returncode == 0:
        return None
    lines = (done.stderr or done.stdout).strip().splitlines()
    return f"git {args[0]}: {lines[-1][:200] if lines else done.returncode}"


def push(cfg: dict[str, Any] | None = None) -> str | None:
    """Push the anchor repository, while the user waits. Hooks only commit; they never use the network."""
    repo = anchor_config(cfg).get("git")
    if not repo:
        return "no git anchor is set"
    return _git(repo, ["push", "-q"], timeout=60)


def write_anchor(*, cfg: dict[str, Any] | None = None) -> tuple[dict[str, Any] | None, list[str], list[str]]:
    """Append the chain head to every configured anchor file. Returns `(entry, written, problems)`."""
    cfg = config.load_config() if cfg is None else cfg
    a = anchor_config(cfg)
    seq, head = ledger.ledger_head()
    if not a or seq == 0:
        return None, [], []

    entry: dict[str, Any] = {"seq": seq, "head": head, "at": config.now_iso()}
    problems: list[str] = []
    if signing.problem(cfg) is None:
        try:
            entry["sig"] = signing.sign(_entry_bytes(entry), cfg)
        except signing.SigningError as exc:
            problems.append(f"anchor not signed: {exc}")

    written: list[str] = []
    for path in anchor_paths(a):
        try:
            known = read_anchors_checked(path)[0] if os.path.exists(path) else []
            if known and known[-1]["head"] == head:
                continue
            os.makedirs(os.path.dirname(path), exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "ab") as handle:
                handle.write((ledger.canonical_json(entry) + "\n").encode("ascii"))
        except OSError as exc:
            problems.append(f"anchor {path}: {exc}")
            continue
        written.append(path)

    if a.get("git") and os.path.join(a["git"], ANCHOR_NAME) in written:
        reason = _git(a["git"], ["add", "--", ANCHOR_NAME], timeout=3) or _git(
            a["git"], ["commit", "-q", "-m", f"flightbox anchor #{seq}", "--", ANCHOR_NAME], timeout=3
        )
        if reason:
            problems.append(reason)
    for text in problems:
        config.log_error("anchor", text)
    return entry, written, problems
