"""Tests for the secret patterns."""

from __future__ import annotations

import time
import unittest

from helpers import FAKE_AWS_KEY

from flightbox import redact, secrets


class SecretsTests(unittest.TestCase):
    def test_luhn_and_detection(self) -> None:
        self.assertTrue(secrets.luhn_valid("4532-0151-1283-0366"))
        self.assertFalse(secrets.luhn_valid("4532-0151-1283-0367"))
        self.assertFalse(secrets.luhn_valid("0000-0000-0000-0000"))
        self.assertFalse(secrets.luhn_valid("12345"))

    def test_passwords_in_commands(self) -> None:
        for command, kept in (
            ("login --password hunter2x --host db", "login --password [REDACTED] --host db"),
            ("x --db-pass 'hunter2x y' -v", "x --db-pass [REDACTED] -v"),
            ("mysql -u root -phunter2x shop", "mysql -u root -p[REDACTED] shop"),
            ("mysqldump --opt -phunter2x", "mysqldump --opt -p[REDACTED]"),
            ("sshpass -p hunter2x ssh host", "sshpass -p [REDACTED] ssh host"),
            ("curl -s -u bob:hunter2x https://example.com", "curl -s -u [REDACTED] https://example.com"),
            ('curl --user "bob:hunter2x y" -v', "curl --user [REDACTED] -v"),
            ("DB_PASS=hunter2x ./run", "[REDACTED] ./run"),
        ):
            with self.subTest(command):
                self.assertEqual(redact.scrub_text(command), (kept, 1))
        for plain in ("mkdir -p src/app", "run --max-tokens 4000", "pytest: pass: 12", "curl -o a:b", "bypass=1",
                      "tool --password --host db"):  # fmt: skip
            self.assertEqual(redact.scrub_text(plain), (plain, 0))
        given = {"tool_input": ["login", "--password", "hunter2x", "--host", "db"]}
        stored = redact.prepare_payload(given, max_bytes=16384, salt=b"x")[0]["tool_input"]
        self.assertEqual(stored, ["login", "--password", "[REDACTED]", "--host", "db"])

    def test_hostile_text_is_scanned_quickly(self) -> None:
        for piece in ("curl ", "mysql ", "curl -u ", "--password ", "-", "a-pass", "_pass "):
            started = time.monotonic()
            redact.scrub_text(piece * (65536 // len(piece)))
            self.assertLess(time.monotonic() - started, 3, piece)

    def test_known_shapes_are_replaced(self) -> None:
        for secret in (
            FAKE_AWS_KEY,
            "gh" + "p_" + "a1B2" * 9,
            "sk-" + "ant-" + "a1B2" * 6,
            "https://user:" + "hunter22" + "@example.com/x",
            "4532-0151-1283-0366",
        ):
            cleaned, count = redact.scrub_text(f"see {secret} here")
            self.assertGreaterEqual(count, 1, secret)
            self.assertNotIn(secret, cleaned)
        self.assertEqual(redact.scrub_text("hello clean text"), ("hello clean text", 0))
        self.assertEqual(redact.scrub_text('api_key = "[REDACTED:GENERIC:1]"')[1], 0)
