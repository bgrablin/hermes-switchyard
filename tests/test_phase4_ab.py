"""Offline checks for the hermetic Phase 4 A/B suites. Dry-run only; no live provider is called."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import py_compile
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

from evaluation.benchmark import phase4_ab as p4
from hermes_switchyard.predictive_projection import schema_for_tool
from hermes_switchyard.speculative_verification import parse_recipes

try:
    import yaml
except ImportError:  # pragma: no cover - PyYAML ships with Hermes
    yaml = None


def run_dry(*extra: str, runner=None) -> tuple[int, dict | None, str]:
    with tempfile.TemporaryDirectory() as temp:
        out, err = Path(temp) / "report.json", io.StringIO()
        with redirect_stderr(err):
            code = p4.main(["--dry-run", "--output", str(out), *extra], runner=runner)
        return code, json.loads(out.read_text(encoding="utf-8")) if out.exists() else None, err.getvalue()


class DryRunReportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.code, cls.report, cls.err = run_dry("--suite", "all")

    def results(self, suite):
        return {item["arm"]: item for item in self.report["results"][suite]["results"]}

    def test_report_is_synthetic_and_covers_every_suite(self):
        self.assertEqual(self.code, 0, self.err)
        self.assertTrue(self.report["synthetic"])
        self.assertEqual(self.report["evidence"], "synthetic_pipeline_check")
        self.assertEqual(set(self.report["results"]), set(p4.SUITES))
        self.assertEqual(self.report["planned_turns"], 24 + 6 + 12 + 16)
        self.assertNotIn("offline-only-placeholder", json.dumps(self.report))

    def test_stock_arms_get_only_the_provider_credential(self):
        for suite in ("projection", "cohort", "speculative"):
            arms = self.results(suite)
            self.assertEqual(arms["stock"]["credential_names"], ["NOUS_API_KEY"])
            self.assertTrue(all("TYPESAFE_API_KEY" in item["credential_names"]
                                for name, item in arms.items() if name != "stock"))

    def test_projection_arm_projects_through_the_real_projector(self):
        arms = self.results("projection")
        for name in ("stock", "switchyard-off"):
            self.assertEqual(arms[name]["projection"]["hits"], 0)
            self.assertEqual(arms[name]["summary"]["turns"], 8)
        projected = arms["switchyard-projection"]["projection"]
        self.assertEqual((projected["calls"], projected["hits"]), (4, 4))
        self.assertLess(projected["projected_chars"], projected["raw_chars"] * 0.7)
        self.assertEqual(arms["switchyard-projection"]["summary"]["fact_recall"]["score"], 1.0)

    def test_cohort_and_speculative_record_their_signals(self):
        cohort = self.results("cohort")
        for item in cohort.values():
            self.assertEqual(item["summary"]["tool_calls"], {"delegate_task": 3})
            self.assertEqual(item["summary"]["fact_recall"]["total"], 9)
            self.assertEqual(item["subagents"]["api_calls"], 9)
            self.assertEqual(item["subagents"]["distinct_child_tasks"], 9)
            self.assertGreater(item["subagents"]["api_duration_ms_sum"], 0)
            self.assertGreater(item["combined"]["total_tokens_sum"], item["summary"]["total_tokens_sum"])
        self.assertEqual(cohort["stock"]["subagents"]["wire_efforts"], {"high": 9})
        self.assertEqual(cohort["switchyard-cohort"]["subagents"]["wire_efforts"], {"low": 6, "high": 3})
        for item in self.results("speculative").values():
            self.assertEqual(item["calc_pass_rate"], 1.0)
            self.assertEqual(item["summary"]["tool_calls"]["terminal"], 3)
            self.assertIsNotNone(item["summary"]["terminal_ms_median"])
            self.assertIn("cache_hits", item["speculative"])

    def test_effort_warm_runs_abba_behind_a_warm_prefix(self):
        effort = self.report["results"]["effort-warm"]
        self.assertEqual(effort["abba"]["order"], ["A", "B", "B", "A"])
        self.assertEqual(effort["abba"]["gate"]["status"], "pass")
        self.assertGreaterEqual(effort["spec_chars"] // 4, 16_000)
        self.assertTrue(all(len(prompt) < 16_000 for prompt, _, _ in p4.EFFORT_TURNS))
        self.assertEqual(effort["arms"]["effort-on"]["turns"], 8)
        self.assertEqual(effort["arms"]["effort-on"]["tool_calls"], {"read_file": 2})
        self.assertTrue(effort["arms"]["effort-on"]["warm_cache_latched"])
        self.assertFalse(effort["arms"]["effort-off"]["warm_cache_latched"])
        self.assertEqual(len(effort["blocks"][0]["wire_efforts_per_turn"]), 4)


class FixtureTests(unittest.TestCase):
    def test_issue_payload_is_projectable_and_sized(self):
        payload = json.loads(p4.issue_payload())
        self.assertTrue(35_000 <= len(p4.issue_payload()) <= 45_000)
        self.assertEqual(len(payload["items"]), 25)
        self.assertEqual(schema_for_tool("github_list_issues"), "github_items_v1")
        comments = json.dumps(payload["items"][7]["comments"])
        self.assertIn(p4.release(7), comments)

    def test_bench_plugin_registers_one_tool_in_the_shared_toolset(self):
        with tempfile.TemporaryDirectory() as temp:
            target = p4.install_bench_tools(Path(temp), 0.0)
            spec = importlib.util.spec_from_file_location("phase4_bench_probe", target / "__init__.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            calls = []
            module.register(type("Ctx", (), {"register_tool": lambda self, **kw: calls.append(kw)})())
            self.assertEqual([call["name"] for call in calls], ["github_list_issues"])
            self.assertEqual(calls[0]["toolset"], p4.BENCH_TOOLSET)
            self.assertEqual(calls[0]["handler"]({"repo": p4.REPO_NAME}), p4.issue_payload())
        for arm in p4.projection_arms():
            self.assertIn(p4.BENCH_TOOLSET, arm.toolsets)

    def test_speculative_workspace_bug_recipes_and_fix(self):
        with tempfile.TemporaryDirectory() as temp:
            ws = Path(temp)
            p4.write_speculative_workspace(ws, "t0", 0.0)
            self.assertFalse(p4.calc_tests_pass(ws))
            settings = p4.speculative_arms()[1].settings
            recipes = parse_recipes(settings["speculative_verification_recipes"], ws)
            self.assertEqual([(r.id, r.command, r.argv[0]) for r in recipes],
                             [("unit", f"{p4.PYTHON_CMD} test_calc.py", sys.executable),
                              ("lint", f"{p4.PYTHON_CMD} check_style.py", sys.executable)])
            calc = ws / "calc.py"
            # Pre-populate a stale bytecode cache with the buggy module, then rewrite calc.py
            # with the exact same byte length and mtime to prove calc_tests_pass ignores stale .pyc.
            py_compile.compile(str(calc), doraise=True)
            stat_before = calc.stat()
            fixed = calc.read_text(encoding="utf-8").replace("(len(values) + 1)", "(len(values) + 0)")
            self.assertEqual(len(fixed.encode("utf-8")), stat_before.st_size)
            calc.write_text(fixed, encoding="utf-8", newline="\n")
            os.utime(calc, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns))
            self.assertTrue(p4.calc_tests_pass(ws))

    @unittest.skipIf(yaml is None, "PyYAML unavailable")
    def test_configs_use_the_hermes_schema(self):
        ws = Path(tempfile.gettempdir()) / "phase4-ws"

        def config(arm):
            return yaml.safe_load(p4.render_config(arm, workspace=ws, provider="nous", model="m", max_turns=6))
        stock, cohort = (config(arm) for arm in p4.cohort_arms("nous", "m", 6))
        self.assertFalse(stock["security"]["allow_lazy_installs"])
        self.assertEqual(stock["plugins"]["enabled"], ["e2e-observer"])
        self.assertEqual(config(p4.projection_arms()[0])["plugins"]["enabled"], ["e2e-observer", "phase4-bench-tools"])
        self.assertNotIn("entries", stock["plugins"])
        self.assertEqual(stock["delegation"]["backend"], "default")
        self.assertEqual((stock["agent"]["max_turns"], stock["model"]), (6, {"default": "m", "provider": "nous"}))
        settings = cohort["plugins"]["entries"]["hermes-switchyard"]["settings"]
        self.assertTrue(settings["cohort_delegation_routing"] and settings["public_or_sanitized_data_ack"])
        routes = cohort["delegation"]["backends"]["switchyard-cohort"]["routes"]
        self.assertEqual([(r["tier"], r["reasoning_effort"]) for r in routes], [("fast", "low"), ("deep", "high")])
        spec = config(p4.speculative_arms()[1])["plugins"]["entries"]["hermes-switchyard"]["settings"]
        self.assertEqual(spec["speculative_verification_root"], str(ws))
        self.assertFalse(config(p4.EFFORT_ARMS["A"])["plugins"]["entries"]["hermes-switchyard"]["settings"][
            "adaptive_reasoning_effort"])


class CliAndValidityTests(unittest.TestCase):
    def test_live_requires_ack_max_turns_and_exclusive_modes(self):
        for argv in (
            ["--live"],
            ["--live", "--public-synthetic-ack", "--suite", "cohort"],
            ["--live", "--public-synthetic-ack", "--suite", "cohort", "--max-turns", "5"],
            ["--dry-run", "--live", "--public-synthetic-ack"],
            [],
        ):
            with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                p4.parse_args(argv)
        self.assertEqual(p4.parse_args(["--dry-run"]).model, "openai/gpt-6.2-sol")
        self.assertEqual(p4.parse_args(["--live", "--public-synthetic-ack", "--suite", "cohort",
                                        "--max-turns", "6"]).max_turns, 6)

    def test_a_live_feature_arm_without_enabled_status_is_invalid(self):
        cases = (
            ("projection", "predictive_field_projection", {"enabled": False}),
            ("cohort", "cohort_delegation_routing", {"enabled": False}),
            ("speculative", "speculative_verification", {"enabled": False}),
            ("effort-warm", "reasoning_effort_adapter", {"enabled": False}),
            ("effort-warm", "reasoning_effort_adapter",
             {"enabled": True, "can_apply": False, "llm_request_registered": False}),
        )
        for suite, status_key, payload in cases:
            with self.subTest(suite=suite, payload=payload):
                class BadStatus(p4.DryRunner):
                    synthetic = False

                    def switchyard_status(self, home, _k=status_key, _p=payload):
                        return {_k: _p}
                code, report, err = run_dry("--suite", suite, runner=BadStatus())
                self.assertEqual((code, report), (1, None))
                self.assertIn(status_key, err)

    def test_tool_messages_join_results_to_their_calls(self):
        messages = [
            {"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "terminal"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "ok"},
            {"type": "function_call", "call_id": "c2", "name": "github_list_issues"},
            {"type": "function_call_output", "call_id": "c2", "output": "{\"items\": []}"},
            {"role": "assistant", "content": "x"},
        ]
        self.assertEqual(p4.tool_messages(messages), [["terminal", "ok"], ["github_list_issues", "{\"items\": []}"]])

    def test_fact_recalled_rejects_negations_partial_numbers_and_half_overlap_fix(self):
        state_110 = ("state", "110", "closed")
        self.assertFalse(p4.fact_recalled("Issue #110 is not closed; it is open.", state_110))
        self.assertFalse(p4.fact_recalled("Issue #110 is open; issue #111 is closed.", state_110))
        self.assertFalse(p4.fact_recalled("Issue #111 is closed.", state_110))
        self.assertTrue(p4.fact_recalled("Issue #110 is closed, not open.", state_110))
        self.assertTrue(p4.fact_recalled("Closed.", state_110))
        self.assertFalse(p4.fact_recalled("The quantity is 169.", "69"))
        self.assertTrue(p4.fact_recalled("SKU K-104 qty: 69.", "69"))
        overlap_fact = p4.COHORT_TASKS[2][3]
        self.assertFalse(p4.fact_recalled("return a_start < b_end and b_start <= a_end", overlap_fact))
        self.assertTrue(p4.fact_recalled("return a_start < b_end and b_start < a_end", overlap_fact))

    def test_cohort_rejects_skipped_uneven_or_failed_batches_and_effort_checks_prefix(self):
        class DirectCohort(p4.DryRunner):
            def run_session(self, session_id, turns, *, plan):
                stripped = {k: {**v, "tools": []} for k, v in plan.items()}
                return super().run_session(session_id, turns, plan=stripped)

        code, report, err = run_dry("--suite", "cohort", runner=DirectCohort())
        self.assertEqual((code, report), (1, None))
        self.assertIn("cohort batch incomplete", err)

        class UnevenCohort(p4.DryRunner):
            counts = {"cohort.0": 4, "cohort.1": 5, "cohort.2": 0}

            def run_session(self, session_id, turns, *, plan):
                task_id, prompt = turns[0]
                self.obs.on_pre_llm_call(user_message=prompt, is_first_turn=True, task_id=task_id, session_id=session_id)
                self.obs.on_pre_api_request(api_call_count=1, request={"reasoning_effort": "high"}, task_id=task_id, session_id=session_id)
                self.obs.on_post_api_request(api_call_count=1, api_duration=0.4, usage={
                    "input_tokens": 1000, "output_tokens": 80, "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0, "reasoning_tokens": 20}, task_id=task_id, session_id=session_id)
                for child_i in range(self.counts[task_id]):
                    cid = {"task_id": f"{task_id}.child{child_i}", "session_id": f"{session_id}.child{child_i}"}
                    self.obs.on_pre_api_request(api_call_count=1, request={"reasoning_effort": "high"}, **cid)
                    self.obs.on_post_api_request(api_call_count=1, api_duration=0.3, usage={
                        "input_tokens": 500, "output_tokens": 50, "cache_read_input_tokens": 0,
                        "cache_creation_input_tokens": 0, "reasoning_tokens": 10}, **cid)
                self.obs.on_post_tool_call(tool_name="delegate_task", args={}, duration_ms=5, task_id=task_id, session_id=session_id)
                res = json.dumps({"results": [{"task_index": i, "status": "completed"} for i in range(self.counts[task_id])]})
                return [p4.Turn(task_id, 400.0, None, "ok", [["delegate_task", res]])]

        code, report, err = run_dry("--suite", "cohort", runner=UnevenCohort())
        self.assertEqual((code, report), (1, None))
        self.assertIn("cohort.2", err)

        class FailedChildCohort(p4.DryRunner):
            def _tool(self, name, prompt, spec):
                if name == "delegate_task":
                    return json.dumps({"results": [
                        {"task_index": 0, "status": "completed"},
                        {"task_index": 1, "status": "completed"},
                        {"task_index": 2, "status": "failed", "error": "timeout"},
                    ]})
                return super()._tool(name, prompt, spec)

        code, report, err = run_dry("--suite", "cohort", runner=FailedChildCohort())
        self.assertEqual((code, report), (1, None))
        self.assertIn("completed_results=2/3", err)

        class SplitSubThresholdEffort(p4.DryRunner):
            def run_session(self, session_id, turns, *, plan):
                out = []
                for n, (task_id, prompt) in enumerate(turns):
                    ids = {"task_id": task_id, "session_id": session_id}
                    self.obs.on_pre_llm_call(user_message=prompt, is_first_turn=n == 0, **ids)
                    effort = "low" if (self.active.arm.adaptive_effort and n < 2) else self.reasoning_effort
                    # Two 9,000-cached-token requests sum to 18,000 per turn, yet neither reaches 16,000.
                    for call in (1, 2):
                        self.obs.on_pre_api_request(api_call_count=call, request={"reasoning_effort": effort}, **ids)
                        self.obs.on_post_api_request(api_call_count=call, api_duration=0.3, usage={
                            "input_tokens": 1000, "output_tokens": 80, "cache_read_input_tokens": 9000,
                            "cache_creation_input_tokens": 0, "reasoning_tokens": 20}, **ids)
                    out.append(p4.Turn(task_id, 600.0, None, "60 180", []))
                return out

        code, report, err = run_dry("--suite", "effort-warm", runner=SplitSubThresholdEffort())
        self.assertEqual(code, 0, err)
        gate = report["results"]["effort-warm"]["abba"]["gate"]
        self.assertEqual(gate["status"], "inconclusive")
        self.assertTrue(any("max single-request" in reason for reason in gate["reasons"]))


if __name__ == "__main__":
    unittest.main()
