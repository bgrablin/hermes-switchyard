"""Focused offline tests for effort-history.jsonl T4 schema validation and compaction."""
from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from hermes_switchyard import reasoning_effort_adapter as rea
from hermes_switchyard import receipt_history, receipt_state, wow
from tests.test_support import HermesHomeTestCase


def _base_receipt(**overrides):
    receipt = {
        "session_id": "sess-1",
        "turn_id": "turn-1",
        "model": "claude-opus-4-6",
        "mode": "auto",
        "requested_effort": "high",
        "effort": "low",
        "cap": "high",
        "reason_code": "jev_selected",
        "jev_called": True,
        "jev_latency_ms": 22.5,
        "confidence": 0.91,
        "stakes": 0.12,
        "stuck_signal": False,
    }
    receipt.update(overrides)
    return receipt


class EffortHistoryValidationTests(HermesHomeTestCase):
    """Verify strict schema-1 validation for effort-history.jsonl across read, stats, wow, and compaction."""

    def setUp(self) -> None:
        super().setUp()
        rea._LAST_EFFORT_LINE_COUNT = None
        self.clock = datetime(2026, 9, 29, 17, 0, tzinfo=timezone.utc)
        self.data_tmp = tempfile.TemporaryDirectory(prefix="switchyard-effort-val-")
        self.addCleanup(self.data_tmp.cleanup)
        self.data = Path(self.data_tmp.name)

    def test_valid_writer_outputs_and_optional_fields_roundtrip(self) -> None:
        variants = [
            ("minimal_empty", {}),
            ("standard_jev", _base_receipt()),
            (
                "all_optional_typesafe",
                _base_receipt(
                    jev_provider="typesafe",
                    jev_usage={
                        "cost": 0.000025,
                        "prompt_tokens": 120,
                        "completion_tokens": 14,
                        "total_tokens": 134,
                        "cached_tokens": 20,
                    },
                    cache_read_input_tokens=4096,
                    cache_creation_input_tokens=512,
                ),
            ),
            (
                "all_optional_openrouter_zero_cost",
                _base_receipt(
                    jev_provider="openrouter",
                    jev_usage={"cost": 0.0, "input_tokens": 80, "output_tokens": 10},
                    cache_read_input_tokens=0,
                    cache_creation_input_tokens=0,
                    confidence=0.0,
                    stakes=1.0,
                    jev_latency_ms=0.0,
                    mode="pinned",
                    requested_effort="ultra",
                    effort="none",
                    cap="max",
                    stuck_signal=True,
                ),
            ),
            (
                "long_256_char_turn_id",
                _base_receipt(turn_id="t" * receipt_state.MAX_TURN_ID_LENGTH),
            ),
            (
                "sanitizes_out_of_range_inputs_to_valid_record",
                _base_receipt(
                    jev_latency_ms=-5.0,
                    confidence=1.5,
                    stakes=-0.2,
                    mode="invalid-mode",
                    requested_effort="bogus",
                    effort="bogus",
                    cap="bogus",
                    reason_code="bad reason with spaces",
                    session_id="bad session",
                    model="bad model",
                    jev_provider="unknown",
                    jev_usage={"prompt": "SYNTHETIC_SECRET", "cost": -1.0},
                    cache_read_input_tokens=-10,
                    cache_creation_input_tokens=True,
                ),
            ),
            (
                "sanitizes_overflow_and_nonfinite_inputs",
                _base_receipt(
                    jev_latency_ms=10**400,
                    confidence=float("nan"),
                    stakes=float("inf"),
                ),
            ),
        ]

        for label, receipt in variants:
            with self.subTest(variant=label):
                record = rea.build_effort_record(receipt, now=self.clock)
                self.assertTrue(rea.validate_effort_record(record))
                self.assertTrue(wow._valid_effort_record(record))
                self.assertTrue(rea.append_effort_record(receipt, data_dir=self.data, now=self.clock))

        retained = rea.read_effort_history(data_dir=self.data)
        self.assertEqual(len(retained), len(variants))
        self.assertEqual(rea.effort_stats(data_dir=self.data)["records"], len(variants))
        # Naive `now` works cleanly with `since` filtering.
        naive_now = self.clock.replace(tzinfo=None)
        self.assertEqual(len(rea.read_effort_history(data_dir=self.data, since=timedelta(hours=1), now=naive_now)), len(variants))
        self.assertEqual(rea.effort_stats(data_dir=self.data, since=timedelta(hours=1), now=naive_now)["records"], len(variants))

    def test_legacy_schema1_variants_v054_and_v055_remain_valid_in_read_stats_wow_and_compaction(self) -> None:
        v055 = rea.build_effort_record(_base_receipt(turn_id="turn-v055"), now=self.clock)
        self.assertIn("stakes", v055)
        # v0.5.4 shipped before commit 3fee7dc3 added the `stakes` field.
        v054 = {k: v for k, v in v055.items() if k != "stakes"}
        v054["turn_id"] = "turn-v054"

        self.assertTrue(rea.validate_effort_record(v054))
        self.assertTrue(rea.validate_effort_record(v055))
        self.assertTrue(wow._valid_effort_record(v054))

        history_path = self.data / rea.EFFORT_HISTORY_FILE_NAME
        (self.data / receipt_history.HISTORY_FILE_NAME).write_text("", encoding="utf-8")
        history_path.write_text(
            json.dumps(v054) + "\n" + json.dumps(v055) + "\n",
            encoding="utf-8",
        )

        retained = rea.read_effort_history(data_dir=self.data)
        self.assertEqual([r["turn_id"] for r in retained], ["turn-v054", "turn-v055"])

        stats = rea.effort_stats(data_dir=self.data)
        self.assertEqual(stats["records"], 2)
        self.assertEqual(stats["lowered"], 2)
        self.assertEqual(stats["jev_calls"], 2)

        report = wow.build_report(days=7, data_dir=self.data, now=self.clock)
        self.assertEqual(report["sources"]["effort"]["state"], "available")
        self.assertEqual(report["metrics"]["below_cap_turns"], {"count": 2, "n": 2, "status": "observed"})

        # Compaction must retain both legacy records alongside the newly appended record.
        self.assertTrue(
            rea.append_effort_record(
                _base_receipt(turn_id="turn-new"),
                data_dir=self.data,
                now=self.clock,
                max_records=3,
                slack_records=0,
            )
        )
        after_compact = rea.read_effort_history(data_dir=self.data)
        self.assertEqual([r["turn_id"] for r in after_compact], ["turn-v054", "turn-v055", "turn-new"])

    def test_failure_and_partial_spend_semantics_preserved_and_tampered_costs_rejected(self) -> None:
        (self.data / receipt_history.HISTORY_FILE_NAME).write_text("", encoding="utf-8")
        valid_records = [
            # 1. Costed Jev call
            _base_receipt(
                turn_id="costed",
                jev_provider="typesafe",
                jev_usage={"cost": 0.00004, "total_tokens": 90},
            ),
            # 2. Failed Jev call with no usage / cost (uncosted)
            _base_receipt(
                turn_id="failed",
                effort="high",
                reason_code="kept_requested_on_jev_failure",
                jev_called=True,
                jev_latency_ms=15.0,
                confidence=None,
                stakes=None,
            ),
            # 3. Timed-out Jev call (uncosted)
            _base_receipt(
                turn_id="timeout",
                effort="high",
                reason_code="kept_requested_on_jev_timeout",
                jev_called=True,
                jev_latency_ms=400.1,
                confidence=None,
                stakes=None,
            ),
            # 4. Usage reported with explicit cost=None (unknown cost, uncosted)
            _base_receipt(
                turn_id="unknown-cost-none",
                jev_provider="openrouter",
                jev_usage={"cost": None, "prompt_tokens": 60, "completion_tokens": 10},
            ),
            # 5. Usage reported without cost key (uncosted)
            _base_receipt(
                turn_id="unknown-cost-omitted",
                jev_provider="openrouter",
                jev_usage={"total_tokens": 70},
            ),
            # 6. Local bypass (not a Jev call)
            _base_receipt(
                turn_id="local-trivial",
                reason_code="local_trivial",
                jev_called=False,
                jev_latency_ms=None,
                confidence=None,
                stakes=None,
            ),
        ]
        for rec in valid_records:
            self.assertTrue(rea.append_effort_record(rec, data_dir=self.data, now=self.clock))

        stats = rea.effort_stats(data_dir=self.data)
        self.assertEqual(stats["records"], 6)
        self.assertEqual(stats["jev_calls"], 5)
        self.assertEqual(stats["jev_calls_costed"], 1)
        self.assertEqual(stats["jev_cost_usd_total"], 0.00004)
        self.assertIs(stats["cost_total_known"], False)

        report = wow.build_report(days=7, data_dir=self.data, now=self.clock)
        rc = report["recorded_cost"]
        self.assertEqual(report["sources"]["effort"]["state"], "available")
        self.assertEqual(rc["effort_jev_cost"], 0.00004)
        self.assertEqual(rc["costed_effort_jev_calls"], 1)
        self.assertEqual(rc["uncosted_effort_jev_calls"], 4)
        self.assertEqual(rc["uncosted_effort_jev_calls_status"], "observed")

        # Tampered cost / usage combinations must all be rejected.
        base = rea.build_effort_record(_base_receipt(), now=self.clock)
        tampered_cases = [
            ("cost_without_usage", {**base, "jev_cost_usd": 0.0001}),
            ("usage_cost_none_with_zero_cost_usd", {**base, "jev_usage": {"cost": None, "total_tokens": 10}, "jev_cost_usd": 0.0}),
            ("usage_no_cost_with_cost_usd", {**base, "jev_usage": {"total_tokens": 10}, "jev_cost_usd": 0.0001}),
            ("mismatched_cost_usd", {**base, "jev_usage": {"cost": 0.0001, "total_tokens": 10}, "jev_cost_usd": 0.5}),
            ("usage_with_cost_missing_cost_usd", {**base, "jev_usage": {"cost": 0.0001, "total_tokens": 10}}),
            ("empty_usage_dict", {**base, "jev_usage": {}}),
            ("usage_unknown_content_key", {**base, "jev_usage": {"prompt": "SYNTHETIC_SECRET", "total_tokens": 10}}),
            ("usage_negative_tokens", {**base, "jev_usage": {"total_tokens": -1}}),
            ("usage_bool_cost", {**base, "jev_usage": {"cost": True}, "jev_cost_usd": 1.0}),
            ("usage_nan_cost", {**base, "jev_usage": {"cost": float("nan")}, "jev_cost_usd": 0.0}),
        ]
        for label, candidate in tampered_cases:
            with self.subTest(case=label):
                self.assertFalse(rea.validate_effort_record(candidate))
                self.assertFalse(wow._valid_effort_record(candidate))

    def test_rejects_unknown_fields_content_and_invalid_types_values(self) -> None:
        base = rea.build_effort_record(_base_receipt(), now=self.clock)
        invalid_cases = [
            ("not_a_dict", ["list"]),
            ("unknown_prompt_field", {**base, "prompt": "SYNTHETIC_SECRET_PROMPT"}),
            ("unknown_tool_result_field", {**base, "tool_result": "SYNTHETIC_TOOL_OUTPUT"}),
            ("missing_required_mode", {k: v for k, v in base.items() if k != "mode"}),
            ("missing_required_stuck", {k: v for k, v in base.items() if k != "stuck"}),
            ("schema_bool_true", {**base, "schema": True}),
            ("schema_wrong_int", {**base, "schema": 2}),
            ("schema_float", {**base, "schema": 1.0}),
            ("bad_recorded_at", {**base, "recorded_at": "2026-02-30T00:00:00Z"}),
            ("session_id_spaces", {**base, "session_id": "SYNTHETIC SECRET"}),
            ("session_id_list", {**base, "session_id": ["unhashable"]}),
            ("session_id_too_long", {**base, "session_id": "s" * 129}),
            ("turn_id_too_long", {**base, "turn_id": "t" * 257}),
            ("model_spaces", {**base, "model": "bad model text"}),
            ("reason_code_spaces", {**base, "reason_code": "SYNTHETIC LEAKED REASON"}),
            ("reason_code_too_long", {**base, "reason_code": "r" * 65}),
            ("mode_invalid", {**base, "mode": "tampered"}),
            ("requested_invalid", {**base, "requested": "extreme"}),
            ("sent_invalid", {**base, "sent": ["low"]}),
            ("cap_invalid", {**base, "cap": "super"}),
            ("jev_called_str", {**base, "jev_called": "true"}),
            ("jev_called_int", {**base, "jev_called": 1}),
            ("stuck_int", {**base, "stuck": 0}),
            ("latency_negative", {**base, "jev_latency_ms": -0.1}),
            ("latency_nan", {**base, "jev_latency_ms": float("nan")}),
            ("latency_inf", {**base, "jev_latency_ms": float("inf")}),
            ("latency_bool", {**base, "jev_latency_ms": True}),
            ("confidence_above_1", {**base, "confidence": 1.01}),
            ("confidence_below_0", {**base, "confidence": -0.01}),
            ("confidence_bool", {**base, "confidence": True}),
            ("stakes_above_1", {**base, "stakes": 1.5}),
            ("stakes_nan", {**base, "stakes": float("nan")}),
            ("jev_provider_unknown", {**base, "jev_provider": "other"}),
            ("jev_provider_none", {**base, "jev_provider": None}),
            ("cache_read_float", {**base, "cache_read_input_tokens": 12.5}),
            ("cache_read_negative", {**base, "cache_read_input_tokens": -1}),
            ("cache_read_bool", {**base, "cache_read_input_tokens": True}),
            ("cache_create_none", {**base, "cache_creation_input_tokens": None}),
        ]
        for label, candidate in invalid_cases:
            with self.subTest(case=label):
                self.assertFalse(rea.validate_effort_record(candidate))

    def test_mixed_file_filters_hostile_lines_without_stats_or_wow_leak_or_read_mutation(self) -> None:
        marker = "SYNTHETIC_HOSTILE_MARKER_DO_NOT_LEAK"
        valid = rea.build_effort_record(
            _base_receipt(
                turn_id="clean-1",
                jev_provider="typesafe",
                jev_usage={"cost": 0.00002, "total_tokens": 50},
            ),
            now=self.clock,
        )
        oversized = json.dumps({**valid, "extra": "x" * 5000})
        hostile_lines = [
            "{not valid json",
            "[]",
            json.dumps({"schema": 1, "recorded_at": valid["recorded_at"], "prompt": marker, "reason_code": marker}),
            json.dumps({"schema": True, "recorded_at": valid["recorded_at"], "content": marker}),
            json.dumps({**valid, "jev_usage": {"prompt": marker, "cost": -99}}),
            '{"schema":1,"recorded_at":"2026-09-29T17:00:00Z","jev_called":true,"jev_latency_ms":NaN}',
            json.dumps({**valid, "session_id": ["unhashable"]}),
            oversized,
            json.dumps(valid, ensure_ascii=True, sort_keys=True, separators=(",", ":")),
        ]
        history_path = self.data / rea.EFFORT_HISTORY_FILE_NAME
        (self.data / receipt_history.HISTORY_FILE_NAME).write_text("", encoding="utf-8")
        raw_payload = "\n".join(hostile_lines) + "\n"
        history_path.write_text(raw_payload, encoding="utf-8")
        before_stat = history_path.lstat()

        retained = rea.read_effort_history(data_dir=self.data)
        self.assertEqual(retained, [valid])

        stats = rea.effort_stats(data_dir=self.data)
        stats_json = json.dumps(stats, allow_nan=False, sort_keys=True)
        self.assertEqual(stats["records"], 1)
        self.assertEqual(stats["jev_calls_costed"], 1)
        self.assertEqual(stats["jev_cost_usd_total"], 0.00002)
        self.assertNotIn(marker, stats_json)

        report = wow.build_report(days=7, data_dir=self.data, now=self.clock)
        report_json = json.dumps(report, allow_nan=False, sort_keys=True)
        self.assertEqual(report["sources"]["effort"]["state"], "partial")
        self.assertEqual(report["metrics"]["below_cap_turns"], {"count": 1, "n": 1, "status": "partial"})
        self.assertEqual(report["recorded_cost"]["effort_jev_cost"], 0.00002)
        self.assertNotIn(marker, report_json)

        # Read-only calls must leave existing user files intact.
        after_stat = history_path.lstat()
        self.assertEqual(history_path.read_text(encoding="utf-8"), raw_payload)
        self.assertEqual((after_stat.st_ino, after_stat.st_size, after_stat.st_mtime_ns),
                         (before_stat.st_ino, before_stat.st_size, before_stat.st_mtime_ns))

    def test_compaction_drops_invalid_lines_and_preserves_caps_and_permissions(self) -> None:
        marker = "SYNTHETIC_COMPACT_DROP_MARKER"
        valid_old = rea.build_effort_record(_base_receipt(turn_id="valid-old"), now=self.clock)
        valid_v054 = {k: v for k, v in valid_old.items() if k != "stakes"}
        valid_v054["turn_id"] = "valid-v054"

        history_path = self.data / rea.EFFORT_HISTORY_FILE_NAME
        history_path.write_text(
            "\n".join(
                [
                    "{corrupt-json",
                    json.dumps({"schema": 1, "recorded_at": valid_old["recorded_at"], "prompt": marker}),
                    json.dumps({**valid_old, "jev_usage": {"prompt": marker}}),
                    json.dumps({**valid_old, "extra": "x" * 5000}),
                    json.dumps(valid_v054),
                    json.dumps(valid_old),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        # Trigger compaction via max_records=4, slack_records=0 (6 raw lines >= 4).
        self.assertTrue(
            rea.append_effort_record(
                _base_receipt(turn_id="valid-new"),
                data_dir=self.data,
                now=self.clock,
                max_records=4,
                slack_records=0,
            )
        )
        raw_after = history_path.read_text(encoding="utf-8")
        self.assertNotIn(marker, raw_after)
        self.assertNotIn("{corrupt-json", raw_after)
        raw_lines = raw_after.splitlines()
        self.assertEqual(len(raw_lines), 3)
        retained = rea.read_effort_history(data_dir=self.data)
        self.assertEqual([r["turn_id"] for r in retained], ["valid-v054", "valid-old", "valid-new"])

        if sys.platform != "win32":
            self.assertEqual(stat.S_IMODE(history_path.stat().st_mode), 0o600)

        # Byte-cap compaction also trims validly and never exceeds max_bytes.
        for idx in range(5):
            self.assertTrue(
                rea.append_effort_record(
                    _base_receipt(turn_id=f"byte-trim-{idx}"),
                    data_dir=self.data,
                    now=self.clock,
                    max_records=20,
                    max_bytes=1200,
                    slack_records=0,
                )
            )
        self.assertLessEqual(history_path.stat().st_size, 1200)
        self.assertGreaterEqual(len(rea.read_effort_history(data_dir=self.data)), 1)

    def test_crlf_file_reads_cleanly_without_mutation_and_normalizes_on_compaction(self) -> None:
        valid1 = rea.build_effort_record(_base_receipt(turn_id="win-1"), now=self.clock)
        valid2 = rea.build_effort_record(_base_receipt(turn_id="win-2"), now=self.clock)
        history_path = self.data / rea.EFFORT_HISTORY_FILE_NAME
        raw_crlf = (json.dumps(valid1) + "\r\n" + json.dumps(valid2) + "\r\n").encode("ascii")
        history_path.write_bytes(raw_crlf)

        self.assertEqual(rea.read_effort_history(data_dir=self.data), [valid1, valid2])
        self.assertEqual(history_path.read_bytes(), raw_crlf)

        # 2 existing lines with max_records=2, slack_records=0 triggers compaction.
        self.assertTrue(
            rea.append_effort_record(
                _base_receipt(turn_id="win-3"),
                data_dir=self.data,
                now=self.clock,
                max_records=2,
                slack_records=0,
            )
        )
        self.assertNotIn(b"\r\n", history_path.read_bytes())
        self.assertEqual(
            [r["turn_id"] for r in rea.read_effort_history(data_dir=self.data)],
            ["win-2", "win-3"],
        )

    def test_readonly_lookups_create_no_directories_and_respect_multiplexed_home(self) -> None:
        # Fresh HermesHomeTestCase home has no plugin-data directory yet.
        plugin_data_root = self.hermes_home / "plugin-data"
        self.assertFalse(plugin_data_root.exists())

        with mock.patch.object(
            receipt_state, "_plugin_data_dir", side_effect=AssertionError("read must not call creating accessor")
        ):
            self.assertEqual(rea.read_effort_history(), [])
            self.assertEqual(rea.effort_stats()["records"], 0)
        self.assertFalse(plugin_data_root.exists())

        # Write to primary home, then switch to an isolated secondary home under the owned test root.
        self.assertTrue(rea.append_effort_record(_base_receipt(turn_id="home-a"), now=self.clock))
        self.assertEqual([r["turn_id"] for r in rea.read_effort_history()], ["home-a"])

        home_b = self.hermes_home / "profile-b"
        home_b.mkdir(mode=0o700)
        try:
            import hermes_constants
        except ModuleNotFoundError as exc:
            if exc.name != "hermes_constants":
                raise
            set_hermes_home_override = None
        else:
            set_hermes_home_override = getattr(hermes_constants, "set_hermes_home_override", None)

        if set_hermes_home_override is not None:
            token = set_hermes_home_override(home_b)
            try:
                self.assertEqual(rea.read_effort_history(), [])
                self.assertFalse((home_b / "plugin-data").exists())
                self.assertTrue(rea.append_effort_record(_base_receipt(turn_id="home-b"), now=self.clock))
                self.assertEqual([r["turn_id"] for r in rea.read_effort_history()], ["home-b"])
                self.assertEqual(rea.effort_stats()["records"], 1)
            finally:
                if hasattr(token, "var"):
                    token.var.reset(token)
                else:
                    set_hermes_home_override(None)
            # Primary home must still have only its own record.
            self.assertEqual([r["turn_id"] for r in rea.read_effort_history()], ["home-a"])
        else:
            with mock.patch.dict(os.environ, {"HERMES_HOME": str(home_b)}):
                self.assertEqual(rea.read_effort_history(), [])
                self.assertFalse((home_b / "plugin-data").exists())

    def test_symlink_hardlink_and_symlinked_plugin_data_refused(self) -> None:
        if sys.platform == "win32":
            self.skipTest("POSIX symlink/hardlink checks")
        target = self.data / "target.jsonl"
        valid = rea.build_effort_record(_base_receipt(turn_id="t-link"), now=self.clock)
        target.write_text(json.dumps(valid) + "\n", encoding="utf-8")

        # Symlink file refused on read & write.
        symlink_dir = self.data / "symfile"
        symlink_dir.mkdir(mode=0o700)
        (symlink_dir / rea.EFFORT_HISTORY_FILE_NAME).symlink_to(target)
        self.assertEqual(rea.read_effort_history(data_dir=symlink_dir), [])
        self.assertFalse(rea.append_effort_record(_base_receipt(), data_dir=symlink_dir, now=self.clock))

        # Hardlink (st_nlink == 2) refused on read & write.
        hardlink_dir = self.data / "hardlink"
        hardlink_dir.mkdir(mode=0o700)
        os.link(target, hardlink_dir / rea.EFFORT_HISTORY_FILE_NAME)
        self.assertEqual(rea.read_effort_history(data_dir=hardlink_dir), [])
        self.assertFalse(rea.append_effort_record(_base_receipt(), data_dir=hardlink_dir, now=self.clock))

        # Symlinked plugin-data root refused on default read-only lookup.
        outside = self.data / "outside-plugin-data"
        (outside / receipt_state.PLUGIN_NAME).mkdir(parents=True)
        (outside / receipt_state.PLUGIN_NAME / rea.EFFORT_HISTORY_FILE_NAME).write_text(
            json.dumps(valid) + "\n", encoding="utf-8"
        )
        (self.hermes_home / "plugin-data").symlink_to(outside)
        self.assertEqual(rea.read_effort_history(), [])
        self.assertEqual(rea.effort_stats()["records"], 0)

    def test_o1_append_hot_path_avoids_rereading_and_rewriting(self) -> None:
        with (
            mock.patch.object(receipt_history, "_write_lines", wraps=receipt_history._write_lines) as rewrite,
            mock.patch.object(receipt_history, "_read_lines", wraps=receipt_history._read_lines) as read_lines,
        ):
            for idx in range(6):
                self.assertTrue(
                    rea.append_effort_record(
                        _base_receipt(turn_id=f"o1-{idx}"),
                        data_dir=self.data,
                        now=self.clock,
                        max_records=4,
                        slack_records=2,
                    )
                )
            # First write creates the file via _write_lines; the next 5 are O(1) O_APPEND with zero reads.
            self.assertEqual((rewrite.call_count, read_lines.call_count), (1, 0))
            self.assertEqual(len(rea.read_effort_history(data_dir=self.data)), 6)


if __name__ == "__main__":
    unittest.main()
