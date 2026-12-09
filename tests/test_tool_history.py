"""Offline tests for explicit jev_* tool history and CWD-shadow status warnings."""

from __future__ import annotations

import argparse
import io
import json
import os
import stat
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import hermes_switchyard
from hermes_switchyard import receipt_state, tool_history
from test_support import HermesHomeTestCase


class ToolHistoryUnitTests(HermesHomeTestCase):
    def setUp(self):
        super().setUp()
        scratch = tempfile.TemporaryDirectory(prefix="switchyard-tool-hist-")
        self.addCleanup(scratch.cleanup)
        self.data = Path(scratch.name)

    def test_tool_names_allowlist_matches_registered_tool_toolsets(self):
        self.assertEqual(tool_history.TOOL_NAMES, frozenset(hermes_switchyard.TOOL_TOOLSETS))

    def test_extract_usage_metrics_supports_single_and_multi_decision_payloads(self):
        self.assertEqual(
            tool_history.extract_usage_metrics(
                {"answers": {"a": {}}, "usage": {"cost": 0.000017, "total_tokens": 112}, "latency_ms": 198.4}
            ),
            (1, 198.4, 0.000017, 112.0, False),
        )
        self.assertEqual(
            tool_history.extract_usage_metrics(
                {
                    "request_count": 2,
                    "total_latency_ms": 340.5,
                    "total_usage": {"cost": 0.00005, "total_tokens": 250},
                }
            ),
            (2, 340.5, 0.00005, 250.0, False),
        )
        # Computer-use / browser-use multi-decision payloads aggregate decision costs only when complete.
        self.assertEqual(
            tool_history.extract_usage_metrics(
                {
                    "decisions": [
                        {"latency_ms": 110.0, "usage": {"cost": 0.00002, "total_tokens": 80}},
                        {"latency_ms": 95.0, "usage": {"cost": 0.00003, "total_tokens": 90}},
                    ]
                }
            ),
            (2, 205.0, 0.00005, 170.0, False),
        )
        self.assertEqual(
            tool_history.extract_usage_metrics(
                {
                    "decisions": [
                        {"latency_ms": 110.0, "usage": {"cost": 0.00002, "total_tokens": 80}},
                        {"latency_ms": 95.0, "usage": {"total_tokens": 90}},
                    ]
                }
            ),
            (2, 205.0, None, 170.0, False),
        )
        # Browser results expose jev_request_count and mark replayed hits with source == "plan_cache".
        self.assertEqual(
            tool_history.extract_usage_metrics(
                {
                    "jev_request_count": 1,
                    "plan_cache_hits": 1,
                    "decisions": [
                        {"source": "plan_cache", "usage": {}},
                        {"latency_ms": 82.5, "usage": {"cost": 0.00002, "total_tokens": 75}},
                    ],
                }
            ),
            (1, 82.5, 0.00002, 75.0, False),
        )
        self.assertEqual(
            tool_history.extract_usage_metrics(
                {
                    "jev_request_count": 0,
                    "plan_cache_hits": 2,
                    "decisions": [{"source": "plan_cache", "usage": {}}],
                },
                fallback_latency_ms=3.1,
            ),
            (0, 3.1, 0.0, None, False),
        )
        # Partial accounting on failed multi-partition errors preserves known spend and marks incomplete.
        self.assertEqual(
            tool_history.extract_usage_metrics(
                {
                    "status": "error",
                    "error": {
                        "code": "execution_failed",
                        "partial_accounting": {
                            "request_count": 2,
                            "total_latency_ms": 145.0,
                            "total_usage": {"cost": 0.0004, "total_tokens": 210},
                            "cost_known": True,
                        },
                        "total_usage_incomplete": True,
                    },
                }
            ),
            (2, 145.0, 0.0004, 210.0, True),
        )
        self.assertEqual(
            tool_history.extract_usage_metrics(
                {
                    "status": "error",
                    "error": {
                        "code": "execution_failed",
                        "partial_accounting": {
                            "request_count": 2,
                            "total_latency_ms": 145.0,
                            "total_usage": {"total_tokens": 210},
                            "cost_known": False,
                        },
                        "total_usage_incomplete": True,
                    },
                }
            ),
            (2, 145.0, None, 210.0, True),
        )
        self.assertEqual(
            tool_history.extract_usage_metrics({"error": "ack required"}, fallback_latency_ms=4.2),
            (0, 4.2, 0.0, None, False),
        )

    def test_append_validate_permissions_compaction_and_corrupt_records(self):
        clock = datetime(2026, 12, 9, 21, 0, tzinfo=timezone.utc)
        rec = tool_history.build_tool_record(
            tool_name="jev_assess",
            provider="openrouter",
            status="ok",
            request_count=1,
            latency_ms=198.0,
            cost=0.000017,
            total_tokens=112,
            now=clock,
        )
        self.assertIsNotNone(rec)
        self.assertTrue(tool_history.append_tool_record(rec, data_dir=self.data))
        path = self.data / tool_history.TOOL_HISTORY_FILENAME
        self.assertTrue(path.is_file())
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

        # Reject unknown tools, unhashable values, overflowing huge ints, and deeply nested lines cleanly.
        self.assertIsNone(tool_history.build_tool_record(tool_name="not_a_tool"))
        self.assertFalse(tool_history.validate_tool_record(dict(rec, tool_name=[])))
        self.assertFalse(tool_history.validate_tool_record(dict(rec, provider={})))
        self.assertFalse(tool_history.validate_tool_record(dict(rec, status=[])))
        self.assertFalse(tool_history.validate_tool_record(dict(rec, latency_ms=10**400)))
        self.assertFalse(tool_history.validate_tool_record(dict(rec, cost=10**400)))
        self.assertFalse(tool_history.validate_tool_record(dict(rec, extra="secret")))

        with path.open("a", encoding="utf-8") as handle:
            handle.write("[" * 1200 + "0" + "]" * 1200 + "\n")
            handle.write(json.dumps(dict(rec, tool_name=[])) + "\n")
            handle.write(json.dumps(dict(rec, cost=10**400)) + "\n")
        reloaded = tool_history.read_tool_history(data_dir=self.data)
        self.assertEqual(len(reloaded), 1)
        stats = tool_history.tool_stats(data_dir=self.data)
        self.assertEqual(stats["records"], 1)
        self.assertEqual(stats["costed_calls"], 1)
        self.assertAlmostEqual(stats["total_cost"], 0.000017, places=9)

        # Compaction drops to <= 7/8 of max_bytes so subsequent writes append without rewriting.
        cap_dir = self.data / "cap"
        cap_dir.mkdir()
        one_line = len(json.dumps(rec, ensure_ascii=True, sort_keys=True, separators=(",", ":"))) + 1
        max_bytes = one_line * 8
        for _ in range(9):
            self.assertTrue(tool_history.append_tool_record(rec, data_dir=cap_dir, max_bytes=max_bytes))
        self.assertLessEqual((cap_dir / tool_history.TOOL_HISTORY_FILENAME).stat().st_size, max_bytes - max_bytes // 8)

        # Symlink target is rejected on write and ignored on read.
        if os.name != "nt":
            sym_dir = self.data / "sym"
            sym_dir.mkdir()
            target = self.data / "outside.jsonl"
            target.write_text("private\n", encoding="utf-8")
            (sym_dir / tool_history.TOOL_HISTORY_FILENAME).symlink_to(target)
            self.assertFalse(tool_history.append_tool_record(rec, data_dir=sym_dir))
            self.assertEqual(tool_history.read_tool_history(data_dir=sym_dir), [])

    def test_registered_explicit_tool_records_to_history_and_stats(self):
        class _Ctx:
            def __init__(self):
                self.tools = {}

            def get_config(self, key, default=None):
                return default

            def register_tool(self, *, name, handler, **_kw):
                self.tools[name] = handler

            def register_hook(self, *_a, **_kw):
                pass

            def register_skill(self, *_a, **_kw):
                pass

            def register_auxiliary_task(self, *_a, **_kw):
                pass

            def on_unload(self, *_a, **_kw):
                pass

        self.addCleanup(hermes_switchyard.reset_runtime_status)
        ctx = _Ctx()
        with (
            mock.patch.object(receipt_state, "_plugin_data_dir", return_value=self.data),
            mock.patch.object(hermes_switchyard, "_secret", side_effect=lambda p: "test-key" if p == "openrouter" else ""),
            mock.patch.object(
                hermes_switchyard.DecisionClient,
                "decide",
                return_value={
                    "answers": {"ok": {"noul": 0.99}},
                    "latency_ms": 142.0,
                    "usage": {"cost": 0.000019, "total_tokens": 88},
                },
            ),
        ):
            hermes_switchyard.register(ctx)
            out = json.loads(
                ctx.tools["jev_assess"](
                    {
                        "state": {"secret_marker": "DO_NOT_LOG_TO_HISTORY"},
                        "questions": {"ok": {"type": "noul", "instructions": "Test question"}},
                        "public_or_sanitized_data_ack": True,
                    }
                )
            )
            self.assertIn("answers", out)
            with (
                mock.patch.object(
                    hermes_switchyard,
                    "select_skills",
                    return_value={
                        "selected": ["docker-management"],
                        "request_count": 1,
                        "total_latency_ms": 115.0,
                        "total_usage": {"cost": 0.000021, "total_tokens": 96},
                    },
                ),
                mock.patch.object(
                    hermes_switchyard,
                    "route_model",
                    return_value={
                        "recommendation": "fast",
                        "request_count": 1,
                        "total_latency_ms": 120.0,
                        "total_usage": {"cost": 0.000015, "total_tokens": 70},
                    },
                ),
                mock.patch.object(
                    hermes_switchyard,
                    "recommend_approved_model",
                    return_value={
                        "status": "recommended",
                        "request_count": 1,
                        "total_latency_ms": 130.0,
                        "total_usage": {"cost": 0.000018, "total_tokens": 72},
                    },
                ),
            ):
                ctx.tools["jev_skill_select_many"](
                    {
                        "task": "Fix docker container",
                        "candidates": [{"name": "docker-management", "description": "Docker"}],
                        "public_or_sanitized_data_ack": True,
                    }
                )
                ctx.tools["jev_model_route"](
                    {
                        "task": "Summarize changelog",
                        "tiers": {"fast": "small model"},
                        "public_or_sanitized_data_ack": True,
                    }
                )
                ctx.tools["jev_model_route_approved"](
                    {
                        "task": "Summarize changelog",
                        "registry": {"version": 1, "models": [{"id": "fast", "description": "small"}]},
                        "public_or_sanitized_data_ack": True,
                    }
                )
            raw_log = (self.data / tool_history.TOOL_HISTORY_FILENAME).read_text(encoding="utf-8")
            self.assertNotIn("DO_NOT_LOG_TO_HISTORY", raw_log)
            self.assertNotIn("Test question", raw_log)

            parser = argparse.ArgumentParser()
            hermes_switchyard._setup_cli(parser)
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = hermes_switchyard._cli_handler(parser.parse_args(["stats", "--json"]))
            self.assertEqual(code, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["explicit_tools"]["records"], 4)
            self.assertEqual(
                payload["explicit_tools"]["by_tool"],
                {
                    "jev_assess": 1,
                    "jev_model_route": 1,
                    "jev_model_route_approved": 1,
                    "jev_skill_select_many": 1,
                },
            )
            self.assertAlmostEqual(payload["explicit_tools"]["total_cost"], 0.000073, places=9)


class CwdShadowWarningTests(HermesHomeTestCase):
    def test_cwd_shadow_warns_only_for_distinct_plugin_dir_and_never_leaks_paths(self):
        with tempfile.TemporaryDirectory(prefix="switchyard-cwd-") as tmp:
            base = Path(tmp)
            installed = base / "installed" / "hermes-switchyard"
            installed.mkdir(parents=True)
            (installed / "plugin.yaml").write_text("name: hermes-switchyard\n", encoding="utf-8")

            # No ./hermes-switchyard in cwd -> no warning.
            self.assertIsNone(hermes_switchyard._cwd_shadow_warning(cwd=base, installed_root=installed))

            # Same directory as installed_root -> no warning.
            self.assertIsNone(hermes_switchyard._cwd_shadow_warning(cwd=installed.parent, installed_root=installed))

            # Distinct ./hermes-switchyard/plugin.yaml in cwd -> warning without leaking local paths.
            shadow = base / "hermes-switchyard"
            shadow.mkdir()
            (shadow / "plugin.yaml").write_text("name: hermes-switchyard\nversion: 0.4.1\n", encoding="utf-8")
            warning = hermes_switchyard._cwd_shadow_warning(cwd=base, installed_root=installed)
            self.assertIsNotNone(warning)
            self.assertIn("./hermes-switchyard", warning)
            self.assertNotIn(str(base), warning)

            # Status JSON surfaces cwd_shadow_warning cleanly.
            with mock.patch.object(hermes_switchyard, "_cwd_shadow_warning", return_value=warning):
                parser = argparse.ArgumentParser()
                hermes_switchyard._setup_cli(parser)
                buf = io.StringIO()
                with redirect_stdout(buf):
                    hermes_switchyard._cli_handler(parser.parse_args(["status", "--json"]))
                status_payload = json.loads(buf.getvalue())
                self.assertEqual(status_payload["cwd_shadow_warning"], warning)


if __name__ == "__main__":
    unittest.main()
