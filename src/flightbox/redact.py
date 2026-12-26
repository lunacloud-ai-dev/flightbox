"""Secret and PII scrubbing, HMAC digests, file hashing, and payload sizing."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from pathlib import Path
from typing import Any

from . import secrets

_SCRUB_PATTERNS: tuple[re.Pattern[str], ...] = (
    *secrets.PROVIDER_SECRET_PATTERNS,
    secrets.BEARER_TOKEN,
    secrets.SECRET_ASSIGN,
    *secrets.COMMAND_SECRETS,
    secrets.US_SSN,
)

_MINIMAL_ALLOWED_KEYS = frozenset(
    {
        "tool_name",
        "file_path",
        "status",
        "exit_code",
        "model",
        "stop_reason",
        "hashes",
        "before_sha256",
        "after_sha256",
        "changed",
        "size",
        "counts",
        "repo",
        "branch",
        "head",
        "dirty",
        "changed_files_count",
        "reason",
        "tag",
        "severity",
        "event",
        "client",
        "error_type",
        "decision",
        "decided_by",
        "permission",
        "duration_ms",
        "reasoning_form",
        "host_label",
        "coverage",
        "from_mode",
        "to_mode",
        "source",
        "latency_ms",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "subagent_id",
        "subagent_type",
        "outside_workspace",
        "stage",
        "pruned_through_seq",
        "checkpoint_hash",
        "segments_removed",
        "flight_id",
        "gap_context",
        "gap_count",
        "message_id",
        "continued",
    }
)


def scrub_text(text: str) -> tuple[str, int]:
    """Replace detected secrets and strict PII with `[REDACTED]`. Return `(scrubbed, count)`."""
    count = 0

    def _sub(match: re.Match[str]) -> str:
        nonlocal count
        val = match.group(0)
        if "[REDACTED" in val:
            return val
        count += 1
        if "secret" not in match.re.groupindex:
            return "[REDACTED]"
        start = match.start("secret") - match.start()
        return val[:start] + "[REDACTED]" + val[start + len(match["secret"]) :]

    out = text
    for pat in _SCRUB_PATTERNS:
        out = pat.sub(_sub, out)

    def _cc_sub(match: re.Match[str]) -> str:
        nonlocal count
        val = match.group(0)
        if secrets.luhn_valid(val):
            count += 1
            return "[REDACTED]"
        return val

    out = secrets.CREDIT_CARD.sub(_cc_sub, out)
    return out, count


def hmac_text(raw: str, salt: bytes) -> str:
    """Compute keyed HMAC-SHA256 hex digest (falls back to SHA-256 if salt is empty)."""
    data = raw.encode("utf-8", "replace")
    if salt:
        return hmac.new(salt, data, hashlib.sha256).hexdigest()
    return hashlib.sha256(data).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path, *, max_bytes: int = 32 * 1024 * 1024) -> tuple[str | None, int | None]:
    """Stream-hash a regular file up to `max_bytes`. Returns `(hex_or_None, size_or_None)`."""
    try:
        if not path.is_file():
            return None, None
        size = path.stat().st_size
        if size > max_bytes:
            return None, size
        digest = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest(), size
    except OSError:
        return None, None


def _truncate_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    encoded = text.encode("utf-8", "replace")
    if len(encoded) <= max_bytes:
        return text, False
    cut = encoded[:max_bytes].decode("utf-8", "ignore")
    return cut, True


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=True, separators=(",", ":"))


_SENSITIVE_KEY = re.compile(
    r"(?i)(?:passw(?:or)?d|passphrase|secret|credential|api[_-]?key|access[_-]?key|private[_-]?key"
    r"|authorization|cookie|(?:^|[_-])(?:token|pwd|pass)$|[a-z](?:Token)$)"
)
_SECRET_OPTION = re.compile(secrets.SECRET_OPTION_NAME)
_SCAN_CHARS = 64 * 1024  # longest single string that is scanned
_SCAN_TOTAL = 512 * 1024  # and per event, so one huge tool result cannot outlast the hook timeout
_CUT_MARGIN = 1024  # dropped after a cut, so half a secret at the cut is never stored


class _Scrubber:
    """Redact every string in a JSON value, within a fixed amount of work per event."""

    def __init__(self) -> None:
        self.redactions = 0
        self.truncated = False
        self._left = _SCAN_TOTAL

    def text(self, value: str) -> str:
        limit = min(_SCAN_CHARS, self._left)
        cut = len(value) > limit
        part = value[:limit]
        self._left -= len(part)
        clean, count = scrub_text(part)
        self.redactions += count
        if cut:
            self.truncated = True
            clean = clean[: max(0, len(clean) - _CUT_MARGIN)]
        return clean

    def value(self, val: Any, key: str = "") -> Any:
        secret = bool(_SENSITIVE_KEY.search(key))
        if secret and val and isinstance(val, (str, int, float)) and not isinstance(val, bool):
            self.redactions += 1
            return "[REDACTED]"
        if isinstance(val, str):
            return self.text(val)
        if isinstance(val, list):
            # In a list of arguments the password is the item after `--password`.
            named = [False, *(isinstance(item, str) and bool(_SECRET_OPTION.fullmatch(item)) for item in val)]
            return [self.value(item, "password" if after else key) for item, after in zip(val, named, strict=False)]
        if isinstance(val, dict):
            return {self.text(str(k)): self.value(v, key if secret else str(k)) for k, v in val.items()}
        return val


def clean_label(value: Any, limit: int = 200) -> str | None:
    """Redact and shorten a value kept as metadata, such as a tool or branch name."""
    if not isinstance(value, str) or not value:
        return None
    return scrub_text(value[: limit * 4])[0][:limit]


def _bound(val: Any, max_bytes: int) -> tuple[Any, bool]:
    if isinstance(val, str):
        return _truncate_utf8(val, max_bytes)
    if isinstance(val, (dict, list)):
        text = _canonical_json(val)
        if len(text) > max_bytes:
            return text[:max_bytes], True
    return val, False


def prepare_payload(payload: dict[str, Any], *, max_bytes: int, salt: bytes) -> tuple[dict[str, Any], int, bool]:
    """Return `(stored payload, redactions, truncated)`.

    `raw_hmac` commits to the original payload with a key that never leaves this machine. Then
    secrets are removed, and only after that is each top-level field cut to `max_bytes`.
    With `max_bytes` 0 (preset `minimal`) only metadata fields are kept.
    """
    raw_hmac = hmac_text(_canonical_json(payload), salt)
    kept = payload if max_bytes else {k: v for k, v in payload.items() if k in _MINIMAL_ALLOWED_KEYS}
    scrubber = _Scrubber()
    out: dict[str, Any] = {}
    cut_fields = []
    for key, val in kept.items():
        scrubber.truncated = False
        out[key], cut = _bound(scrubber.value(val, key), max_bytes or 1024)
        if cut or scrubber.truncated:
            cut_fields.append(key)
    truncated = bool(cut_fields)
    out["raw_hmac"] = raw_hmac
    if truncated:
        out["truncated_fields"] = cut_fields
    if not max_bytes:
        out["omitted_by_preset"] = True
    return out, scrubber.redactions, truncated
