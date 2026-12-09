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
            "totp" + _EQ + "123456": "totp" + _EQ + "***",
            "hotp" + _EQ + "654321": "hotp" + _EQ + "***",
            "USERTOTP" + _EQ + "123456": "USERTOTP" + _EQ + "***",
            "passcode" + _EQ + "0042": "passcode" + _EQ + "***",
            "secret" + _EQ + "88776655": "secret" + _EQ + "***",
            "password" + _EQ + "123456": "password" + _EQ + "***",
            "api_key" + _EQ + "123456789012": "api_key" + _EQ + "***",
            "card_pin" + _COLON + "9876": "card_pin" + _COLON + "***",
            "mfa_otp" + _EQ + "654321": "mfa_otp" + _EQ + "***",
            "userPin" + _EQ + "4321": "userPin" + _EQ + "***",
            "USERPIN" + _EQ + "4321": "USERPIN" + _EQ + "***",
            "mypin" + _EQ + "1234": "mypin" + _EQ + "***",
            "myPin" + _EQ + "1234": "myPin" + _EQ + "***",
            "MYPIN" + _EQ + "1234": "MYPIN" + _EQ + "***",
            "pin_code" + _EQ + "1234": "pin_code" + _EQ + "***",
            "PIN_CODE" + _EQ + "1234": "PIN_CODE" + _EQ + "***",
            "otp_code" + _EQ + "123456": "otp_code" + _EQ + "***",
            "totp_code" + _EQ + "654321": "totp_code" + _EQ + "***",
            "CARDPIN" + _EQ + "9876": "CARDPIN" + _EQ + "***",
            "loginOtp" + _EQ + "654321": "loginOtp" + _EQ + "***",
            "MFAOTP" + _EQ + "654321": "MFAOTP" + _EQ + "***",
            "auth_token" + _EQ + "987654321": "auth_token" + _EQ + "***",
            "client_secret" + _EQ + "55443322": "client_secret" + _EQ + "***",
            "spin_secret" + _EQ + "88776655": "spin_secret" + _EQ + "***",
            "spin_secret" + _EQ + "synthetic99": "spin_secret" + _EQ + "***",
            "device_passcode" + _EQ + "135790": "device_passcode" + _EQ + "***",
            "verify --pin 4321 --otp=123456 --otp-code 654321 --pin-code=1234 --hotp=654321 --passcode 0042": (
                "verify --pin *** --otp=*** --otp-code *** --pin-code=*** --hotp=*** --passcode ***"
            ),
            "auth --token 999999 --secret 88776655 --hairpin-token 999999": (
                "auth --token *** --secret *** --hairpin-token ***"
            ),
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
            "HAIRPIN" + _EQ + "3",
            "led_pin" + _EQ + "17",
            "LED_PIN" + _EQ + "17",
            "gpio_pin" + _EQ + "4",
            "tx_pin" + _EQ + "1",
            "ledPin" + _EQ + "17",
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
        cases = (
            (("pin" + _EQ + "1234 ") * 20_000, ("pin" + _EQ + "*** ") * 20_000),
            (("otp" + _EQ + "654321 ") * 20_000, ("otp" + _EQ + "*** ") * 20_000),
            (("passcode" + _EQ + "0042 ") * 20_000, ("passcode" + _EQ + "*** ") * 20_000),
        )
        for text, expected in cases:
            # Pure in-process regex work: CPU time ignores load from other processes.
            started = time.process_time()
            masked = egress_redaction.mask_personal_data(text)
            self.assertLess(time.process_time() - started, 1.0)
            self.assertEqual(masked, expected)


@unittest.skipUnless(os.name == "posix", "POSIX directory mode bits")
class PluginDataDirectoryPermissionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sy-perm-")
        self._old_umask = os.umask(0o022)
        self.addCleanup(os.umask, self._old_umask)
        self.home = Path(self._tmp.name) / "hermes-home"
        self.home.mkdir()
        self._env = mock.patch.dict(os.environ, {"HERMES_HOME": str(self.home)})
        self._env.start()
        self.addCleanup(self._env.stop)
        self.addCleanup(self._tmp.cleanup)

    def test_receipt_and_history_writes_enforce_0700_on_plugin_data_dir(self) -> None:
        data_dir = self.home / "plugin-data" / receipt_state.PLUGIN_NAME
        # Default mkdir under umask 0o022 creates a broader (0o755) pre-existing directory.
        data_dir.mkdir(parents=True, exist_ok=True)
        self.assertNotEqual(stat.S_IMODE(data_dir.stat().st_mode), 0o700)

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

        # Pre-existing permissive intermediate ancestors below plugin-data are also tightened.
        alt_home = Path(self._tmp.name) / "alt-home"
        alt_plugin_data = alt_home / "plugin-data" / receipt_state.PLUGIN_NAME
        alt_parent = alt_plugin_data / "existing-parent"
        alt_leaf = alt_parent / "leaf-history"
        alt_parent.mkdir(parents=True, exist_ok=True)
        self.assertNotEqual(stat.S_IMODE(alt_plugin_data.stat().st_mode), 0o700)
        self.assertNotEqual(stat.S_IMODE(alt_parent.stat().st_mode), 0o700)
        self.assertTrue(
            receipt_history.append_receipt_history(receipt, session_id="s2", turn_id="t2", data_dir=alt_leaf)
        )
        self.assertEqual(stat.S_IMODE(alt_plugin_data.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(alt_parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(alt_leaf.stat().st_mode), 0o700)

    def test_symlinked_plugin_data_directory_is_refused(self) -> None:
        outside = Path(self._tmp.name) / "outside"
        outside.mkdir()
        outside_mode = stat.S_IMODE(outside.stat().st_mode)
        self.assertNotEqual(outside_mode, 0o700)
        plugin_data_root = self.home / "plugin-data"
        plugin_data_root.mkdir(parents=True, exist_ok=True)
        symlink_dir = plugin_data_root / receipt_state.PLUGIN_NAME
        symlink_dir.symlink_to(outside)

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
        self.assertFalse(receipt_state.store_latest_receipt(receipt))
        self.assertFalse(
            receipt_history.append_receipt_history(
                receipt, session_id="s1", turn_id="t1", data_dir=symlink_dir / "nested"
            )
        )
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(stat.S_IMODE(outside.stat().st_mode), outside_mode)

        # Custom data_dir outside plugin-data with a symlinked ancestor component is also refused.
        outside_nested = outside / "history"
        outside_nested.mkdir()
        outside_nested_mode = stat.S_IMODE(outside_nested.stat().st_mode)
        self.assertNotEqual(outside_nested_mode, 0o700)
        custom_link = Path(self._tmp.name) / "custom-link"
        custom_link.symlink_to(outside)
        self.assertFalse(
            receipt_history.append_receipt_history(
                receipt, session_id="s2", turn_id="t2", data_dir=custom_link / "history"
            )
        )
        self.assertEqual(list(outside_nested.iterdir()), [])
        self.assertEqual(stat.S_IMODE(outside_nested.stat().st_mode), outside_nested_mode)

    @unittest.skipUnless(HAVE_HERMES_CONSTANTS, "Hermes constants helper not importable")
    def test_legacy_cleanup_creates_plugin_data_and_subdirectories_with_0700(self) -> None:
        plugin_data = self.home / "plugin-data" / receipt_state.PLUGIN_NAME
        legacy_dir = plugin_data / legacy_cleanup.ARCHIVE_DIRNAME
        stale = plugin_data / ".receipt-stale.tmp"
        plugin_data.mkdir(parents=True, exist_ok=True)
        self.assertNotEqual(stat.S_IMODE(plugin_data.stat().st_mode), 0o700)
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
