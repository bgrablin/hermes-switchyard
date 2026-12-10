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
        for mode, reason, narrowed, expected in (
            ("zero_rtt", "zero_rtt_hit", 1, "zero rtt (zero rtt hit, 1 narrowed)"),
            ("shortlist", "shortlist_hit", 12, "shortlist (shortlist hit, 12 narrowed)"),
            ("fallback", "no_stage", 0, "fallback (no stage)"),
        ):
            with self.subTest(mode=mode):
                staged = dict(receipt, staging={"mode": mode, "reason": reason, "narrowed_count": narrowed})
                self.assertIn(f"Staging: {expected}", format_routing_receipt(staged).splitlines())
