"""Record files: one plain `seg-NNNNNN.jsonl` being written, and finished ones packed into a zip per month.

The bytes of a record file never change when it is packed, so the hash chain covers both forms.
What a zip says about itself is not trusted: names, sizes and duplicates are checked on every read.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import struct
import sys
import tempfile
import time
import zipfile
import zlib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from . import config, filelock

MAX_SEGMENT_BYTES = 128 * 1024 * 1024  # a larger file stays plain, and a larger member is refused
MAX_PACK_BYTES = 2 * 1024 * 1024 * 1024  # well below the 4 GB where the zip format changes
MAX_PACK_MEMBERS = 10_000
_SEGMENT = re.compile(r"seg-(\d{6})\.jsonl", re.ASCII)
_PACK = re.compile(r"\d{4}-\d{2}\.zip", re.ASCII)
_MONTH = re.compile(r"\d{4}-(0[1-9]|1[0-2])(?=-)", re.ASCII)
_TEMP_PREFIX = ".pack-"

_LOCAL = struct.Struct("<4s5H3L2H")
_CENTRAL = struct.Struct("<4s6H3L5H2L")
_END = struct.Struct("<4s4H2LH")


class PackError(ValueError):
    """A zip that cannot be read safely. The message names it."""


@dataclass(frozen=True)
class Segment:
    """One record file. After a crash while packing, both copies can exist; the plain one is read."""

    number: int
    plain: Path | None
    pack: Path | None
    size: int  # bytes on disk

    @property
    def name(self) -> str:
        return file_name(self.number)

    def open(self) -> BinaryIO:
        if self.plain is not None:
            try:
                return self.plain.open("rb")
            except FileNotFoundError:  # packed since it was listed
                return self.open_packed()
        return self.open_packed()

    def open_packed(self) -> BinaryIO:
        for pack in [self.pack] if self.pack else packs():
            with _opened(pack) as (zf, members):
                if self.name in members:
                    return io.BytesIO(_read_member(zf, members[self.name]))
        raise FileNotFoundError(f"{self.name} is gone")


def file_name(number: int) -> str:
    return f"seg-{number:06d}.jsonl"


# ---- reading ---------------------------------------------------------------


@contextlib.contextmanager
def _opened(pack: Path) -> Iterator[tuple[zipfile.ZipFile, dict[str, zipfile.ZipInfo]]]:
    """An open zip and its members by name. Anything FlightBox would not have written is refused."""
    try:
        with zipfile.ZipFile(pack) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_PACK_MEMBERS:
                raise PackError("too many files in it")
            members: dict[str, zipfile.ZipInfo] = {}
            for info in infos:
                name = info.filename
                if not _SEGMENT.fullmatch(name) or info.orig_filename != name:
                    raise PackError(f"unexpected file {name[:80]!r} in it")
                if name in members:
                    raise PackError(f"{name} is in it twice")
                if info.flag_bits & 1 or info.compress_type != zipfile.ZIP_DEFLATED:
                    raise PackError(f"{name} is stored in an unexpected way")
                if info.file_size > MAX_SEGMENT_BYTES or info.compress_size > MAX_SEGMENT_BYTES:
                    raise PackError(f"{name} is too large")
                members[name] = info
            yield zf, members
    except FileNotFoundError:
        raise
    except (OSError, ValueError, RuntimeError, EOFError, zipfile.BadZipFile, zlib.error, struct.error) as exc:
        detail = exc if isinstance(exc, PackError) else f"damaged or unreadable ({type(exc).__name__}: {exc})"
        raise PackError(f"{pack.name}: {detail}") from exc


def _read_member(zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes:
    """The content. Small steps, so that a zip bomb is never unpacked further than its declared size."""
    out = bytearray()
    with zf.open(info) as src:
        while chunk := src.read(1024 * 1024):
            out += chunk
    if len(out) != info.file_size:
        raise PackError(f"{info.filename} is cut short")
    return bytes(out)


def packs() -> list[Path]:
    folder = config.segments_dir()
    if not folder.is_dir():
        return []
    return sorted(p for p in folder.iterdir() if _PACK.fullmatch(p.name) and p.is_file())


def list_plain() -> list[Segment]:
    """The files that are not packed, oldest first. The last one is being written."""
    folder = config.segments_dir()
    if not folder.is_dir():
        return []
    found = []
    for path in folder.iterdir():
        match = _SEGMENT.fullmatch(path.name)
        if match and path.is_file():
            with contextlib.suppress(FileNotFoundError):  # packed or pruned meanwhile
                found.append(Segment(int(match[1]), path, None, path.stat().st_size))
    return sorted(found, key=lambda s: s.number)


def list_all(problems: list[str] | None = None) -> list[Segment]:
    """Every record file, oldest first. An unreadable zip raises, or is named in `problems` and left out."""
    # Plain files first: a file that is packed in between is then found in its zip.
    found = {s.number: s for s in list_plain()}
    in_pack: set[int] = set()
    for pack in packs():
        try:
            with _opened(pack) as (_, members):
                sizes = {int(name[4:10]): info.compress_size for name, info in members.items()}
            if in_pack & sizes.keys():
                raise PackError(f"{pack.name}: {file_name(min(in_pack & sizes.keys()))} is in another zip too")
        except FileNotFoundError:  # pruned meanwhile
            continue
        except PackError as exc:
            if problems is None:
                raise
            problems.append(str(exc))
            continue
        in_pack |= sizes.keys()
        for number, size in sizes.items():
            plain = found.get(number)
            found[number] = Segment(number, plain.plain if plain else None, pack, (plain.size if plain else 0) + size)
    return [found[n] for n in sorted(found)]


# ---- writing ---------------------------------------------------------------


@dataclass(frozen=True)
class _Member:
    name: str
    when: tuple[int, int]  # time and date in the zip format
    crc: int
    size: int
    data: bytes  # compressed


def _dos_time(seconds: float) -> tuple[int, int]:
    t = time.gmtime(seconds)
    if not 1980 <= t.tm_year <= 2107:
        return 0, 0x21
    return t.tm_hour << 11 | t.tm_min << 5 | t.tm_sec // 2, (t.tm_year - 1980) << 9 | t.tm_mon << 5 | t.tm_mday


def _compress(name: str, content: bytes, mtime: float) -> _Member:
    deflate = zlib.compressobj(6, zlib.DEFLATED, -15)
    data = deflate.compress(content) + deflate.flush()
    return _Member(name, _dos_time(mtime), zlib.crc32(content), len(content), data)


def _raw_member(fh: BinaryIO, info: zipfile.ZipInfo) -> _Member:
    """A packed member as it is, still compressed."""
    fh.seek(info.header_offset)
    head = _LOCAL.unpack(fh.read(_LOCAL.size))
    fh.seek(head[9] + head[10], os.SEEK_CUR)
    data = fh.read(info.compress_size)
    if head[0] != b"PK\x03\x04" or len(data) != info.compress_size:
        raise PackError(f"{info.filename} is cut short")
    y, mo, d, h, mi, s = info.date_time
    return _Member(
        info.filename, (h << 11 | mi << 5 | s // 2, (y - 1980) << 9 | mo << 5 | d), info.CRC, info.file_size, data
    )


def _raw_members(pack: Path, leave_out: frozenset[str] = frozenset()) -> Iterator[_Member]:
    with _opened(pack) as (_, members), pack.open("rb") as fh:
        for name, info in members.items():
            if name not in leave_out:
                yield _raw_member(fh, info)


def _write_pack(out: BinaryIO, members: Iterator[_Member]) -> None:
    """Write a plain zip. `zipfile` cannot copy a member without unpacking it, and a month can hold gigabytes."""
    central = bytearray()
    count = offset = 0
    for m in members:
        name = m.name.encode("ascii")
        # Version 2.0, no flags, method 8 (deflate). Made by Unix (3), so the file mode counts: 0600.
        common = (20, 0, 8, *m.when, m.crc, len(m.data), m.size, len(name), 0)
        out.write(_LOCAL.pack(b"PK\x03\x04", *common) + name + m.data)
        central += _CENTRAL.pack(b"PK\x01\x02", 3 << 8 | 20, *common, 0, 0, 0, 0o100600 << 16, offset) + name
        offset += _LOCAL.size + len(name) + len(m.data)
        count += 1
        if offset > MAX_PACK_BYTES or count > MAX_PACK_MEMBERS:
            raise PackError("the zip of this month is full")
    out.write(central + _END.pack(b"PK\x05\x06", 0, 0, count, count, len(central), offset, 0))


def _sync_folder(folder: Path) -> None:
    if sys.platform != "win32":
        fd = os.open(str(folder), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _replace_pack(
    pack: Path, *, add: _Member | None = None, content: bytes = b"", leave_out: frozenset[str] = frozenset()
) -> None:
    """Write the new zip beside the old one, read it back, and only then let it take the old one's place."""

    def wanted() -> Iterator[_Member]:
        if pack.exists():
            yield from _raw_members(pack, leave_out)
        if add:
            yield add

    fd, name = tempfile.mkstemp(dir=str(pack.parent), prefix=_TEMP_PREFIX, suffix=".tmp")  # created 0600
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as out:
            _write_pack(out, wanted())
            out.flush()
            os.fsync(out.fileno())
        for old, new in zip(wanted(), _raw_members(tmp), strict=True):
            if old != new:
                raise PackError(f"{pack.name}: {old.name} was not copied correctly")
        if add:
            with _opened(tmp) as (zf, members):
                packed = _read_member(zf, members[add.name])
            if packed != content:
                raise PackError(f"{pack.name}: {add.name} was not packed correctly")
        os.replace(tmp, pack)
        _sync_folder(pack.parent)
    finally:
        tmp.unlink(missing_ok=True)


def month_of(line: bytes) -> str | None:
    """`YYYY-MM` (UTC) of a record, or None if the line is not one."""
    try:
        rec: Any = json.loads(line)
    except (ValueError, RecursionError):
        return None
    ts = rec.get("ts") if isinstance(rec, dict) else None
    match = _MONTH.match(ts) if isinstance(ts, str) else None
    return match[0] if match else None


def _pack_one(seg: Segment) -> str | None:
    """Move one finished file into the zip of the month it starts in. Returns the zip's name."""
    if seg.plain is None or seg.size > MAX_SEGMENT_BYTES:
        return None
    with seg.plain.open("rb") as fh:
        month = month_of(fh.readline())
        if month is None:
            return None  # damaged: keep it as it is
        fh.seek(0)
        content = fh.read()
        mtime = os.fstat(fh.fileno()).st_mtime
    pack = config.segments_dir() / f"{month}.zip"
    packed = None
    if pack.exists():
        with _opened(pack) as (zf, members):
            if seg.name in members:  # a crash came between packing and deleting
                packed = _read_member(zf, members[seg.name])
    if packed is None:
        _replace_pack(pack, add=_compress(seg.name, content, mtime), content=content)
    elif packed != content:
        raise PackError(f"{pack.name}: {seg.name} differs from the plain file beside it")
    seg.plain.unlink()
    return pack.name


def pack_finished(limit: int | None = None) -> dict[str, list[str]]:
    """Pack finished files, at most `limit`. Returns what went into which zip.

    Needs no ledger lock: a finished file is never written again, and pruning takes the pack lock too.
    So other sessions keep recording meanwhile. A failure is logged and leaves the plain file.
    """
    done: dict[str, list[str]] = {}
    plain = list_plain()
    if len(plain) < 2:
        return done
    try:
        with filelock.locked(config.pack_lock_path(), timeout=0):
            for left in config.segments_dir().glob(f"{_TEMP_PREFIX}*.tmp"):
                left.unlink()  # from a run that was killed
            plain = list_plain()
            with plain[-1].open() as fh:
                if not fh.readline().endswith(b"\n"):
                    return done  # the chain still continues from the file before this one
            for seg in plain[:-1]:
                try:
                    pack = _pack_one(seg)
                except (OSError, ValueError) as exc:
                    config.log_error("pack", exc)
                    continue
                if pack:
                    done.setdefault(pack, []).append(seg.name)
                    if limit is not None and sum(map(len, done.values())) >= limit:
                        break
    except TimeoutError:
        pass  # another session is packing or pruning
    except OSError as exc:
        config.log_error("pack", exc)
    return done


def remove(doomed: list[Segment]) -> list[Segment]:
    """Delete record files, packed or not. The caller holds the pack lock. Returns what is really gone."""
    gone: list[Segment] = []
    for pack in dict.fromkeys(s.pack for s in doomed):
        group = [s for s in doomed if s.pack == pack]
        try:
            if pack is not None:
                names = frozenset(s.name for s in group)
                with _opened(pack) as (_, members):
                    empty = members.keys() <= names
                if empty:
                    pack.unlink()
                else:
                    _replace_pack(pack, leave_out=names)
        except (OSError, ValueError) as exc:
            config.log_error("prune", exc)
            continue
        for seg in group:
            try:
                if seg.plain is not None:
                    seg.plain.unlink()
            except OSError as exc:
                config.log_error("prune", exc)
                continue
            gone.append(seg)
    return sorted(gone, key=lambda s: s.number)
