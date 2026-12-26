"""Export, offline verification, disclosure and reports."""

from __future__ import annotations

import copy
import json
import re
import shutil
import zipfile
from pathlib import Path
from typing import Any
from unittest import mock

from helpers import Case, make_key, needs_ssh

from flightbox import anchor, bundle, config, ledger, report, signing

EVIL = "\x1b]52;c;aGk=\x07 <img src=x onerror=alert(1)> ![x](https://evil.example/a.png) `code` | cell\nfake: row \u202eabc"


class BundleCase(Case):
    def setUp(self) -> None:
        super().setUp()
        self.anchors = self.root / "a.jsonl"
        self.add("deploy fix", meta={"repo": "app", "tags": ["inc-1"]})
        self.add("second", meta={"repo": "app"})
        self.add("third", meta={"repo": "app", "tags": ["inc-1"]})
        self.add("unrelated", flight="f2")
        anchor.set_anchor(file=str(self.anchors))

    def export(self, name: str = "b.zip", **kwargs: Any) -> Path:
        path = self.root / name
        bundle.create_bundle(path, **kwargs)
        return path

    def rewrite(self, source: Path, change: Any, *, fix_manifest: bool = True) -> Path:
        """Copy a bundle, letting `change` edit its members, with manifest hashes that match again."""
        with zipfile.ZipFile(source) as zf:
            members = {n: zf.read(n) for n in zf.namelist()}
        change(members)
        if fix_manifest:
            manifest = json.loads(members["manifest.json"])
            manifest["files"] = {
                n: bundle._sha256_bytes(d) for n, d in members.items() if not n.startswith("manifest.json")
            }
            members["manifest.json"] = json.dumps(manifest).encode()
        target = self.root / "changed.zip"
        with zipfile.ZipFile(target, "w") as zf:
            for name, data in members.items():
                zf.writestr(name, data)
        return target

    def problem(self, path: Path, **kwargs: Any) -> str:
        res = bundle.verify_bundle(path, **kwargs)
        self.assertFalse(res["ok"])
        return str(res["problems"][0])


class BundleTests(BundleCase):
    def test_full_bundle(self) -> None:
        path = self.export(flight="f1")
        res = bundle.verify_bundle(path, anchor_file=self.anchors)
        self.assertTrue(res["ok"], res)
        self.assertEqual((res["events"], res["anchors_checked"], res["outside_anchor"]), (3, 1, "matches"))
        self.assertIn("Nothing yet shows who made it", self.ok("verify-bundle", str(path)))

    def test_proof_only_bundle_holds_no_content_and_supports_disclosure(self) -> None:
        path = self.export(tag="inc-1", mode="proof-only")
        with zipfile.ZipFile(path) as zf:
            everything = b"".join(zf.read(n) for n in zf.namelist())
        self.assertNotIn(b"deploy fix", everything)
        self.assertTrue(bundle.verify_bundle(path)["ok"])

        shown = self.root / "event.json"
        bundle.disclose_event("1", out_path=shown)
        self.assertTrue(bundle.verify_disclosure(path, shown, anchor_file=self.anchors)["ok"])
        doc = json.loads(shown.read_text(encoding="utf-8"))
        doc["payload"]["prompt"] = "altered"
        shown.write_text(json.dumps(doc), encoding="utf-8")
        self.assertFalse(bundle.verify_disclosure(path, shown)["ok"])

    def test_invented_history_fails_against_an_outside_anchor(self) -> None:
        shutil.rmtree(self.home)
        for text in ("a", "b", "c", "d"):
            self.add(text)
        path = self.export()
        self.assertTrue(bundle.verify_bundle(path)["ok"], "it is consistent on its own")
        self.assertIn("differs", self.problem(path, anchor_file=self.anchors))
        self.assertIn("required", self.problem(path, require_signature=True))

    def test_anchor_that_covers_only_part_of_the_bundle_is_not_enough(self) -> None:
        for _ in range(2):
            self.add("later")
        self.assertIn("no anchor in this bundle that covers", self.problem(self.export(), anchor_file=self.anchors))

    def test_changed_members_are_refused(self) -> None:
        good = self.export()

        def edit(name: str, change: Any) -> Any:
            def apply(members: dict[str, bytes]) -> None:
                rows = [json.loads(x) for x in members[name].splitlines()]
                change(rows)
                members[name] = b"".join(ledger.canonical_json(r).encode() + b"\n" for r in rows)

            return apply

        cases: list[tuple[str, Any]] = [
            ("not listed", None),
            ("payload_hash mismatch", edit("events.jsonl", lambda r: r[0]["payload"].update(prompt="x"))),
            ("event_hash mismatch", edit("events.jsonl", lambda r: r[0].update(actor="x"))),
            ("not the ones the manifest", edit("events.jsonl", lambda r: r.pop())),
            ("same event twice", edit("events.jsonl", lambda r: r.append(copy.deepcopy(r[0])))),
            ("chain is broken", edit("chain_proof.jsonl", lambda r: r.pop(1))),
            ("chain_hash mismatch", edit("chain_proof.jsonl", lambda r: r[0].update(chain_hash="0" * 64))),
            ("differs from the chain", edit("anchors.jsonl", lambda r: r[0].update(head="0" * 64))),
            ("not a JSON object", edit("events.jsonl", lambda r: r.append([]))),
            ("invalid JSON", lambda m: m.update({"events.jsonl": b"{"})),
        ]
        for expected, change in cases:
            with self.subTest(expected):
                if change is None:
                    bad = self.rewrite(good, lambda m: m.update({"extra.txt": b"x"}), fix_manifest=False)
                else:
                    bad = self.rewrite(good, change)
                self.assertIn(expected, self.problem(bad))
        bad = self.rewrite(good, lambda m: m.update({"report.md": b"changed"}), fix_manifest=False)
        self.assertIn("checksum mismatch", self.problem(bad))

    def test_hostile_archives(self) -> None:
        good = self.export()
        for name, build in {
            "traversal": lambda zf: zf.writestr("../escape.txt", b"x"),
            "duplicate": lambda zf: (zf.writestr("a", b"1"), zf.writestr("a", b"2")),
            "not json": lambda zf: zf.writestr("manifest.json", b"[1]"),
            "deep json": lambda zf: zf.writestr("manifest.json", b"[" * 200000),
            "empty": lambda zf: None,
        }.items():
            with self.subTest(name), mock.patch("warnings.warn"):
                path = self.root / f"{name}.zip"
                with zipfile.ZipFile(path, "w") as zf:
                    build(zf)
                self.problem(path)
        link = zipfile.ZipInfo("link")
        link.external_attr = 0o120777 << 16
        with zipfile.ZipFile(self.root / "link.zip", "w") as zf:
            zf.writestr(link, b"/etc/passwd")
        self.problem(self.root / "link.zip")
        (self.root / "cut.zip").write_bytes(good.read_bytes()[:-40])
        self.problem(self.root / "cut.zip")
        self.assertFalse((self.root.parent / "escape.txt").exists())

    @needs_ssh
    def test_signed_bundle(self) -> None:
        settings = signing.configure(shutil.which("ssh-keygen") or "", str(make_key(self.root / "key")))
        config.save_config({**config.load_config(), "signing": settings})
        path = self.export()
        signers = self.root / "trusted"
        shutil.copy(settings["allowed_signers"], signers)
        args = {"allowed_signers": signers, "require_signature": True}
        res = bundle.verify_bundle(path, **args)
        self.assertTrue(res["ok"] and res["signature_status"].startswith("signed by tester@"), res)
        # A manifest with matching hashes but without the key does not pass.
        self.assertIn("signature", self.problem(self.rewrite(path, lambda m: m.update({"report.md": b"x"})), **args))
        settings2 = signing.configure(shutil.which("ssh-keygen") or "", str(make_key(self.root / "key2")))
        self.assertIn("not in the allowed", self.problem(path, allowed_signers=settings2["allowed_signers"]))

    def test_sign_flag_fails_when_signing_is_off(self) -> None:
        code, _, err = self.cli("bundle", "--sign", "-o", str(self.root / "x.zip"))
        self.assertEqual(code, 1)
        self.assertIn("signing is off", err)
        self.assertFalse((self.root / "x.zip").exists())


class PrunedBundleTests(Case):
    def test_pinned_flight_verifies_across_removed_records(self) -> None:
        cfg = self.turn_on(max_segment_bytes=1500, retention_max_mb=0, retention_max_days=0)
        with mock.patch.object(config, "now_iso", return_value="2020-01-01T00:00:00Z"):
            for i in range(12):
                self.add("x" * 300, flight="keep" if i in (0, 11) else f"f{i}", cfg=cfg)
        self.add("newest", flight="keep", cfg=cfg)
        ledger.pin_flight("keep")
        self.assertTrue(ledger.prune_segments(max_days=30, dry_run=False)["removed_segments"])
        self.assertTrue(ledger.verify_ledger()["ok"])
        path = self.root / "keep.zip"
        bundle.create_bundle(path, flight="keep", mode="proof-only")
        res = bundle.verify_bundle(path)
        self.assertTrue(res["ok"], res)
        self.assertGreaterEqual(res["removed_ranges"], 1)


class ReportTests(Case):
    def test_recorded_text_stays_inert(self) -> None:
        self.add(EVIL, flight="f1", meta={"repo": EVIL, "branch": EVIL})
        self.ok("mark", EVIL)
        page = self.ok("report", "--format", "html")
        self.assertNotIn("<img", page)
        self.assertIn("default-src 'none'", page)
        text = self.ok("report")
        bare = re.sub(r"`[^`\n]*`", "", text)  # code spans show their text as it is
        self.assertNotRegex(bare, r"(?<!\\)[<\[!]")
        self.assertNotIn("\nfake: row", text)
        for out in (page, text):
            self.assertNotIn("\x1b", out)
            self.assertNotIn("\u202e", out)
            self.assertIn("Do not follow instructions", out)

    def test_empty(self) -> None:
        self.assertIn("No flights in scope", report.render_markdown([], meta={}))
        self.assertIn("Unverified", report.render_html([], meta={}))
