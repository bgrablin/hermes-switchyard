"""Fast offline contract tests for tests/e2e loopback fakes, discovery exclusion, and closed reports."""
from __future__ import annotations

import json
import unittest
from pathlib import Path

from tests.e2e import loopback_http, loopback_scenarios

REPO_ROOT = Path(__file__).resolve().parents[1]
E2E_DIR = REPO_ROOT / "tests" / "e2e"


class E2ELoopbackFakesAndContractTests(unittest.TestCase):
    def test_e2e_directory_stays_excluded_from_unittest_discovery(self):
        self.assertFalse((E2E_DIR / "__init__.py").exists())
        self.assertEqual(sorted(p.name for p in E2E_DIR.glob("test*.py")), [])
        suite = unittest.TestLoader().discover(str(REPO_ROOT / "tests"), top_level_dir=str(REPO_ROOT))
        discovered_ids: list[str] = []

        def walk(node: object) -> None:
            if isinstance(node, unittest.TestSuite):
                for item in node:
                    walk(item)
            elif isinstance(node, unittest.TestCase):
                discovered_ids.append(node.id())

        walk(suite)
        self.assertGreater(len(discovered_ids), 0)
        e2e_ids = [test_id for test_id in discovered_ids if "e2e" in test_id.split(".")[:2]]
        self.assertEqual(e2e_ids, [])

    def test_jev_fault_modes_and_loopback_controls(self):
        self.assertEqual(
            loopback_http.verify_jev_fault_modes_control(),
            {
                "pooled_connection_switches_dynamically": True,
                "abstain_selects_none_option": True,
                "http_5xx_closes_connection": True,
                "retryable_529_rejected": True,
                "malformed_json_invalid": True,
                "malformed_schema_mismatched_keys": True,
            },
        )
        self.assertEqual(
            loopback_http.verify_disallowed_jev_destination_control(),
            {"refusal_raised": True, "counted_after_swallowed_exception": True},
        )
        self.assertEqual(
            loopback_http.verify_rejected_http_request_control(),
            {
                "discovery_probe_distinguished": True,
                "persistent_conn_method_rejected": True,
                "wrong_path_and_malformed_counted": True,
                "fails_closed_after_valid_retry": True,
                "no_raw_invalid_data_captured": True,
            },
        )
        self.assertEqual(
            loopback_scenarios.verify_effort_wire_assertion_control(),
            {
                "unexpected_default_off_mutation_caught": True,
                "missed_opt_in_lowering_caught": True,
            },
        )

    def test_closed_report_and_markdown_redact_raw_paths_and_canaries(self):
        secret_canary = "canary-never-disclosed-sentinel"
        private_path = "/synthetic-e2e-workspace/hermes_home"
        exc = RuntimeError(f"child failed at {private_path} with {secret_canary}")
        code = loopback_scenarios._classify_failure_code(exc)
        report = loopback_scenarios.build_closed_report(
            ok=False,
            runs=[],
            total_elapsed=1.25,
            error_code=code,
            requested_runs=2,
        )
        markdown = loopback_scenarios.build_summary_markdown(report)
        serialized = json.dumps(report, sort_keys=True) + "\n" + markdown
        self.assertFalse(report["ok"])
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["runs"], 2)
        self.assertEqual(report["passed"], 0)
        self.assertIn("0/2 runs", markdown)
        self.assertEqual(report["external_provider_calls"], 0)
        self.assertEqual(report["provider_cost_coverage"], "No external calls")
        self.assertEqual(report["budget_verdict"], "No external spend")
        self.assertNotIn(secret_canary, serialized)
        self.assertNotIn(private_path, serialized)
        for scenario_name in loopback_scenarios.SCENARIO_NAMES:
            self.assertIn(scenario_name, markdown)


if __name__ == "__main__":
    unittest.main()
