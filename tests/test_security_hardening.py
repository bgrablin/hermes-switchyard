"""Regression tests for egress numeric-secret redaction and POSIX plugin-data 0o700 hardening.

All values are synthetic and built from inert fragments. No test uses the
network or modifies the operator's real Hermes home.
"""
from __future__ import annotations

import importlib.util
import os
import stat
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from hermes_switchyard import (
    automatic,
    egress_redaction,
    legacy_cleanup,
    reasoning_effort_adapter,
    receipt_history,
    receipt_state,
)

HAVE_HERMES_CONSTANTS = (
    importlib.util.find_spec("hermes_constants") is not None
    and importlib.util.find_spec("hermes_dir_acl") is not None
)

_EQ = "="
_COLON = ": "


class NumericSecretRedactionTests(unittest.TestCase):
    def setUp(self) -> None:
        egress_redaction._reset_for_tests(lambda text: text, loaded=True)
        self.addCleanup(egress_redaction._reset_for_tests)

    def test_all_digit_secret_assignments_and_flags_are_masked(self) -> None:
        cases = {
            "token" + _EQ + "999999": "token" + _EQ + "***",
            "pin" + _EQ + "4321": "pin" + _EQ + "***",
            "otp" + _EQ + "123456": "otp" + _EQ + "***",
            "passcode" + _EQ + "0042": "passcode" + _EQ + "***",
            "secret" + _EQ + "88776655": "secret" + _EQ + "***",
            "password" + _EQ + "123456": "password" + _EQ + "***",
            "api_key" + _EQ + "123456789012": "api_key" + _EQ + "***",
            "card_pin" + _COLON + "9876": "card_pin" + _COLON + "***",
            "mfa_otp" + _EQ + "654321": "mfa_otp" + _EQ + "***",
            "userPin" + _EQ + "4321": "userPin" + _EQ + "***",
            "loginOtp" + _EQ + "654321": "loginOtp" + _EQ + "***",
            "auth_token" + _EQ + "987654321": "auth_token" + _EQ + "***",
            "client_secret" + _EQ + "55443322": "client_secret" + _EQ + "***",
            "device_passcode" + _EQ + "135790": "device_passcode" + _EQ + "***",
            "verify --pin 4321 --otp=123456 --passcode 0042": "verify --pin *** --otp=*** --passcode ***",
            "auth --token 999999 --secret 88776655": "auth --token *** --secret ***",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(egress_redaction.mask_personal_data(raw), expected)
                scrubbed, reason = egress_redaction.redact_for_jev(raw)
                self.assertIsNone(reason)
                self.assertEqual(scrubbed, expected)

    def test_non_secret_numeric_and_boolean_assignments_stay_unchanged(self) -> None:
        unchanged = (
            "spin" + _EQ + "10",
            "SPIN" + _EQ + "10",
            "hairpin" + _EQ + "3",
            "set TOKEN_TTL" + _EQ + "3600 and retry",
            "max_tokens" + _EQ + "512",
            "port" + _EQ + "8080 count" + _EQ + "42",
            "token" + _EQ + "true",
            "pin" + _EQ + "false",
            "secret" + _EQ + "none",
            "otp" + _EQ + "null",
            "passcode" + _EQ + "***",
        )
        for text in unchanged:
            with self.subTest(text=text):
                self.assertEqual(egress_redaction.mask_personal_data(text), text)

    def test_numeric_secret_patterns_stay_linear(self) -> None:
        for text in (
            ("pin" + _EQ + "1234 ") * 20_000,
            ("otp" + _EQ + "654321 ") * 20_000,
            ("passcode" + _EQ + "0042 ") * 20_000,
        ):
            started = time.perf_counter()
            egress_redaction.mask_personal_data(text)
            self.assertLess(time.perf_counter() - started, 1.0)


@unittest.skipUnless(os.name == "posix", "POSIX directory mode bits")
class PluginDataDirectoryPermissionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sy-perm-")
        self.home = Path(self._tmp.name) / "hermes-home"
        self.home.mkdir(mode=0o755)
        self._env = mock.patch.dict(os.environ, {"HERMES_HOME": str(self.home)})
        self._env.start()
        self.addCleanup(self._env.stop)
        self.addCleanup(self._tmp.cleanup)

    def test_receipt_and_history_writes_enforce_0700_on_plugin_data_dir(self) -> None:
        data_dir = self.home / "plugin-data" / receipt_state.PLUGIN_NAME
        # Simulate a pre-existing group-writable directory (0o775).
        data_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(data_dir, 0o775)
        self.assertEqual(stat.S_IMODE(data_dir.stat().st_mode), 0o775)

        receipt = automatic.build_routing_receipt(
            {
                "selected": "docker-management",
                "source": "local",
                "hosted_attempted": False,
                "hosted_skipped": "disabled",
                "cache_hit": False,
                "candidate_count": 2,
            }
        )
        self.assertTrue(receipt_state.store_latest_receipt(receipt))
        self.assertEqual(stat.S_IMODE(data_dir.stat().st_mode), 0o700)
        receipt_file = data_dir / "receipt.json"
        self.assertEqual(stat.S_IMODE(receipt_file.stat().st_mode), 0o600)

        # Fresh nested history directories (including newly created parents) get 0o700.
        hist_parent = self.home / "plugin-data" / receipt_state.PLUGIN_NAME / "nested-parent"
        hist_dir = hist_parent / "nested-history"
        self.assertTrue(
            receipt_history.append_receipt_history(receipt, session_id="s1", turn_id="t1", data_dir=hist_dir)
        )
        self.assertEqual(stat.S_IMODE(hist_parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(hist_dir.stat().st_mode), 0o700)

        effort_dir = self.home / "plugin-data" / receipt_state.PLUGIN_NAME / "nested-effort"
        effort_receipt = {
            "session_id": "s1",
            "turn_id": "t1",
            "model": "openai/gpt-6.2-sol",
            "mode": "auto",
            "requested_effort": "max",
            "effort": "low",
            "cap": "max",
            "reason_code": "local_trivial",
            "jev_called": False,
        }
        self.assertTrue(reasoning_effort_adapter.append_effort_record(effort_receipt, data_dir=effort_dir))
        self.assertEqual(stat.S_IMODE(effort_dir.stat().st_mode), 0o700)

    @unittest.skipUnless(HAVE_HERMES_CONSTANTS, "Hermes constants helper not importable")
    def test_legacy_cleanup_creates_plugin_data_and_subdirectories_with_0700(self) -> None:
        plugin_data = self.home / "plugin-data" / receipt_state.PLUGIN_NAME
        legacy_dir = plugin_data / legacy_cleanup.ARCHIVE_DIRNAME
        stale = plugin_data / ".receipt-stale.tmp"
        plugin_data.mkdir(parents=True, exist_ok=True)
        os.chmod(plugin_data, 0o775)
        stale.write_text("stale", encoding="utf-8")
        old_mtime = 1_700_000_000.0
        os.utime(stale, (old_mtime, old_mtime))

        result = legacy_cleanup.cleanup_legacy_artifacts(self.home, apply=True, now=old_mtime + 7200.0)
        self.assertEqual(result["status"], "applied", result)
        archive = self.home / result["archive"].removeprefix("$HERMES_HOME/")
        self.assertEqual(stat.S_IMODE(plugin_data.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(legacy_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o700)


if __name__ == "__main__":
    unittest.main()
