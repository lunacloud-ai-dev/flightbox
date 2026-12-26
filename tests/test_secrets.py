"""Tests for the secret patterns."""

from __future__ import annotations

import unittest

from helpers import FAKE_AWS_KEY

from flightbox import redact, secrets


class SecretsTests(unittest.TestCase):
    def test_luhn_and_detection(self) -> None:
        self.assertTrue(secrets.luhn_valid("4532-0151-1283-0366"))
        self.assertFalse(secrets.luhn_valid("4532-0151-1283-0367"))
        self.assertFalse(secrets.luhn_valid("0000-0000-0000-0000"))
        self.assertFalse(secrets.luhn_valid("12345"))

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
