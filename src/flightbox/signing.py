"""Optional signatures made with OpenSSH's `ssh-keygen -Y` (OpenSSH 8.1 or later).

A hook must never wait for a passphrase, so `ssh-keygen` runs without a terminal and without an
askpass program unless the user started the command by hand.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from . import config

NAMESPACE = "flightbox"
_SIGNATURE_RE = re.compile(r"-----BEGIN SSH SIGNATURE-----\n[A-Za-z0-9+/=\n]+-----END SSH SIGNATURE-----\n?")


class SigningError(RuntimeError):
    """A signature could not be made; the message says why."""


def _run(
    tool: str, args: list[str], data: bytes = b"", *, interactive: bool = False
) -> subprocess.CompletedProcess[bytes]:
    env = dict(os.environ)
    if not interactive:
        for name in ("SSH_ASKPASS", "DISPLAY", "WAYLAND_DISPLAY"):
            env.pop(name, None)
        env["SSH_ASKPASS_REQUIRE"] = "never"
    try:
        return subprocess.run(
            [tool, *args],
            input=data,
            capture_output=True,
            timeout=120 if interactive else 5,
            check=False,
            env=env,
            start_new_session=not interactive and os.name != "nt",  # no terminal to ask on
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise SigningError(f"ssh-keygen did not run: {exc}") from None


def tool_problem(tool: str | None) -> str | None:
    """Why `tool` cannot sign, or None if it can."""
    if not tool:
        return "no ssh-keygen path is set"
    if not os.path.isabs(tool) or not os.path.isfile(tool):
        return f"no ssh-keygen at {tool}"
    try:
        # Without arguments, a version that can sign asks for the missing namespace.
        message = _run(tool, ["-Y", "sign"]).stderr.decode("utf-8", "replace")
    except SigningError as exc:
        return str(exc)
    if "missing namespace" not in message:
        return f"{tool} cannot sign; OpenSSH 8.1 or later is needed"
    return None


def problem(cfg: dict[str, Any]) -> str | None:
    """Why signing is off, or None when it is on. Starts no process, so `status` stays quick."""
    signing = cfg.get("signing") or {}
    tool, key = signing.get("ssh_keygen"), signing.get("ssh_key")
    if not tool:
        return "no ssh-keygen path is set"
    if not os.path.isfile(tool):
        return f"no ssh-keygen at {tool}"
    if not key:
        return "no signing key is set"
    if not os.path.isfile(key):
        return f"no signing key at {key}"
    return None


def _public_key(tool: str, key: str) -> str:
    pub = Path(key if key.endswith(".pub") else f"{key}.pub")
    if pub.is_file():
        text = pub.read_text(encoding="utf-8", errors="replace")
    else:
        done = _run(tool, ["-y", "-P", "", "-f", key])
        if done.returncode != 0:
            raise SigningError(f"cannot read the public key of {key}; put its .pub file next to it")
        text = done.stdout.decode("utf-8", "replace")
    parts = text.split()
    if (
        len(parts) < 2
        or not re.fullmatch(r"[A-Za-z0-9@.-]+", parts[0])
        or not re.fullmatch(r"[A-Za-z0-9+/=]+", parts[1])
    ):
        raise SigningError(f"{pub} does not hold a public key")
    return f"{parts[0]} {parts[1]}"


def configure(tool: str, key: str) -> dict[str, str]:
    """Check that `tool` can sign with `key`, then return the settings to save.

    Also writes our own allowed-signers file, so that `verify` can check our own signatures.
    """
    tool = os.path.abspath(os.path.expanduser(tool))
    key = os.path.abspath(os.path.expanduser(key))
    reason = tool_problem(tool)
    if reason:
        raise SigningError(reason)
    if not os.path.isfile(key):
        raise SigningError(f"no signing key at {key}")
    identity = re.sub(r"[^A-Za-z0-9._@-]", "-", f"{config.username()}@{config.hostname()}")
    signers = config.data_dir() / "allowed_signers"
    settings = {"ssh_keygen": tool, "ssh_key": key, "identity": identity, "allowed_signers": str(signers)}
    public = _public_key(tool, key)
    try:
        sign(b"flightbox self-test", {"signing": settings})
    except SigningError as exc:
        raise SigningError(f"{exc}. Hooks cannot ask for a passphrase: use ssh-agent or a key without one") from None
    config.ensure_dirs()
    config.atomic_write_text(signers, f'{identity} namespaces="{NAMESPACE}" {public}\n')
    return settings


def sign(data: bytes, cfg: dict[str, Any], *, interactive: bool = False) -> str:
    """An armored SSH signature of `data`."""
    reason = problem(cfg)
    if reason:
        raise SigningError(f"signing is off: {reason}")
    signing = cfg["signing"]
    done = _run(
        signing["ssh_keygen"], ["-Y", "sign", "-f", signing["ssh_key"], "-n", NAMESPACE], data, interactive=interactive
    )
    text = done.stdout.decode("utf-8", "replace").replace("\r\n", "\n")
    if done.returncode != 0 or not _SIGNATURE_RE.fullmatch(text):
        lines = done.stderr.decode("utf-8", "replace").strip().splitlines()
        raise SigningError(f"ssh-keygen could not sign: {lines[-1] if lines else done.returncode}")
    return text


def verify(data: bytes, signature: str, signers: str, tool: str) -> tuple[bool, str]:
    """`(True, signer)` if `signature` over `data` was made by a key listed in `signers`."""
    if not os.path.isfile(signers):
        return False, f"no allowed-signers file at {signers}"
    if not _SIGNATURE_RE.fullmatch(signature.replace("\r\n", "\n")):
        return False, "not an SSH signature"
    with tempfile.TemporaryDirectory(prefix="flightbox-") as folder:
        sig = Path(folder) / "sig"
        sig.write_text(signature, encoding="utf-8", newline="\n")
        try:
            found = _run(tool, ["-Y", "find-principals", "-f", signers, "-s", str(sig)])
            names = found.stdout.decode("utf-8", "replace").splitlines() if found.returncode == 0 else []
            signer = names[0].strip() if names else ""
            if not signer or signer.startswith("-"):
                return False, "the signing key is not in the allowed-signers file"
            done = _run(tool, ["-Y", "verify", "-f", signers, "-I", signer, "-n", NAMESPACE, "-s", str(sig)], data)
        except SigningError as exc:
            return False, str(exc)
    return (True, signer) if done.returncode == 0 else (False, "the signature does not match")


def find_tool(cfg: dict[str, Any]) -> str | None:
    """`ssh-keygen` for checking signatures: the configured one, else the one on PATH."""
    saved = (cfg.get("signing") or {}).get("ssh_keygen")
    return saved if saved and os.path.isfile(saved) else shutil.which("ssh-keygen")
