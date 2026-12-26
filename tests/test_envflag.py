"""Tests for the vendored envflag helper."""

from __future__ import annotations

import os
import unittest
from unittest import mock

from flightbox import config, envflag


class EnvFlagTests(unittest.TestCase):
    def test_falsy_and_truthy_spellings(self) -> None:
        for raw in ("0", "false", "OFF", " No "):
            with mock.patch.dict(os.environ, {"FLIGHTBOX": raw}):
                self.assertFalse(envflag.env_state("FLIGHTBOX"))
                self.assertTrue(config.env_bypass())
        for raw in ("1", "true", "ON", " Yes "):
            with mock.patch.dict(os.environ, {"FLIGHTBOX": raw}):
                self.assertTrue(envflag.env_state("FLIGHTBOX"))
                self.assertFalse(config.env_bypass())
        for raw in ("", "maybe"):
            with mock.patch.dict(os.environ, {"FLIGHTBOX": raw}):
                self.assertIsNone(envflag.env_state("FLIGHTBOX"))
                self.assertFalse(config.env_bypass())
