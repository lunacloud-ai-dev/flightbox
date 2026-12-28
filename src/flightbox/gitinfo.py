"""Local-only git checkpoints and workspace file hashing (zero network operations)."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any

from . import programs, redact

_SHA_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_REF_RE = re.compile(r"refs/[^\x00-\x20\x7f~^:?*\[\\]{1,300}")
_MAX_GIT_FILE = 8 * 1024 * 1024
# The folder an agent has open is untrusted: its .git/config can name programs that git starts.
# `diff` refreshes the index even with --no-optional-locks. Writing it runs the `post-index-change` hook,
# and hooks named in the config (Git 2.54 and later) do not care about core.hooksPath.
_SAFE_GIT = (
    "--no-optional-locks",
    "-c", "core.fsmonitor=false",
    "-c", "core.hooksPath=" + os.devnull,
    "-c", "diff.autoRefreshIndex=false",
)  # fmt: skip


def _read_text(path: Path) -> str | None:
    try:
        if not path.is_file():
            return None
        with path.open("rb") as handle:
            return handle.read(_MAX_GIT_FILE).decode("utf-8", "replace")
    except OSError:
        return None


def _sha(raw: str | None) -> str | None:
    """Only a real commit id is recorded, so a crafted ref cannot copy another file into the ledger."""
    value = (raw or "").strip()
    return value if _SHA_RE.fullmatch(value) else None


def _resolve_git_dir(repo_root: Path) -> Path | None:
    dot_git = repo_root / ".git"
    if dot_git.is_dir():
        return dot_git
    if dot_git.is_file():
        text = (_read_text(dot_git) or "").strip()
        if text.startswith("gitdir:"):
            raw = text.removeprefix("gitdir:").strip()
            target = Path(raw)
            return target if target.is_absolute() else (repo_root / target).resolve()
    return None


def _read_ref_sha(git_dir: Path, ref: str) -> str | None:
    if not _REF_RE.fullmatch(ref) or ".." in ref.split("/"):
        return None
    roots = [git_dir]
    common = (_read_text(git_dir / "commondir") or "").strip()  # a worktree keeps its refs elsewhere
    if common:
        roots.append((git_dir / common).resolve())
    for root in roots:
        if (root / ref).is_file():
            return _sha(_read_text(root / ref))
    packed = roots[-1] / "packed-refs"
    if packed.is_file():
        text = _read_text(packed) or ""
        for line in text.splitlines():
            if not line or line.startswith(("#", "^")):
                continue
            parts = line.split(" ", 1)
            if len(parts) == 2 and parts[1].strip() == ref:
                return _sha(parts[0])
    return None


def read_git_meta(cwd: str | None) -> dict[str, Any]:
    """Read repo name, branch, and HEAD SHA directly from `.git` without spawning git."""
    if not cwd:
        return {"repo_root": None, "repo": None, "branch": None, "head": None}
    cur = Path(cwd).resolve()
    if cur.is_file():
        cur = cur.parent
    for candidate in (cur, *cur.parents):
        git_dir = _resolve_git_dir(candidate)
        if git_dir is None:
            continue
        branch: str | None = None
        head_sha: str | None = None
        head_raw = (_read_text(git_dir / "HEAD") or "").strip()
        if head_raw.startswith("ref:"):
            ref = head_raw.removeprefix("ref:").strip()
            branch = ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else ref.rsplit("/", 1)[-1]
            head_sha = _read_ref_sha(git_dir, ref)
        elif head_raw:
            head_sha = _sha(head_raw)
        return {
            "repo_root": str(candidate),
            "repo": candidate.name,
            "branch": branch,
            "head": head_sha,
        }
    return {"repo_root": None, "repo": Path(cwd).resolve().name, "branch": None, "head": None}


def git_env() -> dict[str, str]:
    """The environment without GIT_* overrides, and with every git prompt turned off."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return {**env, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}


def _run_git(repo_root: str, args: list[str], *, empty_exit: int = 0) -> str | None:
    """Output of git, or None if it failed. `empty_exit` is the exit code that only means "nothing found"."""
    git = programs.find("git")
    if git is None:
        return None
    try:
        proc = subprocess.run(
            [git, *_SAFE_GIT, "-C", repo_root, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2,
            check=False,
            stdin=subprocess.DEVNULL,
            # A partial clone could otherwise fetch missing objects with a command from its own config.
            env={**git_env(), "GIT_ALLOW_PROTOCOL": "none", "GIT_NO_LAZY_FETCH": "1"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode not in (0, empty_exit):
        return None
    return proc.stdout


def _unsafe_config(root: str) -> str | None:
    """Why `git status` could start a program chosen by this repository, or None if it cannot."""
    found = _run_git(
        root,
        ["config", "--show-scope", "--includes", "--name-only", "--get-regexp", r"^filter\..*\.(clean|process)$"],
        empty_exit=1,
    )
    if found is None:
        return "the repository's git config could not be checked"
    if any(line.split("\t")[0] in ("local", "worktree") for line in found.splitlines()):
        return "the repository's git config names filter programs"
    return None


def git_checkpoint(cwd: str | None) -> dict[str, Any]:
    """Branch, HEAD, changed file names and diff statistics of the repository at `cwd`. No file content."""
    meta = read_git_meta(cwd)
    snap: dict[str, Any] = {"repo": meta["repo"], "branch": meta["branch"], "head": meta["head"], "dirty": None}
    root = meta["repo_root"]
    if not root:
        return snap
    unsafe = _unsafe_config(root)
    if unsafe:
        snap["skipped"] = unsafe
        return snap
    status = _run_git(root, ["status", "--porcelain", "-z", "--ignore-submodules=all"])
    if status is not None:
        entries = [entry for entry in status.split("\0") if entry]
        snap["dirty"] = bool(entries)
        snap["changed_files_count"] = len(entries)
        snap["changed_files"] = entries[:50]
    stat = _run_git(root, ["diff", "--no-ext-diff", "--no-textconv", "--ignore-submodules=all", "--stat", "HEAD"])
    if stat:
        snap["diff_stat"] = stat.strip()[:2000]
    return snap


def hash_workspace_file(path_str: str, cwd: str | None) -> dict[str, Any]:
    """Resolve `path_str` against `cwd` and return `{path, exists, size, sha256}`.

    Paths that resolve outside the repository root (or outside `cwd` when there is
    no repository, or when `cwd` is unknown) are not read: the result carries
    `outside_workspace=True` and no hash, size or existence probe.
    """
    outside: dict[str, Any] = {
        "path": path_str,
        "exists": None,
        "size": None,
        "sha256": None,
        "outside_workspace": True,
    }
    if not cwd:
        return outside
    meta = read_git_meta(cwd)
    boundary = Path(meta["repo_root"]).resolve() if meta.get("repo_root") else Path(cwd).expanduser().resolve()
    raw_path = Path(path_str).expanduser()
    candidate = raw_path if raw_path.is_absolute() else (Path(cwd).expanduser() / raw_path)
    resolved = candidate.resolve()  # follows symlinks, so a link pointing outside fails confinement
    if not resolved.is_relative_to(boundary):
        return {**outside, "path": str(candidate)}
    digest, size = redact.sha256_file(resolved)
    return {
        "path": str(resolved),
        "exists": resolved.exists(),
        "size": size,
        "sha256": digest,
    }
