"""Packing finished record files into monthly zips: nothing may be lost, changed or read twice."""

from __future__ import annotations

import json
import os
import stat
import struct
import subprocess
import sys
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest import mock

from helpers import Case

from flightbox import bundle, config, filelock, ledger, segments

KEEP_ALL = {"max_segment_bytes": 2000, "retention_max_mb": 0, "retention_max_days": 0}


class PackCase(Case):
    def fill(self, *times: str, count: int = 12, **settings: Any) -> dict[str, Any]:
        """Records at each of these times, in files of about three records."""
        times = times or ("2026-01-10T00:00:00Z",)
        with mock.patch.object(config, "now_iso", return_value=times[0]):
            cfg = self.turn_on(**{**KEEP_ALL, **settings})
        for month, when in enumerate(times):
            with mock.patch.object(config, "now_iso", return_value=when):
                for i in range(count):
                    self.add(f"text-{month}-{i} " + "x" * 300, flight=f"m{month}-{i}", cfg=cfg)
        return cfg

    def pack_names(self) -> list[str]:
        return [p.name for p in segments.packs()]

    def plain_names(self) -> list[str]:
        return [s.name for s in segments.list_plain()]

    def content(self) -> bytes:
        out = b""
        for seg in ledger.list_segments():
            with seg.open() as fh:
                out += fh.read()
        return out

    def rewrite(self, pack: Path, *members: tuple[Any, bytes], **options: Any) -> None:
        with zipfile.ZipFile(pack, "w", zipfile.ZIP_DEFLATED, **options) as zf:
            for name, data in members:
                zf.writestr(name, data)


class PackingTests(PackCase):
    def test_records_are_the_same_before_and_after(self) -> None:
        self.fill("2026-01-10T00:00:00Z", "2026-02-10T00:00:00Z")
        before, records = self.content(), self.events()
        self.ok("pack")
        self.assertEqual(self.pack_names(), ["2026-01.zip", "2026-02.zip"])
        self.assertEqual(len(self.plain_names()), 1)
        self.assertEqual(self.content(), before)
        self.assertEqual(self.events(), records)
        self.assertIn("Nothing to pack", self.ok("pack"))

    def test_every_command_reads_packed_and_plain_records(self) -> None:
        cfg = self.fill(count=20)
        self.ok("pack")
        self.add("newest words", flight="m0-0", cfg=cfg)
        self.ok("verify", "--strict")
        for indexed in (True, False):
            if not indexed:
                config.index_db_path().unlink()
            self.assertIn("text-0-0 ", self.ok("timeline", "m0-0"))
            self.assertIn("newest words", self.ok("timeline", "m0-0"))
            self.assertIn("text-0-0 ", self.ok("trace", "m0-0"))
            self.assertIn("m0-7", self.ok("search", "text-0-7"))
            self.assertEqual(json.loads(self.ok("show", "2", "--json"))["seq"], 2)
        self.assertEqual(ledger.reindex()["events_indexed"], len(self.events()))
        path = self.root / "b.zip"
        self.ok("bundle", "--flight", "m0-0", "--no-sign", "-o", str(path))
        self.assertTrue(bundle.verify_bundle(path)["ok"])
        status = json.loads(self.ok("status", "--json"))
        on_disk = sum(p.stat().st_size for p in config.segments_dir().iterdir())
        self.assertLess(status["disk_bytes"], on_disk)
        self.assertGreater(status["disk_bytes"], on_disk * 0.6)
        self.assertEqual(status["events"], len(self.events()))

    def test_other_tools_can_open_the_zip(self) -> None:
        self.fill()
        self.ok("pack")
        pack = segments.packs()[0]
        with zipfile.ZipFile(pack) as zf:
            self.assertIsNone(zf.testzip())
            info = zf.infolist()[0]
            self.assertEqual(info.external_attr >> 16, 0o100600)
            self.assertGreaterEqual(info.date_time[0], 2026)
        if sys.platform != "win32":
            self.assertEqual(stat.S_IMODE(pack.stat().st_mode), 0o600)

    def test_a_new_month_finishes_the_file(self) -> None:
        cfg = self.turn_on(**{**KEEP_ALL, "max_segment_bytes": 10**7})
        for when in (
            "2098-01-31T23:59:59Z",
            "2098-02-01T00:00:00Z",
            "2098-01-31T23:59:59Z",
        ):  # the clock goes back once
            with mock.patch.object(config, "now_iso", return_value=when):
                self.add(cfg=cfg)
        self.assertEqual(len(self.plain_names()), 3)
        self.ok("pack")
        self.assertEqual(self.pack_names()[-1], "2098-01.zip")
        self.ok("verify")

    def test_hooks_pack_one_file_when_a_turn_ends(self) -> None:
        self.fill()
        waiting = len(self.plain_names())
        self.send("claude", {"hook_event_name": "PreToolUse", "session_id": "s", "tool_name": "Bash"})
        self.assertEqual(self.pack_names(), [])
        self.send("claude", {"hook_event_name": "Stop", "session_id": "s"})
        self.assertEqual(self.pack_names(), ["2026-01.zip"])
        packed = [s for s in ledger.list_segments() if s.pack]
        self.assertEqual(len(packed), 1)
        self.assertGreaterEqual(len(self.plain_names()), waiting - 1)
        self.ok("verify")

    def test_the_last_whole_record_stays_plain(self) -> None:
        self.fill()
        active = segments.list_plain()[-1].plain
        assert active
        active.write_bytes(b'{"seq":')  # the first record of a new file was cut off
        self.assertEqual(segments.pack_finished(), {})
        self.add("after the crash")
        self.assertEqual(self.events()[-2]["kind"], "recorder_gap")


class CrashTests(PackCase):
    def test_a_crash_at_any_step_loses_and_repeats_nothing(self) -> None:
        real_unlink = Path.unlink

        def keep_records(path: Path, missing_ok: bool = False) -> None:
            if path.suffix == ".jsonl":
                raise PermissionError("in use")
            real_unlink(path, missing_ok)

        steps = {
            "write": mock.patch("flightbox.segments._write_pack", side_effect=OSError("disk full")),
            "replace": mock.patch("flightbox.segments.os.replace", side_effect=PermissionError("in use")),
            "delete": mock.patch.object(Path, "unlink", keep_records),
        }
        self.fill()
        before = self.content()
        for step, broken in steps.items():
            with self.subTest(step):
                with broken:
                    self.assertEqual(segments.pack_finished(), {})
                self.assertEqual(self.content(), before)
                self.assertEqual(ledger.verify_ledger()["problems"], [])
                self.assertEqual(list(config.segments_dir().glob(".pack-*")), [])
        self.ok("pack")
        self.assertEqual(self.content(), before)
        self.assertEqual(len(self.plain_names()), 1)

    def test_a_bad_copy_never_replaces_the_original(self) -> None:
        self.fill()
        before = self.content()
        with mock.patch("flightbox.segments._read_member", return_value=b"other"):
            self.assertEqual(segments.pack_finished(), {})
        self.assertEqual((self.pack_names(), self.content()), ([], before))

    def test_two_copies_that_differ_are_kept_and_reported(self) -> None:
        self.fill()
        seg = segments.list_plain()[0]
        assert seg.plain
        original = seg.plain.read_bytes()
        segments.pack_finished(limit=1)
        seg.plain.write_bytes(original.replace(b"text-0-0", b"text-0-9"))
        self.assertEqual(self.cli("pack")[0], 1)
        self.assertTrue(seg.plain.exists())
        self.assertIn("differ", self.cli("verify")[2])

    def test_leftovers_of_a_killed_run_are_removed(self) -> None:
        self.fill()
        left = config.segments_dir() / ".pack-x.tmp"
        left.write_bytes(b"half")
        self.ok("pack")
        self.assertFalse(left.exists())

    def test_a_reader_finds_a_file_that_was_packed_after_it_was_listed(self) -> None:
        self.fill()
        listed = ledger.list_segments()
        before = self.content()
        self.ok("pack")
        read = b""
        for seg in listed:
            with seg.open() as fh:
                read += fh.read()
        self.assertEqual(read, before)


class ConcurrencyTests(PackCase):
    def test_recording_goes_on_while_another_session_packs(self) -> None:
        cfg = self.fill()
        with filelock.locked(config.pack_lock_path()):
            self.assertEqual(segments.pack_finished(), {})
            self.add("meanwhile", cfg=cfg)
        self.ok("verify")

    def test_processes_that_record_and_pack_at_once(self) -> None:
        self.turn_on(**KEEP_ALL)
        code = (
            "import sys; from flightbox import ledger, segments\n"
            "for i in range(25):\n"
            "    ledger.append_event(flight_id=sys.argv[1], client='c', kind='user_prompt', payload={'prompt': 'x' * 300})\n"
            "    segments.pack_finished(limit=1)\n"
            "    assert not ledger.verify_ledger()['problems'], ledger.verify_ledger()\n"
        )
        src = str(Path(segments.__file__).parent.parent)

        def run(name: str) -> subprocess.CompletedProcess[str]:
            env = {**os.environ, "PYTHONPATH": src}
            return subprocess.run([sys.executable, "-c", code, name], env=env, capture_output=True, text=True)

        with ThreadPoolExecutor(3) as pool:
            for done in pool.map(run, ("a", "b", "c")):
                self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(len(self.events("user_prompt")), 75)
        self.ok("pack")
        self.ok("verify")


class PackedRetentionTests(PackCase):
    def test_old_records_leave_the_zip_and_pinned_ones_stay(self) -> None:
        self.fill(count=20)
        self.ok("pack")
        ledger.pin_flight("m0-0")
        total = len(segments.list_all())
        dry = ledger.prune_segments(max_days=30)
        self.assertEqual(self.ok("verify")[:10], "verify: OK")
        done = ledger.prune_segments(max_days=30, dry_run=False)
        self.assertEqual(done["removed_segments"], dry["removed_segments"])
        self.assertGreaterEqual(done["skipped_pinned"], 1)
        self.assertEqual(len(segments.list_all()), total - len(done["removed_segments"]))
        self.assertIn(b"text-0-0 ", self.content())
        self.assertNotIn(b"text-0-5 ", self.content())
        self.assertEqual(ledger.verify_ledger()["warnings"], [])
        self.ok("verify")
        ledger.unpin_flight("m0-0")
        ledger.prune_segments(max_days=30, dry_run=False)
        self.assertNotIn("2026-01.zip", self.pack_names())
        self.ok("verify")

    def test_size_limit_counts_what_is_on_disk(self) -> None:
        cfg = self.turn_on(**{**KEEP_ALL, "max_segment_bytes": 200_000})
        for _ in range(120):
            self.add("x" * 10_000, cfg=cfg)
        self.assertTrue(ledger.prune_segments(max_mb=1)["removed_segments"])
        self.ok("pack")
        self.assertEqual(ledger.prune_segments(max_mb=1)["removed_segments"], [])

    def test_a_failed_removal_is_not_reported_as_done(self) -> None:
        self.fill()
        self.ok("pack")
        before = self.content()
        with mock.patch.object(Path, "unlink", side_effect=PermissionError("in use")):
            with mock.patch("flightbox.segments._replace_pack", side_effect=PermissionError("in use")):
                done = ledger.prune_segments(max_days=30, dry_run=False)
        self.assertEqual((done["removed_segments"], done["freed_bytes"]), ([], 0))
        self.assertEqual(self.content(), before)
        self.ok("verify")

    def test_pruning_does_not_wait_for_a_session_that_packs(self) -> None:
        cfg = {**self.fill(), "retention_max_days": 30}
        with filelock.locked(config.pack_lock_path()):
            ledger.append_event(flight_id="s", client="c", kind="session_start", cfg=cfg)
        self.assertEqual(self.events("retention_prune"), [])
        ledger.append_event(flight_id="s", client="c", kind="session_start", cfg=cfg)
        self.assertEqual(len(self.events("retention_prune")), 1)


class HostileZipTests(PackCase):
    def setUp(self) -> None:
        super().setUp()
        self.cfg = self.fill()
        self.ok("pack")
        self.pack = segments.packs()[0]
        with zipfile.ZipFile(self.pack) as zf:
            self.good = [(n, zf.read(n)) for n in zf.namelist()]

    def refused(self, text: str) -> None:
        with self.assertRaisesRegex(segments.PackError, text):
            ledger.list_segments()
        code, _, err = self.cli("verify")
        self.assertEqual(code, 1)
        self.assertIn(self.pack.name, err)
        # Recording goes on, and the zip is neither changed nor deleted.
        before = self.pack.read_bytes()
        self.add("still recording", cfg={**self.cfg, "retention_max_days": 1})
        ledger.prune_segments(max_days=1, dry_run=False)
        segments.pack_finished()
        self.assertEqual(self.pack.read_bytes(), before)

    def test_unexpected_members(self) -> None:
        name, data = self.good[0]
        link = zipfile.ZipInfo("../../link")
        link.external_attr = 0o120777 << 16
        for member in ("../seg-000001.jsonl", "/seg-000001.jsonl", "seg-000001.jsonl\n", "notes.txt", link):
            with self.subTest(member=str(member)):
                self.rewrite(self.pack, *self.good, (member, data))
                self.refused("unexpected file")
        with self.assertWarns(UserWarning):
            self.rewrite(self.pack, *self.good, (name, b"other"))
        self.refused("twice")

    def test_sizes_are_limited(self) -> None:
        with mock.patch.object(segments, "MAX_SEGMENT_BYTES", 100):
            self.refused("too large")
        with mock.patch.object(segments, "MAX_PACK_MEMBERS", 1):
            self.refused("too many")

    def test_a_bomb_stops_at_its_declared_size(self) -> None:
        name = self.good[0][0]
        self.rewrite(self.pack, (name, b"\0" * 50_000_000))
        raw = bytearray(self.pack.read_bytes())
        at = raw.index(b"PK\x01\x02")
        struct.pack_into("<L", raw, at + 24, 1000)
        self.pack.write_bytes(raw)
        seg = next(s for s in ledger.list_segments() if s.name == name)
        with self.assertRaises(segments.PackError):
            seg.open()
        self.assertEqual(self.cli("verify")[0], 1)

    def test_damage_is_reported(self) -> None:
        raw = self.pack.read_bytes()
        self.pack.write_bytes(raw[: len(raw) // 2])
        self.refused("damaged")
        flipped = bytearray(raw)
        flipped[200] ^= 0xFF
        self.pack.write_bytes(flipped)
        self.assertEqual(self.cli("verify")[0], 1)

    def test_changed_records_break_the_chain(self) -> None:
        self.rewrite(self.pack, *((n, d.replace(b"text-0-1 ", b"text-0-2 ")) for n, d in self.good))
        self.assertIn("payload_hash mismatch", self.cli("verify")[2])
        self.rewrite(self.pack, *self.good[1:])
        self.assertIn("seq gap", self.cli("verify")[2])


if __name__ == "__main__":
    unittest.main()
