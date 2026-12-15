"""Offline, synthetic evaluation for the local Switchyard wow report."""
from __future__ import annotations

import argparse
import io
import json
import re
import statistics
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import hermes_switchyard
from hermes_switchyard import cache_locked_compaction as clc
from hermes_switchyard import receipt_history, receipt_state
from hermes_switchyard import wow
from hermes_switchyard.automatic import build_routing_receipt
from hermes_switchyard.reasoning_effort_adapter import (
    ReasoningEffortController, append_effort_record, build_effort_record,
    register_reasoning_effort_adapter,
)


class WowCommandTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="wow-synthetic-")
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name)
        self.data_patch = mock.patch.object(wow, "_profile_data_dir", return_value=self.data)
        self.data_patch.start()
        self.addCleanup(self.data_patch.stop)
        hermes_switchyard.reset_runtime_status()

    def command(self, *args):
        parser = argparse.ArgumentParser()
        hermes_switchyard._setup_cli(parser)
        parsed = parser.parse_args(args)
        output = io.StringIO()
        with redirect_stdout(output):
            code = hermes_switchyard._cli_handler(parsed)
        return code, output.getvalue()

    def assert_metric_pairs(self, report, expected):
        actual = {name: (metric.get("count", metric.get("value")), metric["n"])
                  for name, metric in report["metrics"].items()}
        # These local-only fixtures have no compaction or explicit-tool records.
        self.assertEqual(actual, {
            "compaction_scoring_failures": (None, 0), "compaction_preflight_errors": (None, 0),
            "compaction_batches_dropped": (None, 0), "extractive_compactions": (None, 0),
            "fallback_compactions": (None, 0), "costed_explicit_tool_median_latency_ms": (None, 0),
            "hosted_attempts": (0, expected["observed_turns"][0]), "hosted_successes": (0, 0),
            "hosted_abstentions_then_loaded": (None, 0), "loads_outside_shortlist": (None, 0),
            "skills_deferred": (0, expected["skills_selected"][0]),
            "skills_setup_needed": (0, expected["skills_selected"][0]),
            "skill_load_failures": (0, expected["skills_selected"][0]),
            **expected,
        })

    def test_empty_valid_sources_report_observed_zero_without_population_claim(self):
        (self.data / "receipt-history.jsonl").write_text("")
        (self.data / "effort-history.jsonl").write_text("")
        code, text = self.command("wow", "--json")
        self.assertEqual(code, 0)
        report = json.loads(text)
        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(report["window"]["days"], 7)
        self.assertEqual(report["plugin_state"], "not_registered_here")
        self.assertEqual(report["sources"]["routing"]["state"], "available")
        self.assertEqual(report["metrics"]["observed_turns"], {"count": 0, "n": 0, "status": "observed"})
        self.assertEqual(report["metrics"]["jev_calls"], {"count": 0, "n": 0, "status": "observed"})
        self.assertEqual(report["metrics"]["median_latency_ms"], {"value": None, "n": 0, "status": "unknown"})
        self.assert_metric_pairs(report, {
            "observed_turns": (0, 0), "skills_selected": (0, 0), "skills_loaded": (0, 0),
            "staged_skill_hits": (None, 0), "skills_refetched": (None, 0),
            "below_cap_turns": (0, 0), "light_turn_bypasses": (0, 0),
            "projection_hits": (None, 0), "projection_errors": (None, 0), "projection_omitted_bytes": (None, 0),
            "jev_calls": (0, 0), "median_latency_ms": (None, 0),
            "explicit_tool_median_latency_ms": (None, 0),
            "hosted_failures": (0, 0), "hosted_abstentions": (0, 0),
        })
        self.assertIn("retained", report["coverage"])

    def test_compaction_attempts_exclude_preflight_drops_and_out_of_window_rows(self):
        clock = datetime(2026, 9, 29, tzinfo=timezone.utc)
        path = self.data / clc.COMPACTION_HISTORY_FILENAME
        for event, fields in (
            ("batch_scored", dict(jev_calls=1, payload_mode="metadata_only")),
            ("batch_error", dict(jev_calls=1, jev_errors=1, payload_mode="excerpts",
                                 hosted_error_detail="http_403_policy")),
            ("batch_error", dict(jev_calls=1, jev_errors=1)),  # legacy
            ("batch_error", dict(jev_errors=1)),
            ("batch_dropped", {}),
            ("extractive_compaction", {}),
            ("fallback_compaction", {}),
            ("batch_scored", dict(jev_calls=1, now=clock - timedelta(days=8))),
            ("batch_error", dict(jev_calls=1, jev_errors=1, now=clock + timedelta(seconds=1))),
        ):
            record = clc.build_compaction_record(event, session_id="fixture-private", **{"now": clock, **fields})
            self.assertTrue(clc.append_compaction_record(record, path=path))
        with path.open("a") as handle:
            handle.write('{"payload_mode":"fixture-private"}\n')
        report = wow.build_report(data_dir=self.data, now=clock)
        self.assertIn("compaction", report["sources"])
        source = report["sources"]["compaction"]
        self.assertEqual(source["state"], "partial")
        self.assertEqual(source["first_recorded_at"], "2026-09-29T00:00:00Z")
        self.assertEqual(source["last_recorded_at"], source["first_recorded_at"])
        self.assertEqual(source["by_error_detail"], {"http_403_policy": 1, "unknown": 1})
        self.assertEqual(source["by_payload_mode"]["metadata_only"], {"attempts": 1, "failures": 0})
        metrics = report["metrics"]
        self.assertEqual(metrics["compaction_scoring_failures"], {"count": 2, "n": 3, "status": "partial"})
        for name in ("compaction_preflight_errors", "compaction_batches_dropped",
                     "extractive_compactions", "fallback_compactions"):
            self.assertEqual(metrics[name], {"count": 1, "n": 7, "status": "partial"})
        text = wow.format_text(report)
        self.assertIn("Scoring failures: 2/3 (66.7%)", text)
        self.assertIn("http_403_policy", text)
        self.assertIn("metadata_only", text)
        self.assertNotIn("unknown 1", text)
        self.assertNotIn("Mode unrecorded", text)
        self.assertNotIn("fixture-private", text + json.dumps(report))

    def test_reading_a_fresh_profile_creates_no_plugin_data(self):
        self.data_patch.stop()
        with (mock.patch.object(wow, "_active_hermes_home", return_value=self.data),
              mock.patch.object(receipt_state, "_plugin_data_dir", side_effect=AssertionError("creating accessor"))):
            report = wow.build_report()
        self.assertEqual(list(self.data.iterdir()), [])
        self.assertEqual(report["sources"]["compaction"]["state"], "unavailable")
        self.assertIsNone(report["metrics"]["compaction_scoring_failures"]["count"])

    def test_hosted_abstention_followup_uses_observed_turns_and_complete_shortlists_only(self):
        gate = dict(reasons=["needs_skill_below_threshold"], top_candidate="fixture-top",
                    needs_skill=0.7, confidence=0.9, winning_probability=0.9, runner_up_probability=0.1)
        for index, (views, offered) in enumerate((
            (["fixture-other"], ["fixture-top", "fixture-next"]),
            (["fixture-top"], ["category/fixture-top", "fixture-next"]),
            (["fixture-other"], ["fixture-top"]),  # incomplete
            ([], None),
            (None, None),  # unobserved
        )):
            receipt = build_routing_receipt(dict(
                hosted_attempted=True, request_count=1, hosted_gate=gate, candidate_count=252,
                shortlist_policy="local_prefilter_shortlist", offered_count=2, excluded_count=250,
                offered_names=offered,
            ))
            if views is not None:
                receipt["model_skill_views"] = views
            self.assertTrue(receipt_history.append_receipt_history(
                receipt, data_dir=self.data, session_id="s1", turn_id=f"t{index}"))
        for status in ("loaded", "load_deferred", "load_failed", "setup_needed"):
            receipt = build_routing_receipt({"selected": "fixture-local", "source": "local"})
            receipt.update(consumer_status=status, skill_load_verified=status == "loaded",
                           loaded_skill="fixture-local" if status == "loaded" else None,
                           loaded_source="local" if status == "loaded" else None)
            self.assertTrue(receipt_history.append_receipt_history(
                receipt, data_dir=self.data, session_id="s1", turn_id=status))
        report = wow.build_report(data_dir=self.data)
        metrics = report["metrics"]
        self.assertIn("hosted_attempts", metrics)
        for key, count, n in (
            ("hosted_attempts", 5, 9), ("hosted_successes", 5, 5),
            ("hosted_abstentions_then_loaded", 3, 4), ("loads_outside_shortlist", 1, 2),
            ("skills_deferred", 1, 4), ("skill_load_failures", 1, 4), ("skills_setup_needed", 1, 4),
        ):
            self.assertEqual(metrics[key], {"count": count, "n": n, "status": "observed"})
        self.assertEqual(report["sources"]["routing"]["abstention_gate_reasons"], {"needs_skill_below_threshold": 5})
        text = wow.format_text(report)
        self.assertIn("Hosted abstentions: 5/5 (100.0%)", text)
        self.assertIn("3/4", text)
        self.assertIn("1/2", text)
        self.assertIn("Verified preloads: 1/9 (11.1%)", text)
        self.assertIn("Setup needed 1, Deferred 1, Failed 1", text)
        self.assertNotIn("fixture-", text + json.dumps(report))

    def test_tool_latency_separates_costed_samples_from_elapsed_times_and_partial_subtotals(self):
        from hermes_switchyard import tool_history

        for ms, cost, incomplete, requests in (
            (0.06, None, False, 1), (0.07, 0.001, True, 1), (100, 0.0, False, 1),
            (255, 0.001, False, 1), (1000, 0.01, False, 2),
        ):
            record = tool_history.build_tool_record(tool_name="jev_assess", latency_ms=ms,
                request_count=requests, cost=cost, cost_incomplete=incomplete)
            self.assertTrue(tool_history.append_tool_record(record, data_dir=self.data))
        report = wow.build_report(data_dir=self.data)
        self.assertEqual(report["metrics"]["explicit_tool_median_latency_ms"],
                         {"value": 50.035, "n": 4, "status": "observed"})
        self.assertEqual(report["metrics"].get("costed_explicit_tool_median_latency_ms"),
                         {"value": 177.5, "n": 2, "status": "observed"})
        self.assertIn("177.5", wow.format_text(report))

    def test_mixed_receipts_have_exact_counts_denominators_and_one_call_median(self):
        clock = datetime.now(timezone.utc).replace(microsecond=0)
        def routing(turn, *, selected=None, source="none", attempted=False, requests=0,
                    latency=0, error=None, skipped=None, bypass=None, loaded=False,
                    when=None):
            receipt = build_routing_receipt({
                "selected": selected, "source": source, "hosted_attempted": attempted,
                "request_count": requests, "total_latency_ms": latency,
                "hosted_error": error, "hosted_skipped": skipped, "bypass_reason": bypass,
            })
            if loaded:
                receipt.update(consumer_status="loaded", loaded_skill=selected,
                               loaded_source=source, skill_load_verified=True)
            self.assertTrue(receipt_history.append_receipt_history(
                receipt, session_id="s1", turn_id=turn, now=when or clock, data_dir=self.data
            ))

        routing("old", selected="old-skill", source="local", when=clock - timedelta(days=8))
        routing("a", selected="skill-a", source="jev", attempted=True, requests=2,
                latency=90, loaded=True)
        routing("b", skipped="light_no_skill", bypass="light_no_skill")
        routing("c", attempted=True, requests=1, latency=70,
                error="transport_or_execution_failure")
        routing("d", attempted=True, requests=1, latency=30)
        routing("e", selected="skill-e", source="local", loaded=True)

        def effort(turn, sent, *, called=False, latency=None):
            self.assertTrue(append_effort_record({
                "session_id": "s1", "turn_id": turn, "mode": "auto",
                "requested_effort": "high", "cap": "high", "effort": sent,
                "jev_called": called, "jev_latency_ms": latency,
            }, now=clock, data_dir=self.data))

        effort("a", "low", called=True, latency=21)
        effort("a", "medium")
        effort("b", "low")
        effort("c", "high", called=True, latency=18)
        effort("e", "low")
        code, text = self.command("wow", "--json")
        self.assertEqual(code, 0)
        report = json.loads(text)
        expected = {
            "observed_turns": (5, 5), "skills_selected": (2, 5),
            "skills_loaded": (2, 5), "skills_refetched": (None, 0), "light_turn_bypasses": (1, 5),
            "hosted_failures": (1, 5), "hosted_abstentions": (1, 5),
            "below_cap_turns": (3, 4), "jev_calls": (6, 10),
        }
        for name, (count, n) in expected.items():
            with self.subTest(metric=name):
                self.assertEqual(report["metrics"][name]["count"], count)
                self.assertEqual(report["metrics"][name]["n"], n)
        self.assertEqual(report["metrics"]["median_latency_ms"],
                         {"value": 25.5, "n": 4, "status": "observed"})
        self.assertEqual(len(receipt_history.read_history(data_dir=self.data)), 6)
        self.assertEqual(set(report["sources"]["routing"]),
                         {"state", "first_recorded_at", "last_recorded_at", "abstention_gate_reasons"})
        self.assertEqual(set(report["sources"]["effort"]),
                         {"state", "first_recorded_at", "last_recorded_at", "truncated", "adapter_here"})
        self.assertIs(report["sources"]["effort"]["truncated"], False)
        self.assertNotIn("skill-a", text)
        self.assertNotIn("skill-e", text)
        self.assertEqual(self.command("wow", "--days", "0")[0], 2)

    def test_missing_source_is_unknown_not_a_zero_count(self):
        (self.data / "receipt-history.jsonl").write_text("")
        code, text = self.command("wow", "--json")
        self.assertEqual(code, 0)
        report = json.loads(text)
        self.assertEqual(report["sources"]["effort"]["state"], "unavailable")
        self.assertEqual(report["metrics"]["below_cap_turns"],
                         {"count": None, "n": 0, "status": "unknown"})
        self.assertEqual(report["metrics"]["jev_calls"],
                         {"count": None, "n": 0, "status": "unknown"})
        self.assertEqual(report["metrics"]["median_latency_ms"]["value"], None)
        self.assertEqual(report["metrics"]["observed_turns"]["count"], 0)

    def test_malformed_lines_and_effort_content_are_partial_without_leaking(self):
        marker = "SYNTHETIC_SECRET_DO_NOT_ECHO"
        (self.data / "receipt-history.jsonl").write_text(
            json.dumps({"content": marker, "local_path": "/synthetic/private"}) + "\n"
        )
        (self.data / "effort-history.jsonl").write_text(json.dumps({
            "schema": 1, "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "session_id": "s1", "turn_id": "t1", "cap": None, "sent": None,
            "jev_called": False, "jev_latency_ms": None,
            "content": marker, "local_path": "/synthetic/private",
        }) + "\n")
        for flags in (("--json",), ()):
            code, output = self.command("wow", *flags)
            self.assertEqual(code, 0)
            self.assertNotIn(marker, output)
            self.assertNotIn("/synthetic/private", output)
            self.assertNotIn('"content"', output)
        report = json.loads(self.command("wow", "--json")[1])
        self.assertEqual(report["sources"]["routing"]["state"], "partial")
        self.assertEqual(report["sources"]["effort"]["state"], "partial")
        self.assertEqual(report["metrics"]["observed_turns"]["count"], 0)
        self.assertEqual(report["metrics"]["observed_turns"]["status"], "partial")
        self.assertEqual(report["metrics"]["below_cap_turns"]["count"], None)
        self.assertEqual(report["metrics"]["below_cap_turns"]["status"], "unknown")
        self.assert_metric_pairs(report, {
            "observed_turns": (0, 0), "skills_selected": (0, 0), "skills_loaded": (0, 0),
            "staged_skill_hits": (None, 0), "skills_refetched": (None, 0),
            "below_cap_turns": (None, 0), "light_turn_bypasses": (0, 0),
            "projection_hits": (None, 0), "projection_errors": (None, 0), "projection_omitted_bytes": (None, 0),
            "jev_calls": (0, 0), "median_latency_ms": (None, 0),
            "explicit_tool_median_latency_ms": (None, 0),
            "hosted_failures": (0, 0), "hosted_abstentions": (0, 0),
        })

    def test_symlink_history_is_not_followed(self):
        source = self.data / "synthetic-target.jsonl"
        source.write_text("private-marker\n")
        (self.data / "receipt-history.jsonl").symlink_to(source)
        report = json.loads(self.command("wow", "--json")[1])
        self.assertEqual(report["sources"]["routing"]["state"], "unavailable")
        self.assertNotIn("private-marker", json.dumps(report))

    def test_default_writer_retains_no_more_than_500_turns(self):
        receipt = build_routing_receipt({"selected": "synthetic-skill", "source": "local"})
        for index in range(501):
            self.assertTrue(receipt_history.append_receipt_history(
                receipt, session_id="s1", turn_id=f"t{index}", data_dir=self.data))
        retained = receipt_history.read_history(data_dir=self.data)
        self.assertEqual(len(retained), 500)
        self.assertEqual(retained[0]["turn_id"], "t1")
        report = json.loads(self.command("wow", "--json")[1])
        self.assertEqual(report["sources"]["routing"]["state"], "partial")
        self.assertEqual(report["metrics"]["observed_turns"],
                         {"count": 500, "n": 500, "status": "partial"})
        self.assert_metric_pairs(report, {
            "observed_turns": (500, 500), "skills_selected": (500, 500),
            "skills_loaded": (0, 500), "staged_skill_hits": (None, 0),
            "skills_refetched": (None, 0), "below_cap_turns": (None, 0),
            "light_turn_bypasses": (0, 500),
            "projection_hits": (None, 0), "projection_errors": (None, 0), "projection_omitted_bytes": (None, 0),
            "jev_calls": (None, 500),
            "median_latency_ms": (None, 0), "explicit_tool_median_latency_ms": (None, 0),
            "hosted_failures": (0, 500),
            "hosted_abstentions": (0, 500),
        })
        self.assertIn("retained", report["coverage"])

    def test_slash_and_cli_share_schema_without_provider_or_session_store(self):
        (self.data / "receipt-history.jsonl").write_text("")
        (self.data / "effort-history.jsonl").write_text("")
        controller = ReasoningEffortController(
            client_factory=lambda: self.fail("client factory must not run"))
        with (mock.patch("hermes_switchyard.client.DecisionClient.decide",
                         side_effect=AssertionError("provider called")) as provider,
              mock.patch("socket.socket.connect", side_effect=AssertionError("network called")) as network,
              mock.patch("sqlite3.connect", side_effect=AssertionError("session store read")) as session_store,
              mock.patch.object(hermes_switchyard, "_secret",
                                side_effect=AssertionError("secrets accessed"))):
            slash_json = json.loads(controller.handle_command("wow --days 3 --json"))
            code, cli_text = self.command("wow", "--days", "3", "--json")
            slash_text = controller.handle_command("wow --days 3")
        provider.assert_not_called()
        network.assert_not_called()
        session_store.assert_not_called()
        self.assertEqual(code, 0)
        self.assertEqual(slash_json["metrics"], json.loads(cli_text)["metrics"])
        self.assertEqual(slash_json["plugin_state"], "registered_here")
        self.assertIn("3 days requested", slash_text)
        self.assertIn("No recorded activity in this window.", slash_text)
        self.assertNotIn("unknown", slash_text.lower())
        self.assertNotIn("saved", slash_text.lower())
        self.assertIn("Usage", controller.handle_command("wow --days no"))

    def test_slash_remains_read_only_when_adaptive_effort_is_disabled(self):
        (self.data / "receipt-history.jsonl").write_text("")
        (self.data / "effort-history.jsonl").write_text("")
        commands = {}
        ctx = SimpleNamespace(register_command=lambda name, handler, **kwargs:
                              commands.setdefault(name, handler))
        receipt = register_reasoning_effort_adapter(ctx, enabled=False)
        self.assertEqual(receipt["mode"], "disabled")
        self.assertEqual(json.loads(commands["switchyard"]("wow --json"))["sources"]["effort"].get("adapter_here"),
                         "disabled")
        self.assertIn("switchyard", commands)
        self.assertEqual(json.loads(commands["switchyard"]("wow --json"))["plugin_state"],
                         "registered_here")
        self.assertIn("disabled", commands["switchyard"]("effort status"))

    def test_malformed_numeric_effort_does_not_become_a_call_or_median(self):
        (self.data / "receipt-history.jsonl").write_text("")
        (self.data / "effort-history.jsonl").write_text(json.dumps({
            "schema": 1, "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "session_id": "s1", "turn_id": "t1", "cap": "high", "sent": "low",
            "jev_called": "true", "jev_latency_ms": float("nan"),
        }) + "\n")
        code, text = self.command("wow", "--json")
        self.assertEqual(code, 0)
        report = json.loads(text, parse_constant=lambda value: self.fail(f"non-finite JSON: {value}"))
        self.assertEqual(report["sources"]["effort"]["state"], "partial")
        self.assertEqual(report["metrics"]["below_cap_turns"]["count"], None)
        self.assertEqual(report["metrics"]["median_latency_ms"]["value"], None)

    def test_future_record_is_outside_the_trailing_window(self):
        (self.data / "effort-history.jsonl").write_text("")
        self.assertTrue(receipt_history.append_receipt_history(
            build_routing_receipt({"selected": "future-skill", "source": "local"}),
            session_id="s1", turn_id="future", data_dir=self.data,
            now=datetime.now(timezone.utc) + timedelta(days=1)))
        report = json.loads(self.command("wow", "--json")[1])
        self.assertEqual(len(receipt_history.read_history(data_dir=self.data)), 1)
        self.assertEqual(report["metrics"]["observed_turns"]["count"], 0)

    def test_hostile_effort_field_shape_is_partial_not_a_report_crash(self):
        (self.data / "receipt-history.jsonl").write_text("")
        (self.data / "effort-history.jsonl").write_text(json.dumps({
            "schema": 1, "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "session_id": "s1", "turn_id": "t1", "cap": ["high"],
            "sent": {"low": "private-content"}, "jev_called": False,
            "jev_latency_ms": None,
        }) + "\n")
        code, text = self.command("wow", "--json")
        self.assertEqual(code, 0)
        self.assertNotIn("private-content", text)
        self.assertEqual(json.loads(text)["sources"]["effort"]["state"], "partial")

    def test_unsupported_effort_schema_or_mode_is_partial(self):
        (self.data / "receipt-history.jsonl").write_text("")
        self.assertTrue(append_effort_record({
            "session_id": "s1", "turn_id": "t1", "mode": "auto",
            "requested_effort": "high", "cap": "high", "effort": "low",
            "jev_called": True, "jev_latency_ms": 12,
        }, data_dir=self.data))
        path = self.data / "effort-history.jsonl"
        original = json.loads(path.read_text())
        for key, invalid in (("schema", True), ("mode", "private-content"), ("jev_provider", ["private-content"])):
            with self.subTest(field=key):
                path.write_text(json.dumps({**original, key: invalid}) + "\n")
                code, output = self.command("wow", "--json")
                self.assertEqual(code, 0)
                self.assertNotIn("private-content", output)
                report = json.loads(output)
                self.assertEqual(report["sources"]["effort"]["state"], "partial")
                self.assertEqual(report["metrics"]["jev_calls"]["status"], "partial")

    def test_displayed_bounds_include_second_precision_receipts(self):
        clock = datetime(2026, 9, 29, 17, 0, 0, 987654, tzinfo=timezone.utc)
        upper = clock.replace(microsecond=0)
        lower = upper - timedelta(days=7)
        for turn, stamp, result in (
            ("before", lower - timedelta(seconds=1), {
                "hosted_attempted": True, "hosted_error": "transport_or_execution_failure",
            }),
            ("at-lower", lower, {"bypass_reason": "light_no_skill"}),
            ("at-upper", upper, {"selected": "boundary-skill", "source": "local"}),
        ):
            receipt = build_routing_receipt(result)
            if turn == "at-upper":
                receipt.update(consumer_status="loaded", loaded_skill="boundary-skill",
                               loaded_source="local", skill_load_verified=True)
            self.assertTrue(receipt_history.append_receipt_history(
                receipt, session_id="s1", turn_id=turn, now=stamp, data_dir=self.data))
            self.assertTrue(append_effort_record({
                "session_id": "s1", "turn_id": turn, "mode": "auto",
                "cap": "high", "effort": "high" if turn == "before" else "low",
                "jev_called": False,
            }, now=stamp, data_dir=self.data))
        self.assertEqual(receipt_history.read_history(data_dir=self.data)[1]["recorded_at"],
                         "2026-09-22T17:00:00Z")
        self.assertEqual(receipt_history.read_history(data_dir=self.data)[2]["recorded_at"],
                         "2026-09-29T17:00:00Z")
        report = wow.build_report(data_dir=self.data, now=clock)
        self.assertEqual(report["window"], {"days": 7, "from": "2026-09-22T17:00:00Z",
                                            "to": "2026-09-29T17:00:00Z"})
        available = {"state": "available", "first_recorded_at": "2026-09-22T17:00:00Z",
                     "last_recorded_at": "2026-09-29T17:00:00Z"}
        missing = {"state": "unavailable", "first_recorded_at": None, "last_recorded_at": None}
        self.assertEqual(report["sources"], {
            "routing": {**available, "abstention_gate_reasons": {}},
            "effort": {**available, "truncated": False, "adapter_here": "unknown"},
            "projection": missing, "tools": missing,
            "compaction": {**missing, "by_error_detail": {}, "by_payload_mode": {}},
        })
        self.assert_metric_pairs(report, {
            "observed_turns": (2, 2), "skills_selected": (1, 2), "skills_loaded": (1, 2),
            "staged_skill_hits": (None, 0), "skills_refetched": (None, 0),
            "below_cap_turns": (2, 2), "light_turn_bypasses": (1, 2),
            "projection_hits": (None, 0), "projection_errors": (None, 0), "projection_omitted_bytes": (None, 0),
            "jev_calls": (0, 4), "median_latency_ms": (None, 0),
            "explicit_tool_median_latency_ms": (None, 0),
            "hosted_failures": (0, 2), "hosted_abstentions": (0, 2),
        })

    def test_rotated_history_counts_only_the_current_retained_file(self):
        clock = datetime(2026, 9, 29, 17, 0, tzinfo=timezone.utc)
        (self.data / "effort-history.jsonl").write_text("")
        receipt = build_routing_receipt({"selected": "synthetic-skill", "source": "local"})
        self.assertTrue(receipt_history.append_receipt_history(
            receipt, session_id="s1", turn_id="old", data_dir=self.data, now=clock))
        (self.data / "receipt-history.jsonl").rename(self.data / "receipt-history.jsonl.1")
        self.assertTrue(receipt_history.append_receipt_history(
            receipt, session_id="s1", turn_id="new", data_dir=self.data, now=clock))
        report = wow.build_report(data_dir=self.data, now=clock)
        self.assertEqual(report["window"], {"days": 7, "from": "2026-09-22T17:00:00Z",
                                            "to": "2026-09-29T17:00:00Z"})
        self.assertEqual(report["metrics"]["observed_turns"],
                         {"count": 1, "n": 1, "status": "observed"})
        self.assert_metric_pairs(report, {
            "observed_turns": (1, 1), "skills_selected": (1, 1), "skills_loaded": (0, 1),
            "staged_skill_hits": (None, 0), "skills_refetched": (None, 0),
            "below_cap_turns": (0, 0), "light_turn_bypasses": (0, 1),
            "projection_hits": (None, 0), "projection_errors": (None, 0), "projection_omitted_bytes": (None, 0),
            "jev_calls": (0, 1), "median_latency_ms": (None, 0),
            "explicit_tool_median_latency_ms": (None, 0),
            "hosted_failures": (0, 1), "hosted_abstentions": (0, 1),
        })
        self.assertIn("not all Hermes turns", report["coverage"])

    def test_small_byte_bound_keeps_only_retained_turns(self):
        clock = datetime(2026, 9, 29, 17, 0, tzinfo=timezone.utc)
        receipt = build_routing_receipt({"selected": "synthetic-skill", "source": "local"})
        self.assertTrue(receipt_history.append_receipt_history(
            receipt, session_id="s1", turn_id="t0", data_dir=self.data, now=clock))
        bound = (self.data / "receipt-history.jsonl").stat().st_size + 4
        self.assertTrue(receipt_history.append_receipt_history(
            receipt, session_id="s1", turn_id="t1", data_dir=self.data, now=clock,
            max_bytes=bound))
        retained = receipt_history.read_history(data_dir=self.data)
        self.assertEqual([r["turn_id"] for r in retained], ["t1"])
        (self.data / "effort-history.jsonl").write_text("")
        report = wow.build_report(data_dir=self.data, now=clock)
        self.assertEqual(report["metrics"]["observed_turns"]["count"], 1)
        self.assertEqual(report["metrics"]["observed_turns"]["n"], 1)

    def test_in_process_command_p50_under_200ms_on_frozen_fixture(self):
        clock = datetime(2026, 9, 29, 17, 0, tzinfo=timezone.utc)
        receipt = build_routing_receipt({"selected": "synthetic-skill", "source": "local"})
        for i in range(5):
            self.assertTrue(receipt_history.append_receipt_history(
                receipt, session_id="s1", turn_id=f"t{i}", data_dir=self.data, now=clock))
        for i in range(5):
            self.assertTrue(append_effort_record({
                "session_id": "s1", "turn_id": f"t{i}", "cap": "high", "effort": "low",
                "jev_called": False,
            }, now=clock, data_dir=self.data))
        samples_ms = []
        with mock.patch.object(wow, "datetime", wraps=datetime) as fake_clock:
            fake_clock.now.return_value = clock
            for _ in range(31):
                start = time.perf_counter_ns()
                code, output = self.command("wow", "--json")
                samples_ms.append((time.perf_counter_ns() - start) / 1_000_000)
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(output)["metrics"]["observed_turns"]["count"], 5)
        median_ms = statistics.median(samples_ms)
        print(json.dumps({"wow_in_process_p50_ms": median_ms, "n": len(samples_ms),
                          "fixture_clock": "2026-09-29T17:00:00Z", "routing_records": 5,
                          "effort_records": 5, "raw_ms": samples_ms}))
        self.assertLess(median_ms, 200)

    def assert_cost_lines_have_no_unmeasured_claims(self, text: str, *, expect_cost_section: bool = True):
        lower = text.lower()
        for forbidden in ("$", "usd", "cheaper", "saved"):
            self.assertNotIn(forbidden, lower)
        cost_lines = [line for line in text.splitlines() if "Recorded Jev cost" in line or "Not costed here" in line]
        self.assertEqual(len(cost_lines), 2 if expect_cost_section else 0)
        for line in cost_lines:
            self.assertNotIn("saving", line.lower())

    def _unwrap_text(self, text: str) -> str:
        stripped = re.sub(r"(?m)^(?:│  |╰─ |   )", "", text)
        return " ".join(stripped.split())

    def assert_no_orphan_or_placeholder_sections(self, text: str, *, is_dashboard: bool):
        lines = text.splitlines()
        if is_dashboard:
            section_indices = [i for i, line in enumerate(lines) if line.startswith("├─ ")]
            for idx, start in enumerate(section_indices):
                end = section_indices[idx + 1] if idx + 1 < len(section_indices) else len(lines)
                body = [line for line in lines[start + 1:end] if line.strip()]
                self.assertTrue(body, f"orphan dashboard section: {lines[start]}")
                has_measured = any(
                    re.search(r"\d", line) or "partial" in line or "available" in line
                    for line in body
                )
                self.assertTrue(has_measured, f"label-only dashboard section: {lines[start]} -> {body}")
        else:
            known_headings = {
                "Skill routing",
                "Projection and effort",
                "Compaction",
                "Elapsed time (p50)",
                "Jev calls",
                "Recorded Jev cost (provider-reported)",
                "Retained history (UTC)",
            }
            for i, line in enumerate(lines):
                if line in known_headings:
                    body = []
                    for nxt in lines[i + 1:]:
                        if not nxt.strip():
                            break
                        body.append(nxt)
                    self.assertTrue(body, f"orphan plain section: {line}")
                    has_measured = any(
                        re.search(r"\d", item) or "partial" in item or "available" in item
                        for item in body
                    )
                    self.assertTrue(has_measured, f"label-only plain section: {line} -> {body}")
        for forbidden in (
            "Mode unrecorded",
            "Total spend, token savings and task quality remain unknown",
            "0/0",
        ):
            self.assertNotIn(forbidden, text)

    def test_recorded_cost_unknown_when_hosted_turns_lack_cost_even_with_local_turns(self):
        clock = datetime(2026, 9, 29, 17, 0, tzinfo=timezone.utc)
        (self.data / "effort-history.jsonl").write_text("", encoding="utf-8")
        for turn, result in (
            ("local-1", {"selected": "local-a", "source": "local"}),
            ("local-2", {"bypass_reason": "light_no_skill", "hosted_skipped": "light_no_skill"}),
            ("hosted-none", {"hosted_attempted": True, "request_count": 1, "total_usage": {"cost": None, "total_tokens": 25}}),
            ("hosted-empty", {"hosted_attempted": True, "request_count": 1, "total_usage": {}}),
            ("hosted-absent", {"selected": "jev-a", "source": "jev", "hosted_attempted": True, "request_count": 2, "total_usage": {"total_tokens": 40}}),
        ):
            receipt = build_routing_receipt(result)
            self.assertTrue(receipt_history.append_receipt_history(
                receipt, session_id="s1", turn_id=turn, now=clock, data_dir=self.data
            ))

        report = wow.build_report(days=7, data_dir=self.data, now=clock)
        self.assertEqual(
            report["recorded_cost"],
            {
                "value": None,
                "status": "unknown",
                "n": 5,
                "hosted_turns": 3,
                "costed_hosted_turns": 0,
                "unknown_cost_turns": 3,
                "uncosted_effort_jev_calls": 0,
                "uncosted_effort_jev_calls_status": "observed",
                "effort_jev_cost": 0.0,
                "costed_effort_jev_calls": 0,
                "explicit_tool_jev_cost": None,
                "costed_explicit_tool_calls": None,
                "incomplete_explicit_tool_calls": None,
                "uncosted_explicit_tool_calls": None,
                "uncosted_explicit_tool_calls_status": "unknown",
                "scope": "automatic_skill_routing_receipts",
                "unit": "provider_reported",
            },
        )
        text = wow.format_text(report)
        self.assertIn("Routing: 3 unpriced (3 hosted turns)", text)
        self.assertNotIn("unknown", text.lower())
        self.assert_cost_lines_have_no_unmeasured_claims(text)

    def test_effort_records_with_jev_cost_are_costed_not_counted_as_uncosted(self):
        clock = datetime(2026, 9, 29, 17, 0, tzinfo=timezone.utc)
        (self.data / "receipt-history.jsonl").write_text("", encoding="utf-8")
        for turn, usage in (("e1", {"cost": 0.00002, "total_tokens": 90}), ("e2", {"total_tokens": 80})):
            self.assertTrue(append_effort_record({
                "session_id": "s1", "turn_id": turn, "mode": "auto", "cap": "high", "effort": "low",
                "jev_called": True, "jev_latency_ms": 20, "jev_usage": usage, "jev_provider": "typesafe",
                "cache_read_input_tokens": 1200,
            }, now=clock, data_dir=self.data))
        report = wow.build_report(days=7, data_dir=self.data, now=clock)
        cost = report["recorded_cost"]
        self.assertEqual(report["sources"]["effort"]["state"], "available")
        self.assertEqual((cost["effort_jev_cost"], cost["costed_effort_jev_calls"]), (0.00002, 1))
        self.assertEqual(cost["uncosted_effort_jev_calls"], 1)
        effort_text = wow.format_text(report)
        self.assertIn("Provider-reported effort cost: 0.00002 across 1 call.", effort_text)
        self.assertIn("Effort: 0.00002 (1 costed, 1 unpriced)", effort_text)

    def test_recorded_cost_failed_hosted_attempt_with_zero_requests_is_unknown_not_zero(self):
        clock = datetime(2026, 9, 29, 17, 0, tzinfo=timezone.utc)
        (self.data / "effort-history.jsonl").write_text("", encoding="utf-8")
        receipt = build_routing_receipt({
            "hosted_attempted": True,
            "request_count": 0,
            "hosted_error": "transport_or_execution_failure",
            "total_usage": {},
        })
        self.assertTrue(receipt_history.append_receipt_history(
            receipt, session_id="s1", turn_id="t1", now=clock, data_dir=self.data
        ))
        report = wow.build_report(days=7, data_dir=self.data, now=clock)
        self.assertIsNone(report["recorded_cost"]["value"])
        self.assertEqual(report["recorded_cost"]["status"], "unknown")
        self.assertEqual(report["recorded_cost"]["hosted_turns"], 1)
        self.assertEqual(report["recorded_cost"]["unknown_cost_turns"], 1)

    def test_recorded_cost_partial_and_complete_sums_with_uncosted_effort_calls(self):
        clock = datetime(2026, 9, 29, 17, 0, tzinfo=timezone.utc)
        for turn, cost in (("r1", 0.000055), ("r2", 0.00011), ("r3", None)):
            receipt = build_routing_receipt({
                "selected": "skill-a",
                "source": "jev",
                "hosted_attempted": True,
                "request_count": 1,
                "total_usage": {"cost": cost} if cost is not None else {},
            })
            self.assertTrue(receipt_history.append_receipt_history(
                receipt, session_id="s1", turn_id=turn, now=clock, data_dir=self.data
            ))
        for turn, called in (("e1", True), ("e2", True), ("e3", False)):
            self.assertTrue(append_effort_record({
                "session_id": "s1",
                "turn_id": turn,
                "mode": "auto",
                "cap": "high",
                "effort": "low",
                "jev_called": called,
                "jev_latency_ms": 20 if called else None,
            }, now=clock, data_dir=self.data))

        partial = wow.build_report(days=7, data_dir=self.data, now=clock)
        self.assertEqual(
            partial["recorded_cost"],
            {
                "value": 0.000165,
                "status": "partial",
                "n": 3,
                "hosted_turns": 3,
                "costed_hosted_turns": 2,
                "unknown_cost_turns": 1,
                "uncosted_effort_jev_calls": 2,
                "uncosted_effort_jev_calls_status": "observed",
                "effort_jev_cost": None,
                "costed_effort_jev_calls": 0,
                "explicit_tool_jev_cost": None,
                "costed_explicit_tool_calls": None,
                "incomplete_explicit_tool_calls": None,
                "uncosted_explicit_tool_calls": None,
                "uncosted_explicit_tool_calls_status": "unknown",
                "scope": "automatic_skill_routing_receipts",
                "unit": "provider_reported",
            },
        )
        partial_text = wow.format_text(partial)
        self.assertIn("Provider-reported routing cost: 0.000165 across 2 of 3 hosted turns.", partial_text)
        self.assertIn("Routing: 0.000165 (2 costed, 1 unpriced)", partial_text)
        self.assertIn("Effort: 2 unpriced", partial_text)
        self.assert_cost_lines_have_no_unmeasured_claims(partial_text)

        receipt_r3 = build_routing_receipt({
            "selected": "skill-a",
            "source": "jev",
            "hosted_attempted": True,
            "request_count": 1,
            "total_usage": {"cost": 0.000035},
        })
        self.assertTrue(receipt_history.append_receipt_history(
            receipt_r3, session_id="s1", turn_id="r3", now=clock, data_dir=self.data
        ))
        complete = wow.build_report(days=7, data_dir=self.data, now=clock)
        self.assertEqual(complete["recorded_cost"]["value"], 0.0002)
        self.assertEqual(complete["recorded_cost"]["status"], "observed")
        self.assertEqual(complete["recorded_cost"]["unknown_cost_turns"], 0)
        complete_text = wow.format_text(complete)
        self.assertIn("Provider-reported routing cost: 0.0002 across 3 of 3 hosted turns.", complete_text)
        self.assertIn("Routing: 0.0002 (3 costed)", complete_text)
        self.assert_cost_lines_have_no_unmeasured_claims(complete_text)

    def test_recorded_cost_tiny_nonzero_value_does_not_round_to_zero_in_text(self):
        clock = datetime(2026, 9, 29, 17, 0, tzinfo=timezone.utc)
        (self.data / "effort-history.jsonl").write_text("", encoding="utf-8")
        for turn, tiny in (("t1", 0.0000004), ("t2", 3e-9)):
            with self.subTest(tiny=tiny):
                (self.data / "receipt-history.jsonl").write_text("", encoding="utf-8")
                receipt = build_routing_receipt({
                    "selected": "skill-a",
                    "source": "jev",
                    "hosted_attempted": True,
                    "request_count": 1,
                    "total_usage": {"cost": tiny},
                })
                self.assertTrue(receipt_history.append_receipt_history(
                    receipt, session_id="s1", turn_id=turn, now=clock, data_dir=self.data
                ))
                report = wow.build_report(days=7, data_dir=self.data, now=clock)
                self.assertEqual(report["recorded_cost"]["value"], tiny)
                self.assertGreater(report["recorded_cost"]["value"], 0)
                text = wow.format_text(report)
                self.assertIn("Routing: <0.000001 (1 costed)", text)
                self.assertIn("Provider-reported routing cost: <0.000001 across 1 of 1 hosted turn.", text)
                self.assert_cost_lines_have_no_unmeasured_claims(text)

    def test_recorded_cost_empty_valid_and_unavailable_and_malformed_sources(self):
        clock = datetime(2026, 9, 29, 17, 0, tzinfo=timezone.utc)
        # Missing routing + missing effort -> both unknown/None
        unavailable = wow.build_report(days=7, data_dir=self.data, now=clock)
        self.assertIsNone(unavailable["recorded_cost"]["value"])
        self.assertEqual(unavailable["recorded_cost"]["status"], "unknown")
        self.assertIsNone(unavailable["recorded_cost"]["hosted_turns"])
        self.assertIsNone(unavailable["recorded_cost"]["costed_hosted_turns"])
        self.assertIsNone(unavailable["recorded_cost"]["unknown_cost_turns"])
        self.assertIsNone(unavailable["recorded_cost"]["uncosted_effort_jev_calls"])
        self.assertEqual(unavailable["recorded_cost"]["uncosted_effort_jev_calls_status"], "unknown")
        unavailable_text = wow.format_text(unavailable)
        self.assertIn("No local Switchyard history found yet.", unavailable_text)
        self.assertNotIn("0/0", unavailable_text)
        self.assertNotIn("unknown", unavailable_text.lower())
        self.assert_cost_lines_have_no_unmeasured_claims(unavailable_text, expect_cost_section=False)

        # Empty valid files -> 0.0 observed, 0 uncosted effort calls
        (self.data / "receipt-history.jsonl").write_text("", encoding="utf-8")
        (self.data / "effort-history.jsonl").write_text("", encoding="utf-8")
        empty = wow.build_report(days=7, data_dir=self.data, now=clock)
        self.assertEqual(empty["recorded_cost"]["value"], 0.0)
        self.assertEqual(empty["recorded_cost"]["status"], "observed")
        self.assertEqual(empty["recorded_cost"]["hosted_turns"], 0)
        self.assertEqual(empty["recorded_cost"]["uncosted_effort_jev_calls"], 0)
        self.assertEqual(empty["recorded_cost"]["uncosted_effort_jev_calls_status"], "observed")
        empty_text = wow.format_text(empty)
        self.assertIn("No recorded activity in this window.", empty_text)
        self.assertNotIn("0/0", empty_text)
        self.assert_cost_lines_have_no_unmeasured_claims(empty_text, expect_cost_section=False)

        # Malformed-only routing -> partial source with n=0 keeps turn counts unknown, not 0
        (self.data / "receipt-history.jsonl").write_text('{"bad": true}\n', encoding="utf-8")
        malformed = wow.build_report(days=7, data_dir=self.data, now=clock)
        self.assertIsNone(malformed["recorded_cost"]["value"])
        self.assertEqual(malformed["recorded_cost"]["status"], "unknown")
        self.assertIsNone(malformed["recorded_cost"]["hosted_turns"])
        self.assertIsNone(malformed["recorded_cost"]["costed_hosted_turns"])
        self.assertIsNone(malformed["recorded_cost"]["unknown_cost_turns"])
        malformed_text = wow.format_text(malformed)
        self.assertIn("partial local history", malformed_text)
        self.assertIn("No valid records in this window (partial history).", malformed_text)
        self.assertIn("routing: partial", malformed_text)
        self.assertNotIn("0/0", malformed_text)
        self.assert_cost_lines_have_no_unmeasured_claims(malformed_text, expect_cost_section=False)

    def test_recorded_cost_slash_cli_parity_and_top_level_schema_keys(self):
        clock = datetime.now(timezone.utc).replace(microsecond=0)
        receipt = build_routing_receipt({
            "selected": "skill-a",
            "source": "jev",
            "hosted_attempted": True,
            "request_count": 1,
            "total_usage": {"cost": 0.00012},
        })
        self.assertTrue(receipt_history.append_receipt_history(
            receipt, session_id="s1", turn_id="t1", now=clock, data_dir=self.data
        ))
        self.assertTrue(append_effort_record({
            "session_id": "s1",
            "turn_id": "t1",
            "mode": "auto",
            "cap": "high",
            "effort": "low",
            "jev_called": True,
            "jev_latency_ms": 15,
        }, now=clock, data_dir=self.data))

        controller = ReasoningEffortController(
            client_factory=lambda: self.fail("client factory must not run")
        )
        with (mock.patch("hermes_switchyard.client.DecisionClient.decide",
                         side_effect=AssertionError("provider called")),
              mock.patch("socket.socket.connect", side_effect=AssertionError("network called")),
              mock.patch("sqlite3.connect", side_effect=AssertionError("session store read")),
              mock.patch.object(hermes_switchyard, "_secret",
                                side_effect=AssertionError("secrets accessed"))):
            slash_json = json.loads(controller.handle_command("wow --days 7 --json"))
            slash_text = controller.handle_command("wow --days 7")
            code, cli_text = self.command("wow", "--days", "7", "--json")

        self.assertEqual(code, 0)
        cli_json = json.loads(cli_text)
        expected_top_keys = {
            "schema_version",
            "plugin_state",
            "window",
            "coverage",
            "sources",
            "metrics",
            "recorded_cost",
        }
        self.assertEqual(set(cli_json), expected_top_keys)
        self.assertEqual(set(slash_json), expected_top_keys)
        self.assertEqual(slash_json["recorded_cost"], cli_json["recorded_cost"])
        self.assertEqual(slash_json["recorded_cost"]["value"], 0.00012)
        self.assertEqual(slash_json["recorded_cost"]["uncosted_effort_jev_calls"], 1)
        self.assertEqual(slash_json["recorded_cost"]["uncosted_effort_jev_calls_status"], "observed")
        self.assert_cost_lines_have_no_unmeasured_claims(slash_text)

    def test_recorded_cost_excludes_failed_multi_request_partial_and_tracks_partial_metadata(self):
        from hermes_switchyard.automatic import _partial_accounting_metadata

        mixed = _partial_accounting_metadata([
            {"request_count": 1, "usage": {"cost": 0.01}},
            {"request_count": 1, "usage": {"total_tokens": 25}},
        ])
        self.assertEqual(mixed["request_count"], 2)
        self.assertIsNone(mixed["total_usage"]["cost"])

        missing_usage = _partial_accounting_metadata([
            {"request_count": 1, "usage": {"cost": 0.01}},
            {"request_count": 1, "latency_ms": 5.0},
        ])
        self.assertEqual(missing_usage["request_count"], 2)
        self.assertIsNone(missing_usage["total_usage"]["cost"])

        clock = datetime(2026, 9, 29, 17, 0, tzinfo=timezone.utc)
        (self.data / "effort-history.jsonl").write_text("", encoding="utf-8")
        failed = build_routing_receipt({
            "hosted_attempted": True,
            "request_count": 2,
            "hosted_error": "timeout",
            "total_usage": {"cost": 0.01},
        })
        self.assertTrue(receipt_history.append_receipt_history(
            failed, session_id="s1", turn_id="f1", now=clock, data_dir=self.data
        ))
        only_failed = wow.build_report(days=7, data_dir=self.data, now=clock)
        self.assertIsNone(only_failed["recorded_cost"]["value"])
        self.assertEqual(only_failed["recorded_cost"]["status"], "unknown")
        self.assertEqual(only_failed["recorded_cost"]["hosted_turns"], 1)
        self.assertEqual(only_failed["recorded_cost"]["costed_hosted_turns"], 0)
        self.assertEqual(only_failed["recorded_cost"]["unknown_cost_turns"], 1)

        completed = build_routing_receipt({
            "selected": "skill-a",
            "source": "jev",
            "hosted_attempted": True,
            "request_count": 1,
            "total_usage": {"cost": 0.002},
        })
        self.assertTrue(receipt_history.append_receipt_history(
            completed, session_id="s1", turn_id="c1", now=clock, data_dir=self.data
        ))
        paired = wow.build_report(days=7, data_dir=self.data, now=clock)
        self.assertEqual(paired["recorded_cost"]["value"], 0.002)
        self.assertEqual(paired["recorded_cost"]["status"], "partial")
        self.assertEqual(paired["recorded_cost"]["hosted_turns"], 2)
        self.assertEqual(paired["recorded_cost"]["costed_hosted_turns"], 1)
        self.assertEqual(paired["recorded_cost"]["unknown_cost_turns"], 1)

    def test_recorded_cost_overflowing_sum_reports_unknown_and_valid_json(self):
        clock = datetime(2026, 9, 29, 17, 0, tzinfo=timezone.utc)
        (self.data / "effort-history.jsonl").write_text("", encoding="utf-8")
        for turn in ("o1", "o2"):
            receipt = build_routing_receipt({
                "selected": "skill-a",
                "source": "jev",
                "hosted_attempted": True,
                "request_count": 1,
                "total_usage": {"cost": 1e308},
            })
            self.assertTrue(receipt_history.append_receipt_history(
                receipt, session_id="s1", turn_id=turn, now=clock, data_dir=self.data
            ))
        report = wow.build_report(days=7, data_dir=self.data, now=clock)
        self.assertIsNone(report["recorded_cost"]["value"])
        self.assertEqual(report["recorded_cost"]["status"], "unknown")
        encoded = json.dumps(report, sort_keys=True, allow_nan=False)
        self.assertIn('"value": null', encoded)
        text = wow.format_text(report)
        self.assertIn("Routing: out of range (2/2 hosted turns)", text)
        self.assert_cost_lines_have_no_unmeasured_claims(text)

    def test_recorded_cost_preserves_full_precision_beyond_eight_decimals_in_json(self):
        clock = datetime(2026, 9, 29, 17, 0, tzinfo=timezone.utc)
        (self.data / "effort-history.jsonl").write_text("", encoding="utf-8")
        for turn, cost in (("p1", 0.000123456789), ("p2", 0.000000000001)):
            receipt = build_routing_receipt({
                "selected": "skill-a",
                "source": "jev",
                "hosted_attempted": True,
                "request_count": 1,
                "total_usage": {"cost": cost},
            })
            self.assertTrue(receipt_history.append_receipt_history(
                receipt, session_id="s1", turn_id=turn, now=clock, data_dir=self.data
            ))
        report = wow.build_report(days=7, data_dir=self.data, now=clock)
        self.assertEqual(report["recorded_cost"]["value"], 0.00012345679)
        self.assertEqual(report["recorded_cost"]["status"], "observed")
        text = wow.format_text(report)
        self.assertIn("Routing: 0.000123 (2 costed)", text)
        self.assert_cost_lines_have_no_unmeasured_claims(text)

    def test_recorded_cost_effort_partial_and_malformed_empty_status(self):
        clock = datetime(2026, 9, 29, 17, 0, tzinfo=timezone.utc)
        (self.data / "receipt-history.jsonl").write_text("", encoding="utf-8")
        self.assertTrue(append_effort_record({
            "session_id": "s1",
            "turn_id": "e1",
            "mode": "auto",
            "cap": "high",
            "effort": "low",
            "jev_called": True,
            "jev_latency_ms": 20,
        }, now=clock, data_dir=self.data))
        with (self.data / "effort-history.jsonl").open("a", encoding="utf-8") as handle:
            handle.write('{"bad": true}\n')
        partial = wow.build_report(days=7, data_dir=self.data, now=clock)
        self.assertEqual(partial["recorded_cost"]["uncosted_effort_jev_calls"], 1)
        self.assertEqual(partial["recorded_cost"]["uncosted_effort_jev_calls_status"], "partial")
        partial_text = wow.format_text(partial)
        self.assertIn("Effort: 1 unpriced (partial)", partial_text)
        self.assert_cost_lines_have_no_unmeasured_claims(partial_text)

        (self.data / "effort-history.jsonl").write_text('{"bad": true}\n', encoding="utf-8")
        malformed = wow.build_report(days=7, data_dir=self.data, now=clock)
        self.assertIsNone(malformed["recorded_cost"]["uncosted_effort_jev_calls"])
        self.assertEqual(malformed["recorded_cost"]["uncosted_effort_jev_calls_status"], "unknown")
        malformed_text = wow.format_text(malformed)
        self.assertIn("effort: partial", malformed_text)
        self.assertIn("No valid records in this window (partial history).", malformed_text)
        self.assert_cost_lines_have_no_unmeasured_claims(malformed_text, expect_cost_section=False)

    def test_local_150_char_turn_id_counts_below_cap_turns_and_rejects_over_256(self):
        clock = datetime(2026, 9, 29, 17, 0, tzinfo=timezone.utc)
        (self.data / "receipt-history.jsonl").write_text("", encoding="utf-8")
        local_session = "local-" + "a" * 64
        turn_150 = f"{local_session}:{local_session}:01234567"
        built = build_effort_record({
            "session_id": local_session,
            "turn_id": turn_150,
            "mode": "auto",
            "cap": "high",
            "effort": "low",
            "jev_called": True,
            "jev_latency_ms": 20,
        }, now=clock)
        self.assertEqual(built["session_id"], local_session)
        self.assertEqual(built["turn_id"], turn_150)
        self.assertTrue(append_effort_record({
            "session_id": local_session,
            "turn_id": turn_150,
            "mode": "auto",
            "cap": "high",
            "effort": "low",
            "jev_called": True,
            "jev_latency_ms": 20,
        }, now=clock, data_dir=self.data))
        report = wow.build_report(days=7, data_dir=self.data, now=clock)
        self.assertEqual(report["sources"]["effort"]["state"], "available")
        self.assertEqual(report["metrics"]["below_cap_turns"], {"count": 1, "n": 1, "status": "observed"})

        overlong = dict(built, turn_id="t" * 257)
        with (self.data / "effort-history.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(overlong) + "\n")
        partial = wow.build_report(days=7, data_dir=self.data, now=clock)
        self.assertEqual(partial["sources"]["effort"]["state"], "partial")
        self.assertEqual(partial["metrics"]["below_cap_turns"], {"count": 1, "n": 1, "status": "partial"})

    def test_wow_reports_staged_skill_hits_and_projection_omitted_bytes(self):
        from hermes_switchyard import predictive_projection as pp

        clock = datetime(2026, 9, 29, 17, 0, tzinfo=timezone.utc)
        (self.data / "effort-history.jsonl").write_text("", encoding="utf-8")
        r_hit = build_routing_receipt({"selected": "docker-management", "source": "predictive_stage_hit"})
        r_hit["staging"] = {"mode": "zero_rtt", "reason": "zero_rtt_hit", "narrowed_count": 1}
        r_short = build_routing_receipt({"selected": "docker-management", "source": "jev", "hosted_attempted": True, "request_count": 1})
        r_short["staging"] = {"mode": "shortlist", "reason": "shortlist_hit", "narrowed_count": 8}
        r_pivot = build_routing_receipt({"selected": "postgres-queries", "source": "jev", "hosted_attempted": True, "request_count": 1})
        r_pivot["staging"] = {"mode": "fallback", "reason": "pivot_fallback", "narrowed_count": 0}
        r_refetched = dict(
            r_hit, advisory_only=False, consumer_status="loaded", loaded_skill="docker-management",
            loaded_source="local", skill_load_verified=True,
            model_skill_views=["docker-management"], skill_refetched=True,
        )
        r_abstained = build_routing_receipt({"hosted_attempted": True, "request_count": 1})
        r_abstained["staging"] = r_short["staging"]
        r_abstained["model_skill_views"] = []
        r_unobserved = build_routing_receipt({"hosted_attempted": True, "request_count": 1})
        r_unobserved["staging"] = r_short["staging"]
        r_miss = dict(r_abstained, model_skill_views=["postgres-queries"])
        r_fallback = dict(r_short, staging={"mode": "fallback", "reason": "shortlist_miss_fallback", "narrowed_count": 0})
        for turn, rec in enumerate((r_hit, r_short, r_pivot, r_refetched, r_abstained, r_unobserved, r_miss, r_fallback), 1):
            self.assertTrue(receipt_history.append_receipt_history(
                rec, session_id="s1", turn_id=f"t{turn}", now=clock, data_dir=self.data
            ))
        for rec in (
            pp.build_projection_record(
                tool_name="web_search", schema_version="search_results_v1", outcome="projected",
                raw_bytes=12000, saved_bytes=4200, omitted_groups=["tail_snippets"],
                session_id="s1", turn_id="t1", now=clock,
            ),
            pp.build_projection_record(
                tool_name="web_search", schema_version="search_results_v1", outcome="policy_retain",
                raw_bytes=8000, saved_bytes=0, session_id="s1", turn_id="t2", now=clock,
            ),
            pp.build_projection_record(
                tool_name="web_search", schema_version="search_results_v1", outcome="projected",
                raw_bytes=9000, saved_bytes=3000, omitted_groups=["tail_snippets"],
                session_id="s1", turn_id="old", now=clock - timedelta(days=10),
            ),
        ):
            self.assertTrue(pp.append_projection_record(rec, data_dir=self.data))

        report = wow.build_report(days=7, data_dir=self.data, now=clock)
        self.assertEqual(report["sources"]["projection"]["state"], "available")
        self.assertEqual(report["metrics"]["staged_skill_hits"], {"count": 3, "n": 8, "status": "observed"})
        stats = receipt_history.compute_stats(receipt_history.read_history(data_dir=self.data))
        self.assertEqual(stats["staging"]["zero_rtt_hits"], 1)
        self.assertEqual(stats["staging"]["shortlist_hits"], 2)
        self.assertEqual(stats["staging"]["by_mode"], {"zero_rtt": 2, "shortlist": 4, "fallback": 2})
        self.assertEqual(report["metrics"]["projection_hits"], {"count": 1, "n": 2, "status": "observed"})
        self.assertEqual(report["metrics"]["projection_errors"], {"count": 0, "n": 2, "status": "observed"})
        self.assertEqual(report["metrics"]["projection_omitted_bytes"], {"count": 4200, "n": 2, "status": "observed"})
        text = wow.format_text(report)
        self.assertIn("Staged hits: 3/8 (37.5%)", text)
        self.assertIn("Field projection: 1/2 projected, 4,200 local bytes omitted", text)
        self.assertIn("Trimmed 1 of 2 tool results, leaving 4.1 KiB out of context.", text)
        self.assertNotIn("tools: unavailable", text)
        self.assert_cost_lines_have_no_unmeasured_claims(text)

    def test_projection_errors_count_worker_errors_in_the_reporting_window(self):
        from hermes_switchyard import predictive_projection as pp

        clock = datetime(2026, 9, 29, 17, 0, tzinfo=timezone.utc)
        # Simulate a projection writer and reader that accept the new outcome.
        with mock.patch.object(pp, "PROJECTION_OUTCOMES", pp.PROJECTION_OUTCOMES | {"miss_error"}):
            for outcome, stamp in (
                ("miss_error", clock - timedelta(days=8)),
                ("miss_error", clock),
                ("miss_not_ready", clock),
            ):
                record = pp.build_projection_record(
                    tool_name="web_search", schema_version="search_results_v1",
                    outcome=outcome, raw_bytes=8000, now=stamp,
                )
                self.assertTrue(pp.append_projection_record(record, data_dir=self.data))
            report = wow.build_report(days=7, data_dir=self.data, now=clock)

        self.assertEqual(report["metrics"]["projection_errors"], {"count": 1, "n": 2, "status": "observed"})
        proj_text = wow.format_text(report)
        self.assertIn("No trimmed tool results recorded in this window.", proj_text)
        self.assertNotIn("skill preloads", proj_text)
        self.assertNotIn("below-cap effort", proj_text)
        self.assertIn("Field projection: 0/2 projected, 1 error", proj_text)
        self.assertIn("Attention: 1 projection error", proj_text)

    def test_wow_reports_explicit_tool_jev_cost_and_uncosted_counts(self):
        from hermes_switchyard import tool_history

        clock = datetime(2026, 9, 29, 17, 0, tzinfo=timezone.utc)
        (self.data / "receipt-history.jsonl").write_text("", encoding="utf-8")
        (self.data / "effort-history.jsonl").write_text("", encoding="utf-8")
        for rec in (
            tool_history.build_tool_record(
                tool_name="jev_assess", provider="openrouter", status="ok",
                request_count=1, latency_ms=204.6, cost=0.000017, total_tokens=112, now=clock,
            ),
            tool_history.build_tool_record(
                tool_name="jev_skill_select", provider="openrouter", status="ok",
                request_count=1, latency_ms=311.7, cost=0.000026, total_tokens=140, now=clock,
            ),
            tool_history.build_tool_record(
                tool_name="jev_model_route", provider="typesafe", status="ok",
                request_count=2, latency_ms=150.0, cost=None, total_tokens=90, now=clock,
            ),
        ):
            self.assertTrue(tool_history.append_tool_record(rec, data_dir=self.data))

        report = wow.build_report(days=7, data_dir=self.data, now=clock)
        self.assertEqual(report["sources"]["tools"]["state"], "available")
        self.assertEqual(
            report["metrics"]["explicit_tool_median_latency_ms"],
            {"value": 258.15, "n": 2, "status": "observed"},
        )
        rc = report["recorded_cost"]
        self.assertAlmostEqual(rc["explicit_tool_jev_cost"], 0.000043, places=9)
        self.assertEqual(rc["costed_explicit_tool_calls"], 2)
        self.assertEqual(rc["incomplete_explicit_tool_calls"], 0)
        self.assertEqual(rc["uncosted_explicit_tool_calls"], 1)
        self.assertEqual(rc["uncosted_explicit_tool_calls_status"], "observed")
        text = wow.format_text(report)
        self.assertIn("Explicit Jev tools: 258.15 ms (n=2)", text)
        self.assertIn("Tools: 0.000043 (2 costed, 1 unpriced)", text)
        self.assertIn("Provider-reported tool cost: 0.000043 across 2 calls.", text)
        self.assert_cost_lines_have_no_unmeasured_claims(text)

        # Partial-accounting error records preserve known spend and flag incomplete calls separately.
        self.assertTrue(
            tool_history.append_tool_record(
                tool_history.build_tool_record(
                    tool_name="jev_skill_select_many",
                    provider="openrouter",
                    status="error",
                    request_count=2,
                    latency_ms=260.0,
                    cost=0.00004,
                    cost_incomplete=True,
                    total_tokens=200,
                    now=clock,
                ),
                data_dir=self.data,
            )
        )
        report_partial = wow.build_report(days=7, data_dir=self.data, now=clock)
        rc2 = report_partial["recorded_cost"]
        self.assertAlmostEqual(rc2["explicit_tool_jev_cost"], 0.000083, places=9)
        self.assertEqual(rc2["costed_explicit_tool_calls"], 2)
        self.assertEqual(rc2["incomplete_explicit_tool_calls"], 1)
        self.assertEqual(rc2["uncosted_explicit_tool_calls"], 2)
        self.assertEqual(rc2["uncosted_explicit_tool_calls_status"], "partial")
        text2 = wow.format_text(report_partial)
        self.assertIn("Tools: 0.000083 (2 costed + 1 incomplete, 1 unpriced (partial))", text2)
        self.assertIn("Incomplete tool calls: 1 (known subtotals included)", text2)
        self.assert_cost_lines_have_no_unmeasured_claims(text2)

        # A failed first request has no known subtotal; it is still an incomplete call.
        self.assertTrue(
            tool_history.append_tool_record(
                tool_history.build_tool_record(
                    tool_name="jev_assess",
                    provider="openrouter",
                    status="error",
                    request_count=0,
                    latency_ms=40.0,
                    cost=None,
                    cost_incomplete=True,
                    now=clock,
                ),
                data_dir=self.data,
            )
        )
        report_unknown = wow.build_report(days=7, data_dir=self.data, now=clock)
        rc3 = report_unknown["recorded_cost"]
        self.assertAlmostEqual(rc3["explicit_tool_jev_cost"], 0.000083, places=9)
        self.assertEqual(rc3["costed_explicit_tool_calls"], 2)
        self.assertEqual(rc3["incomplete_explicit_tool_calls"], 2)
        self.assertEqual(rc3["uncosted_explicit_tool_calls"], 3)
        self.assertEqual(rc3["uncosted_explicit_tool_calls_status"], "partial")
        ledger = tool_history.tool_stats(data_dir=self.data, now=clock)
        self.assertEqual(ledger["costed_calls"], rc3["costed_explicit_tool_calls"])
        self.assertEqual(ledger["incomplete_cost_calls"], rc3["incomplete_explicit_tool_calls"])
        self.assertEqual(ledger["uncosted_calls"], rc3["uncosted_explicit_tool_calls"])
        self.assertAlmostEqual(ledger["total_cost"], rc3["explicit_tool_jev_cost"], places=9)
        text3 = wow.format_text(report_unknown)
        self.assertIn("Tools: 0.000083 (2 costed + 2 incomplete, 1 unpriced (partial))", text3)
        self.assertIn("Incomplete tool calls: 2 (known subtotals included)", text3)
        self.assert_cost_lines_have_no_unmeasured_claims(text3)

    def test_wow_unknown_cost_explicit_tool_calls_alone_show_no_recorded_tool_cost(self):
        from hermes_switchyard import tool_history

        clock = datetime(2026, 9, 29, 17, 0, tzinfo=timezone.utc)
        (self.data / "receipt-history.jsonl").write_text("", encoding="utf-8")
        (self.data / "effort-history.jsonl").write_text("", encoding="utf-8")
        self.assertTrue(
            tool_history.append_tool_record(
                tool_history.build_tool_record(
                    tool_name="jev_model_route_approved",
                    provider="typesafe",
                    status="ok",
                    request_count=0,
                    latency_ms=25.0,
                    cost=None,
                    cost_incomplete=True,
                    now=clock,
                ),
                data_dir=self.data,
            )
        )
        rc = wow.build_report(days=7, data_dir=self.data, now=clock)["recorded_cost"]
        self.assertIsNone(rc["explicit_tool_jev_cost"])
        self.assertEqual(rc["costed_explicit_tool_calls"], 0)
        self.assertEqual(rc["incomplete_explicit_tool_calls"], 1)
        self.assertEqual(rc["uncosted_explicit_tool_calls"], 1)
        self.assertEqual(rc["uncosted_explicit_tool_calls_status"], "partial")
        text = wow.format_text(wow.build_report(days=7, data_dir=self.data, now=clock))
        self.assertNotIn("Provider-reported tool cost", text)
        self.assertIn("Tools: 1 incomplete unpriced (partial)", text)
        self.assert_cost_lines_have_no_unmeasured_claims(text)

    def _build_synthetic_partial_profile_report(self):
        clock = datetime(2026, 9, 29, 17, 0, tzinfo=timezone.utc)
        return {
            "schema_version": 1,
            "plugin_state": "registered_here",
            "window": {
                "days": 7,
                "from": receipt_history.format_timestamp(clock - timedelta(days=7)),
                "to": receipt_history.format_timestamp(clock),
            },
            "coverage": wow.COVERAGE,
            "sources": {
                "routing": {
                    "state": "partial",
                    "first_recorded_at": "2026-09-27T14:00:00Z",
                    "last_recorded_at": "2026-09-29T17:00:00Z",
                    "abstention_gate_reasons": {"needs_skill_below_threshold": 412},
                },
                "effort": {
                    "state": "available",
                    "first_recorded_at": "2026-09-25T10:00:00Z",
                    "last_recorded_at": "2026-09-28T18:00:00Z",
                    "truncated": False,
                    "adapter_here": "unknown",
                },
                "projection": {
                    "state": "partial",
                    "first_recorded_at": "2026-09-26T09:00:00Z",
                    "last_recorded_at": "2026-09-29T17:00:00Z",
                },
                "tools": {
                    "state": "unavailable",
                    "first_recorded_at": None,
                    "last_recorded_at": None,
                },
                "compaction": {
                    "state": "available",
                    "first_recorded_at": "2026-09-26T12:00:00Z",
                    "last_recorded_at": "2026-09-28T22:00:00Z",
                    "by_error_detail": {"unknown": 19},
                    "by_payload_mode": {"unknown": {"attempts": 428, "failures": 19}},
                },
            },
            "metrics": {
                "compaction_scoring_failures": {"count": 19, "n": 428, "status": "observed"},
                "compaction_preflight_errors": {"count": 0, "n": 428, "status": "observed"},
                "compaction_batches_dropped": {"count": 0, "n": 428, "status": "observed"},
                "extractive_compactions": {"count": 0, "n": 428, "status": "observed"},
                "fallback_compactions": {"count": 0, "n": 428, "status": "observed"},
                "observed_turns": {"count": 500, "n": 500, "status": "partial"},
                "skills_selected": {"count": 20, "n": 500, "status": "partial"},
                "skills_loaded": {"count": 20, "n": 500, "status": "partial"},
                "skills_deferred": {"count": 0, "n": 20, "status": "partial"},
                "skill_load_failures": {"count": 0, "n": 20, "status": "partial"},
                "skills_setup_needed": {"count": 0, "n": 20, "status": "partial"},
                "hosted_attempts": {"count": 449, "n": 500, "status": "partial"},
                "hosted_successes": {"count": 449, "n": 449, "status": "partial"},
                "hosted_abstentions_then_loaded": {"count": None, "n": 0, "status": "unknown"},
                "loads_outside_shortlist": {"count": None, "n": 0, "status": "unknown"},
                "staged_skill_hits": {"count": None, "n": 0, "status": "unknown"},
                "below_cap_turns": {"count": 5, "n": 22, "status": "observed"},
                "skills_refetched": {"count": 0, "n": 20, "status": "partial"},
                "light_turn_bypasses": {"count": 4, "n": 500, "status": "partial"},
                "hosted_failures": {"count": 0, "n": 500, "status": "partial"},
                "hosted_abstentions": {"count": 412, "n": 500, "status": "partial"},
                "projection_hits": {"count": 44, "n": 527, "status": "partial"},
                "projection_errors": {"count": 0, "n": 527, "status": "partial"},
                "projection_omitted_bytes": {"count": 145637, "n": 527, "status": "partial"},
                "jev_calls": {"count": 449, "n": 522, "status": "partial"},
                "median_latency_ms": {"value": 182.5, "n": 430, "status": "partial"},
                "explicit_tool_median_latency_ms": {"value": None, "n": 0, "status": "unknown"},
                "costed_explicit_tool_median_latency_ms": {"value": None, "n": 0, "status": "unknown"},
            },
            "recorded_cost": {
                "value": 0.085475,
                "status": "partial",
                "n": 500,
                "hosted_turns": 449,
                "costed_hosted_turns": 434,
                "unknown_cost_turns": 15,
                "uncosted_effort_jev_calls": 0,
                "uncosted_effort_jev_calls_status": "observed",
                "effort_jev_cost": 0.0,
                "costed_effort_jev_calls": 0,
                "explicit_tool_jev_cost": None,
                "costed_explicit_tool_calls": None,
                "incomplete_explicit_tool_calls": None,
                "uncosted_explicit_tool_calls": None,
                "uncosted_explicit_tool_calls_status": "unknown",
                "scope": "automatic_skill_routing_receipts",
                "unit": "provider_reported",
            },
        }

    def test_benefit_first_summary_omits_unknowns_and_leads_with_measured_work(self):
        from hermes_switchyard.receipt_output import Display

        report = self._build_synthetic_partial_profile_report()
        for label, rendered in (
            ("dashboard", wow.format_text(report, display=Display())),
            ("plain", wow.format_text(report)),
        ):
            with self.subTest(mode=label):
                flat = self._unwrap_text(rendered)
                self.assertIn("Activity", rendered)
                self.assertIn("7 days requested", flat)
                self.assertIn("partial local history", flat)
                # Single time window in header (do not repeat 7d alongside 7 days).
                self.assertNotIn("Last 7 days", rendered)
                self.assertIn("Preloaded skills on 20 of 500 turns. No repeat fetches recorded.", flat)
                self.assertIn("Trimmed 44 of 527 tool results, leaving 142 KiB out of context.", flat)
                self.assertIn("Reasoning effort was below the cap on 5 of 22 turns.", flat)
                self.assertIn("Skipped hosted routing on 4 light turns.", flat)
                self.assertIn("Provider-reported routing cost: 0.085475 across 434 of 449 hosted turns.", flat)
                self.assertIn("15 unpriced", rendered)
                self.assertIn("19/428", rendered)
                self.assertIn("412/449", rendered)
                # Benefit-first ordering: measured preloads/trims appear before compaction failures.
                self.assertLess(
                    flat.index("Preloaded skills on 20 of 500 turns."),
                    flat.index("Compaction"),
                )
                # Omit unknown placeholders, Mode unrecorded, missing tools, and negative footer.
                for omitted in (
                    "unknown 19",
                    "Mode unrecorded",
                    "Explicit Jev tools",
                    "Fully costed Jev tools",
                    "Total spend, token savings and task quality remain unknown",
                    "Tools       unavailable",
                    "Later model loads on observed abstentions",
                    "Outside a fully recorded shortlist",
                    "Adaptive effort here",
                    "What I did for you",
                    "What Switchyard did for you",
                ):
                    self.assertNotIn(omitted, rendered)
                self.assert_cost_lines_have_no_unmeasured_claims(rendered)
                self.assert_no_orphan_or_placeholder_sections(rendered, is_dashboard=(label == "dashboard"))
                if label == "plain":
                    self.assertTrue(rendered.isascii())
                else:
                    self.assertLessEqual(max(map(len, rendered.splitlines())), 56)

    def test_refetch_zero_distinguishes_all_measured_subset_measured_and_unknown(self):
        from hermes_switchyard.receipt_output import Display

        clock = datetime(2026, 9, 29, 17, 0, tzinfo=timezone.utc)
        receipt = build_routing_receipt({"selected": "skill-a", "source": "local"})
        receipt.update(
            consumer_status="loaded",
            loaded_skill="skill-a",
            loaded_source="local",
            skill_load_verified=True,
        )
        # 1) Unobserved refetch (n=0): omit repeat-fetch statement completely.
        self.assertTrue(receipt_history.append_receipt_history(
            receipt, session_id="s1", turn_id="t1", now=clock, data_dir=self.data
        ))
        unobserved = wow.build_report(days=7, data_dir=self.data, now=clock)
        self.assertEqual(unobserved["metrics"]["skills_refetched"], {"count": None, "n": 0, "status": "unknown"})
        for is_dash, text in ((False, wow.format_text(unobserved)), (True, wow.format_text(unobserved, display=Display()))):
            flat = self._unwrap_text(text)
            self.assertIn("Preloaded a skill on 1 of 1 turn.", flat)
            self.assertNotIn("repeat fetch", flat.lower())
            self.assertNotIn("Re-fetched", text)
            self.assert_no_orphan_or_placeholder_sections(text, is_dashboard=is_dash)

        # 2) Subset measured (1 of 2 verified preloads observed with 0 refetches):
        # never emit a misleading blanket "No repeat fetches recorded."
        receipt_observed = dict(receipt, model_skill_views=[], skill_refetched=False)
        self.assertTrue(receipt_history.append_receipt_history(
            receipt_observed, session_id="s1", turn_id="t2", now=clock, data_dir=self.data
        ))
        subset = wow.build_report(days=7, data_dir=self.data, now=clock)
        self.assertEqual(subset["metrics"]["skills_loaded"]["count"], 2)
        self.assertEqual(subset["metrics"]["skills_refetched"], {"count": 0, "n": 1, "status": "observed"})
        for is_dash, text in ((False, wow.format_text(subset)), (True, wow.format_text(subset, display=Display()))):
            flat = self._unwrap_text(text)
            self.assertIn("Preloaded skills on 2 of 2 turns (0 repeat fetches across 1 measured).", flat)
            self.assertNotIn("No repeat fetches recorded", flat)
            self.assert_no_orphan_or_placeholder_sections(text, is_dashboard=is_dash)

        # 3) All measured (1 of 1 verified preload observed with 0 refetches):
        # blanket "No repeat fetches recorded." is supported.
        (self.data / "receipt-history.jsonl").write_text("", encoding="utf-8")
        self.assertTrue(receipt_history.append_receipt_history(
            receipt_observed, session_id="s1", turn_id="t3", now=clock, data_dir=self.data
        ))
        all_measured = wow.build_report(days=7, data_dir=self.data, now=clock)
        self.assertEqual(all_measured["metrics"]["skills_refetched"], {"count": 0, "n": 1, "status": "observed"})
        for is_dash, text in ((False, wow.format_text(all_measured)), (True, wow.format_text(all_measured, display=Display()))):
            flat = self._unwrap_text(text)
            self.assertIn("Preloaded a skill on 1 of 1 turn. No repeat fetches recorded.", flat)
            self.assert_no_orphan_or_placeholder_sections(text, is_dashboard=is_dash)

    def test_error_only_and_abstention_only_invent_no_wins_and_surface_real_failures(self):
        from hermes_switchyard.receipt_output import Display

        clock = datetime(2026, 9, 29, 17, 0, tzinfo=timezone.utc)
        path = self.data / clc.COMPACTION_HISTORY_FILENAME
        for event, fields in (
            ("batch_error", dict(jev_calls=1, jev_errors=1, payload_mode="excerpts",
                                 hosted_error_detail="http_403_policy")),
            ("batch_error", dict(jev_calls=1, jev_errors=1)),  # unknown error detail & mode
        ):
            record = clc.build_compaction_record(event, now=clock, **fields)
            self.assertTrue(clc.append_compaction_record(record, path=path))
        report = wow.build_report(days=7, data_dir=self.data, now=clock)
        # JSON keeps unknown buckets intact.
        self.assertEqual(report["sources"]["compaction"]["by_error_detail"], {"http_403_policy": 1, "unknown": 1})
        self.assertIn("unknown", report["sources"]["compaction"]["by_payload_mode"])
        for is_dash, text in ((False, wow.format_text(report)), (True, wow.format_text(report, display=Display()))):
            flat = self._unwrap_text(text)
            # Compaction alone has data: do not state zeros for unavailable routing/projection/effort.
            self.assertNotIn("skill preloads", flat.lower())
            self.assertNotIn("trimmed tool results", flat.lower())
            self.assertNotIn("below-cap effort", flat.lower())
            self.assertIn("2/2 compaction scoring failures", flat)
            self.assertIn("http_403_policy", text)
            self.assertNotIn("unknown 1", text)
            self.assertNotIn("Mode unrecorded", text)
            self.assertNotIn("Preloaded", text)
            self.assertNotIn("Trimmed", text)
            self.assert_no_orphan_or_placeholder_sections(text, is_dashboard=is_dash)

        # Routing-only abstention case states zero only for observed routing, not unavailable sources.
        path.unlink()
        for idx in range(3):
            abstained = build_routing_receipt({"hosted_attempted": True, "request_count": 1})
            self.assertTrue(receipt_history.append_receipt_history(
                abstained, session_id="s1", turn_id=f"a{idx}", now=clock, data_dir=self.data
            ))
        abstention_report = wow.build_report(days=7, data_dir=self.data, now=clock)
        for is_dash, text in (
            (False, wow.format_text(abstention_report)),
            (True, wow.format_text(abstention_report, display=Display())),
        ):
            flat = self._unwrap_text(text)
            self.assertIn("No skill preloads recorded in this window.", flat)
            self.assertNotIn("trimmed tool results", flat.lower())
            self.assertNotIn("below-cap effort", flat.lower())
            self.assertNotIn("Preloaded", text)
            self.assert_no_orphan_or_placeholder_sections(text, is_dashboard=is_dash)

    def test_empty_and_all_missing_states_give_safe_next_action_without_placeholders(self):
        from hermes_switchyard.receipt_output import Display

        clock = datetime(2026, 9, 29, 17, 0, tzinfo=timezone.utc)
        # All sources missing -> fresh profile guidance, no placeholder rows or orphan headings.
        missing = wow.build_report(days=7, data_dir=self.data, now=clock, effort_adapter="disabled")
        for is_dash, text in ((False, wow.format_text(missing)), (True, wow.format_text(missing, display=Display()))):
            self.assertIn("No local Switchyard history found yet.", text)
            self.assertIn("hermes switchyard status", text)
            self.assertNotIn("unknown", text.lower())
            self.assertNotIn("unavailable", text.lower())
            self.assertNotIn("├─ ", text)
            self.assert_no_orphan_or_placeholder_sections(text, is_dashboard=is_dash)

        # Available empty files -> window guidance, no fake wins, placeholders, or orphan headings.
        (self.data / "receipt-history.jsonl").write_text("", encoding="utf-8")
        (self.data / "effort-history.jsonl").write_text("", encoding="utf-8")
        empty = wow.build_report(days=7, data_dir=self.data, now=clock)
        for is_dash, text in ((False, wow.format_text(empty)), (True, wow.format_text(empty, display=Display()))):
            self.assertIn("No recorded activity in this window.", text)
            self.assertIn("--days 30", text)
            self.assertIn("hermes switchyard status", text)
            self.assertNotIn("unknown", text.lower())
            self.assertNotIn("unavailable", text.lower())
            self.assertNotIn("├─ ", text)
            self.assert_no_orphan_or_placeholder_sections(text, is_dashboard=is_dash)

        # Sparse partial-only malformed history -> no orphan metric sections, shows partial source.
        (self.data / "receipt-history.jsonl").write_text('{"bad": true}\n', encoding="utf-8")
        sparse_partial = wow.build_report(days=7, data_dir=self.data, now=clock)
        for is_dash, text in (
            (False, wow.format_text(sparse_partial)),
            (True, wow.format_text(sparse_partial, display=Display())),
        ):
            self.assertIn("partial local history", text)
            self.assertIn("No valid records in this window (partial history).", text)
            self.assertIn("hermes switchyard status", text)
            self.assertNotIn("Skill routing", text)
            self.assertNotIn("Projection and effort", text)
            self.assertNotIn("Compaction", text)
            self.assertNotIn("Elapsed time", text)
            self.assertNotIn("Recorded Jev cost", text)
            self.assert_no_orphan_or_placeholder_sections(text, is_dashboard=is_dash)

    def test_json_schema_and_unknowns_remain_stable_for_mixed_and_missing_profiles(self):
        clock = datetime(2026, 9, 29, 17, 0, tzinfo=timezone.utc)
        missing = wow.build_report(days=7, data_dir=self.data, now=clock)
        self.assertEqual(missing["schema_version"], 1)
        self.assertEqual(
            set(missing),
            {"schema_version", "plugin_state", "window", "coverage", "sources", "metrics", "recorded_cost"},
        )
        self.assertEqual(set(missing["sources"]), {"routing", "effort", "projection", "tools", "compaction"})
        for source in missing["sources"].values():
            self.assertEqual(source["state"], "unavailable")
        self.assertIsNone(missing["recorded_cost"]["value"])
        self.assertEqual(missing["recorded_cost"]["status"], "unknown")
        self.assertIsNone(missing["metrics"]["skills_refetched"]["count"])
        self.assertEqual(missing["metrics"]["skills_refetched"]["status"], "unknown")
        encoded = json.dumps(missing, sort_keys=True, allow_nan=False)
        self.assertEqual(json.loads(encoded), missing)


if __name__ == "__main__":
    unittest.main()
