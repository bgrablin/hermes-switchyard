"""Human-readable rendering of canonical routing receipts."""
import unittest

from hermes_switchyard.automatic import build_routing_receipt
from hermes_switchyard.receipt_output import format_routing_receipt


def _hosted_receipt(**updates):
    return build_routing_receipt({
        "source": "jev",
        "selected": "docker-management",
        "hosted_attempted": True,
        "request_count": 2,
        "total_latency_ms": 633.6,
        **updates,
    })


class ReceiptOutputTests(unittest.TestCase):
    def test_hosted_receipt_shows_reported_cost_and_candidate_exclusions(self):
        receipt = _hosted_receipt(
            model="typesafe/jev-1.13-20260917",
            total_usage={"cost": 0.000426},
            offered_count=248,
            candidate_count=250,
            excluded_count=2,
        )
        lines = format_routing_receipt(receipt).splitlines()
        self.assertIn(
            "Jev: 2 requests in 633.6 ms ($0.000426; typesafe/jev-1.13-20260917)",
            lines,
        )
        self.assertIn("Candidates: 248 offered of 250 (2 excluded)", lines)

    def test_hosted_cost_handles_zero_tiny_and_unknown_values_without_a_model(self):
        for cost, suffix in (
            (0.0, " ($0)"),
            (-0.0, " ($0)"),
            (0.000013734, " ($0.00001373)"),
            (1e-10, " (<$0.00000001)"),
            (None, ""),
            (float("inf"), ""),
        ):
            with self.subTest(cost=cost):
                receipt = _hosted_receipt(total_usage={"cost": cost})
                self.assertIn(f"Jev: 2 requests in 633.6 ms{suffix}", format_routing_receipt(receipt).splitlines())

    def test_staging_shows_mode_reason_and_narrowing_when_present(self):
        receipt = _hosted_receipt()
        self.assertNotIn("Staging:", format_routing_receipt(receipt))
        for staging, expected in (
            (
                {"mode": "zero_rtt", "reason": "zero_rtt_hit", "narrowed_count": 1},
                "zero rtt (zero rtt hit, narrowed to 1 candidate)",
            ),
            (
                {"mode": "shortlist", "reason": "shortlist_hit", "narrowed_count": 12},
                "shortlist (shortlist hit, narrowed to 12 candidates)",
            ),
            (
                {
                    "mode": "shortlist",
                    "reason": "hybrid_shortlist_hit",
                    "narrowed_count": 10,
                    "fallback_reason": "outside_outscored",
                },
                "shortlist (hybrid shortlist hit: outside outscored, narrowed to 10 candidates)",
            ),
            ({"mode": "fallback", "reason": "no_stage", "narrowed_count": 0}, "fallback (no stage)"),
            (
                {
                    "mode": "fallback",
                    "reason": "pivot_fallback",
                    "narrowed_count": 0,
                    "fallback_reason": "no_inside_match",
                },
                "fallback (pivot fallback: no inside match)",
            ),
            (
                {"mode": "fallback", "reason": "shortlist_miss_fallback", "narrowed_count": 0},
                "fallback (shortlist miss fallback)",
            ),
        ):
            with self.subTest(staging=staging):
                staged = dict(receipt, staging=staging)
                self.assertIn(f"Staging: {expected}", format_routing_receipt(staged).splitlines())

    def test_partial_cost_is_labeled_incomplete_on_hosted_error(self):
        receipt = build_routing_receipt({
            "source": "none",
            "selected": None,
            "hosted_attempted": True,
            "hosted_succeeded": False,
            "hosted_error": "timeout",
            "request_count": 1,
            "total_latency_ms": 210.0,
            "model": "typesafe/jev-1.13-20260917",
            "total_usage": {"cost": 0.000215},
        })
        lines = format_routing_receipt(receipt).splitlines()
        self.assertIn(
            "Jev: 1 request in 210 ms ($0.000215 partial; typesafe/jev-1.13-20260917); error: transport or execution failure",
            lines,
        )
