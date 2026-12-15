"""Synthetic terminal transcripts. No live providers, profile or terminal required."""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import hermes_switchyard as plugin
from hermes_switchyard import cache_locked_compaction as compaction
from hermes_switchyard import receipt_history, wow
from hermes_switchyard.automatic import build_routing_receipt

ANSI = re.compile(r"\x1b\[[0-9;]+m")


class Terminal(io.StringIO):
    encoding = "utf-8"

    def isatty(self):
        return True


class PresentationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.enterContext(patch.object(wow, "_profile_data_dir", return_value=self.root))
        self.enterContext(patch.dict(os.environ, {"TERM": "xterm-256color", "COLUMNS": "80"}))
        os.environ.pop("NO_COLOR", None)

    def command(self, *args, stream=None):
        parser = argparse.ArgumentParser()
        plugin._setup_cli(parser)
        output = stream or Terminal()
        with redirect_stdout(output):
            self.assertEqual(plugin._cli_handler(parser.parse_args(args)), 0)
        return output.getvalue()

    def test_dashboard_distinguishes_missing_empty_and_failed_and_never_styles_json(self):
        empty_dashboard = self.command("wow")
        self.assertIn("No local Switchyard history found yet.", empty_dashboard)
        self.assertIn("hermes switchyard status", empty_dashboard)
        self.assertNotIn("unavailable", empty_dashboard.lower())
        self.assertNotIn("unknown", empty_dashboard.lower())
        self.assertNotIn("├─ ", empty_dashboard)
        path = self.root / compaction.COMPACTION_HISTORY_FILENAME
        path.touch()
        empty = self.command("wow")
        self.assertIn("No recorded activity in this window.", empty)
        self.assertNotIn("0/0", empty)
        self.assertNotIn("├─ ", empty)
        for event in ("batch_error", "batch_scored"):
            error = event == "batch_error"
            record = compaction.build_compaction_record(
                event, jev_calls=1, jev_errors=int(error), payload_mode="metadata_only",
                hosted_error_detail="timeout" if error else None,
            )
            self.assertTrue(compaction.append_compaction_record(record, path=path))
        rendered = self.command("wow")
        self.assertIn("\x1b[", rendered)
        self.assertIn("█", rendered)
        self.assertIn("50.0%", rendered)
        self.assertIn("timeout", rendered)
        self.assertEqual(json.loads(self.command("wow", "--json"))["metrics"]["compaction_scoring_failures"]["n"], 2)
        self.assertNotIn("\x1b", self.command("wow", stream=io.StringIO()))
        slash = wow.handle_slash("wow")
        self.assertIn("50.0%", slash)
        self.assertNotIn("\x1b", slash)
        self.assertEqual(json.loads(wow.handle_slash("wow --json"))["metrics"]["compaction_scoring_failures"]["count"], 1)
        os.environ["NO_COLOR"] = "1"
        self.assertEqual(ANSI.sub("", rendered), self.command("wow"))
        os.environ["TERM"] = "dumb"
        self.assertEqual(self.command("wow"), self.command("wow", stream=io.StringIO()))

    def test_narrow_dashboard_preserves_counts_without_overflow_or_skill_names(self):
        for i in range(3):
            receipt = build_routing_receipt({"selected": "private-skill", "source": "local"})
            receipt.update(consumer_status="setup_needed", skill_load_verified=False,
                           loaded_skill=None, loaded_source=None)
            self.assertTrue(receipt_history.append_receipt_history(
                receipt, data_dir=self.root, session_id="s1", turn_id=f"t{i}"))
        for width in (36, 52, 80):
            with self.subTest(width=width):
                os.environ["COLUMNS"] = str(width)
                text = ANSI.sub("", self.command("wow"))
                self.assertLessEqual(max(map(len, text.splitlines())), width)
                self.assertIn("0/3", text)
                self.assertIn("Setup needed 3", text)
                self.assertNotIn("private-skill", text)

    def test_human_reports_share_a_heading_while_default_data_is_parseable(self):
        scan = dict(coverage_complete=True, findings=[], skipped=[], files=[], bytes_read=0)
        with (patch.object(plugin.receipt_state, "_plugin_data_dir", return_value=self.root),
              patch("hermes_switchyard.catalog_scan.scan_catalog", return_value=scan)):
            for args in (("stats",), ("scan-catalog", str(self.root))):
                self.assertIsInstance(json.loads(self.command(*args)), dict)
                human = self.command(*args, "--human")
                self.assertIn("Switchyard", human)
                self.assertIn("\x1b[", human)
        with patch.object(plugin.receipt_state, "read_latest_receipt", return_value=build_routing_receipt(
            {"selected": "example", "source": "local"}
        )):
            self.assertIn("Switchyard", self.command("receipt", "--human"))
            self.assertEqual(json.loads(self.command("receipt"))["selected"], "example")
        self.assertIn("\x1b[", self.command("guide"))
        self.assertNotIn("\x1b", self.command("guide", stream=io.StringIO()))

    def test_human_test_is_explicit_and_never_echoes_the_provider_response(self):
        client = Mock()
        client.decide.return_value = {"model": "fixture-model", "request_id": "fixture-private", "latency_ms": 42}
        options = ("test", "--live", "--public-or-sanitized-data-ack", "--provider", "typesafe")
        with (patch.object(plugin, "_secret", return_value="synthetic"),
              patch.object(plugin, "DecisionClient", return_value=client)):
            human = self.command(*options, "--human")
            self.assertIn("42 ms", human)
            self.assertNotIn("fixture-private", human)
            self.assertEqual(json.loads(self.command(*options))["request_id"], "fixture-private")
        self.assertEqual(client.close.call_count, 2)

    def test_non_unicode_terminal_and_narrow_reports(self):
        from hermes_switchyard.receipt_output import Display

        class LegacyTerminal(Terminal):
            encoding = "ascii"

        self.assertNotIn("\x1b", self.command("wow", stream=LegacyTerminal()))
        text = Display(40).lines("Warning: fixture-\x1b[91mvalue")
        self.assertNotIn("\x1b", text)
        self.assertIn("Warning", text)
