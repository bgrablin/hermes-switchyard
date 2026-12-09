"""Regression tests for issue #224: prefilter bounds, shortlist floor, and hosted gate attribution.

All hosted calls use synthetic DecisionClient transports. No network, credentials,
or private user data are touched.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
import unittest
from unittest import mock

from hermes_switchyard import automatic, receipt_history, receipt_output, receipt_state
from hermes_switchyard.automatic import (
    AutomaticSkillRecommender,
    DEFAULT_PREFILTER_MIN_SHORTLIST_SIZE,
    SHORTLIST_POLICY_FULL_FAN_OUT,
    SHORTLIST_POLICY_NO_SKILL_GATE,
    SHORTLIST_POLICY_PREFILTER,
    _extract_hosted_gate,
    _rank_candidates,
    build_pre_llm_call_hook,
    build_routing_receipt,
    plan_hosted_prefilter,
)
from hermes_switchyard.client import DecisionClient, EXPECTED_MODEL
from hermes_switchyard.two_stage_routing import HOSTED_DETAIL_DESCRIPTIONS, TwoStageConfig
from test_support import HermesHomeTestCase


NONE = "__jev_none_of_these__"


def _catalog(size: int, *, extras: dict[int, dict[str, str]] | None = None) -> list[dict[str, str]]:
    rows = [
        {"name": f"utility-skill-{i:03d}", "description": f"Generic public utility workflow {i}."}
        for i in range(size)
    ]
    for index, entry in (extras or {}).items():
        rows[index] = dict(entry)
    return rows


def _make_transport(
    *,
    choice_name: str | None = None,
    confidence: float = 0.96,
    needs_skill: float = 0.95,
    top_prob: float = 0.92,
    runner_up_prob: float | None = None,
    select_none_option: bool = False,
):
    payloads: list[dict] = []

    def transport(payload: dict) -> dict:
        payloads.append(json.loads(json.dumps(payload)))
        answers: dict[str, dict] = {}
        is_stage2 = payload.get("state", {}).get("stage") == 2
        for qname, question in payload["questions"].items():
            if question["type"] == "noul":
                answers[qname] = {"noul": needs_skill}
                continue
            criteria = list(question["criteria"])
            if select_none_option and (is_stage2 or qname == "skill") and NONE in criteria:
                picked = NONE
            elif choice_name and choice_name in criteria:
                picked = choice_name
            elif NONE in criteria:
                picked = NONE
            else:
                picked = criteria[0]

            others = [c for c in criteria if c != picked]
            if not others:
                probs = {picked: 1.0}
            elif runner_up_prob is not None and len(others) >= 1:
                first_other = others[0]
                remaining_others = others[1:]
                leftover = max(0.0, 1.0 - top_prob - runner_up_prob)
                tail = leftover / len(remaining_others) if remaining_others else 0.0
                probs = {picked: top_prob, first_other: runner_up_prob}
                for item in remaining_others:
                    probs[item] = tail
                if not remaining_others:
                    probs[first_other] = max(0.0, 1.0 - top_prob)
            else:
                each = max(0.0, 1.0 - top_prob) / len(others)
                probs = {picked: top_prob, **{item: each for item in others}}
            total = sum(probs.values())
            if total > 0:
                probs = {k: v / total for k, v in probs.items()}
            # Ensure picked remains max for _choice_metrics validation.
            peak = max(probs.values())
            if probs[picked] < peak:
                probs[picked] = peak
                total = sum(probs.values())
                probs = {k: v / total for k, v in probs.items()}
            answers[qname] = {"choice": picked, "confidence": confidence, "probabilities": probs}
        return {
            "model": EXPECTED_MODEL,
            "answers": answers,
            "usage": {"prompt_tokens": 100, "completion_tokens": 16, "cost": 0.0001},
            "latency_ms": 12.0,
            "request_id": f"synth-224-{len(payloads)}",
        }

    return payloads, transport


class PrefilterSingleRequestAndFloorTests(HermesHomeTestCase):
    def test_midsize_72_skill_catalog_never_shortlists_on_single_token_match(self):
        catalog = _catalog(
            72,
            extras={
                10: {
                    "name": "hermes-agent",
                    "description": "Explain default slash commands and Hermes configuration.",
                }
            },
        )
        payloads, transport = _make_transport(choice_name="hermes-agent", confidence=0.95, needs_skill=0.95)
        rec = AutomaticSkillRecommender(
            configured_candidates=catalog,
            routing_mode="hosted_sanitized",
            hosted_mode="always",
            public_or_sanitized_data_ack=True,
            client_factory=lambda: DecisionClient(api_key="fixture-key", transport=transport),
            two_stage=TwoStageConfig(hosted_detail="names"),
            adoption_capable=True,
            cache_seconds=0.0,
        )
        result = rec.recommend("Explain the default slash commands")
        self.assertEqual(result["selected"], "hermes-agent")
        self.assertEqual(len(payloads), 1)
        offered = set(payloads[0]["questions"]["skill"]["criteria"].keys())
        self.assertEqual(offered, {item["name"] for item in catalog})
        self.assertEqual(result.get("jev_shortlist_policy"), "two_stage_single_request")
        assert rec.last_receipt is not None
        self.assertEqual(rec.last_receipt["shortlist_policy"], "two_stage_single_request")
        self.assertEqual(rec.last_receipt["offered_count"], 72)
        self.assertEqual(rec.last_receipt["excluded_count"], 0)
        self.assertNotIn("offered_names", rec.last_receipt)

    def test_255_names_fits_single_request_while_255_descriptions_shortlists(self):
        names_catalog = _catalog(
            255,
            extras={200: {"name": "docker-management", "description": "Manage Docker containers."}},
        )
        ranked_255 = _rank_candidates("Diagnose a Docker container restart loop", tuple(names_catalog))
        policy_255, subset_255 = plan_hosted_prefilter(ranked_255, catalog_size=len(names_catalog))
        self.assertEqual(policy_255, SHORTLIST_POLICY_FULL_FAN_OUT)
        self.assertIsNone(subset_255)

        desc_catalog = _catalog(
            255,
            extras={150: {"name": "docker-management", "description": "Manage Docker containers."}},
        )
        payloads, transport = _make_transport(choice_name="docker-management", confidence=0.96, needs_skill=0.96)
        rec = AutomaticSkillRecommender(
            configured_candidates=desc_catalog,
            routing_mode="hosted_sanitized",
            hosted_mode="always",
            public_or_sanitized_data_ack=True,
            client_factory=lambda: DecisionClient(api_key="fixture-key", transport=transport),
            two_stage=TwoStageConfig(hosted_detail=HOSTED_DETAIL_DESCRIPTIONS),
            adoption_capable=True,
            cache_seconds=0.0,
        )
        result = rec.recommend("Diagnose a Docker container restart loop")
        self.assertEqual(result["selected"], "docker-management")
        self.assertEqual(result["shortlist_policy"], SHORTLIST_POLICY_PREFILTER)
        assert rec.last_receipt is not None
        self.assertEqual(rec.last_receipt["offered_count"], DEFAULT_PREFILTER_MIN_SHORTLIST_SIZE)
        self.assertEqual(rec.last_receipt["excluded_count"], 255 - DEFAULT_PREFILTER_MIN_SHORTLIST_SIZE)
        self.assertEqual(len(rec.last_receipt["offered_names"]), DEFAULT_PREFILTER_MIN_SHORTLIST_SIZE)
        self.assertIn("docker-management", rec.last_receipt["offered_names"])
        self.assertTrue(payloads)

    def test_large_catalog_shortlist_pads_to_floor_16_and_checks_post_pad_margin(self):
        clear_catalog = _catalog(
            300,
            extras={250: {"name": "docker-management", "description": "Manage Docker containers."}},
        )
        ranked_clear = _rank_candidates("Diagnose a Docker container restart loop", tuple(clear_catalog))
        policy, subset = plan_hosted_prefilter(ranked_clear, catalog_size=len(clear_catalog))
        self.assertEqual(policy, SHORTLIST_POLICY_PREFILTER)
        assert subset is not None
        self.assertEqual(len(subset), DEFAULT_PREFILTER_MIN_SHORTLIST_SIZE)
        self.assertEqual(subset[0]["name"], "docker-management")

        # 1 strong match + 20 weak-overlap (>0.0, <0.15) candidates: padding to 16
        # would slice across the weak-overlap cluster, so post-pad margin must fail closed.
        extras = {250: {"name": "docker-management", "description": "Manage Docker containers and restart loops."}}
        for index in range(20):
            extras[index] = {
                "name": f"weak-skill-{index:02d}",
                "description": (
                    "General container metadata overview notes guidance policy "
                    "reference checklist template archive documentation summary index"
                ),
            }
        weak_cluster_catalog = _catalog(300, extras=extras)
        ranked_weak = _rank_candidates("Diagnose a Docker container restart loop", tuple(weak_cluster_catalog))
        policy_weak, subset_weak = plan_hosted_prefilter(ranked_weak, catalog_size=len(weak_cluster_catalog))
        self.assertEqual(policy_weak, SHORTLIST_POLICY_FULL_FAN_OUT)
        self.assertIsNone(subset_weak)

        # Near-miss pre-pad cutoff (< floor_count eligible closely followed by a candidate that will
        # be included in padding) must still pad to 16 instead of aborting on the pre-pad boundary.
        near_miss_ranked = tuple(
            (score, f"skill-{idx:03d}", {"name": f"skill-{idx:03d}", "description": "s"})
            for idx, score in enumerate([0.16, 0.16, 0.16, 0.14] + [0.0] * 296)
        )
        nm_policy, nm_subset = plan_hosted_prefilter(near_miss_ranked, catalog_size=300)
        self.assertEqual(nm_policy, SHORTLIST_POLICY_PREFILTER)
        assert nm_subset is not None
        self.assertEqual(len(nm_subset), DEFAULT_PREFILTER_MIN_SHORTLIST_SIZE)

    def test_no_skill_gate_still_runs_on_64_skill_catalog_with_zero_overlap(self):
        catalog = _catalog(64)
        ranked = _rank_candidates("zzzzzz unrelated opaque request", tuple(catalog))
        policy, subset = plan_hosted_prefilter(ranked, catalog_size=len(catalog))
        self.assertEqual(policy, SHORTLIST_POLICY_NO_SKILL_GATE)
        self.assertEqual(subset, ())

    def test_legacy_single_pass_220_names_catalog_uses_one_hosted_request(self):
        catalog = _catalog(220, extras={10: {"name": "github", "description": "GitHub CLI"}})
        payloads, transport = _make_transport(choice_name="github", confidence=0.95, needs_skill=0.95)
        rec = AutomaticSkillRecommender(
            configured_candidates=catalog,
            routing_mode="hosted_sanitized",
            hosted_mode="always",
            public_or_sanitized_data_ack=True,
            client_factory=lambda: DecisionClient(api_key="fixture-key", transport=transport),
            two_stage=TwoStageConfig(enabled=False),
            adoption_capable=True,
            cache_seconds=0.0,
        )
        result = rec.recommend("Check GitHub CLI status")
        self.assertEqual(len(payloads), 1)
        assert rec.last_receipt is not None
        self.assertEqual(rec.last_receipt["offered_count"], 220)
        self.assertEqual(rec.last_receipt["excluded_count"], 0)
        self.assertEqual(result["selected"], "github")


class HostedGateAttributionAndReceiptTests(HermesHomeTestCase):
    def test_hosted_abstention_preserves_gate_reasons_and_probabilities(self):
        catalog = _catalog(
            40,
            extras={
                5: {"name": "github", "description": "GitHub issues and PRs"},
                6: {"name": "git-ops", "description": "Git branch operations"},
            },
        )
        _, transport = _make_transport(
            choice_name="github",
            confidence=0.86,
            needs_skill=0.62,
            top_prob=0.82,
            runner_up_prob=0.10,
        )
        rec = AutomaticSkillRecommender(
            configured_candidates=catalog,
            routing_mode="hosted_sanitized",
            hosted_mode="always",
            public_or_sanitized_data_ack=True,
            client_factory=lambda: DecisionClient(api_key="fixture-key", transport=transport),
            two_stage=TwoStageConfig(),
            adoption_capable=True,
            cache_seconds=30.0,
        )
        result = rec.recommend("Check if that GitHub issue is closed or append a comment")
        self.assertEqual(result["status"], "abstained")
        self.assertEqual(result["abstention_reason"], "hosted_abstention")
        receipt = rec.last_receipt
        assert receipt is not None
        self.assertTrue(receipt_state.validate_receipt(receipt))
        gate = receipt["hosted_gate"]
        self.assertEqual(gate["reasons"], ["needs_skill_below_threshold"])
        self.assertEqual(gate["top_candidate"], "github")
        self.assertAlmostEqual(gate["confidence"], 0.86, places=4)
        self.assertAlmostEqual(gate["needs_skill"], 0.62, places=4)
        self.assertAlmostEqual(gate["winning_probability"], 0.82, places=4)
        self.assertAlmostEqual(gate["runner_up_probability"], 0.10, places=4)
        self.assertNotIn("offered_names", receipt)

        rendered = receipt_output.format_routing_receipt(receipt)
        self.assertIn("Gate reasons: needs skill below threshold", rendered)
        self.assertIn("Top candidate: github", rendered)

        # Cache hit omits hosted_gate and keeps zero hosted accounting.
        cached = rec.recommend("Check if that GitHub issue is closed or append a comment")
        self.assertTrue(cached["cache_hit"])
        assert rec.last_receipt is not None
        self.assertNotIn("hosted_gate", rec.last_receipt)

    def test_two_stage_early_stop_leaves_unevaluated_choice_fields_none(self):
        catalog = _catalog(300)
        _, transport = _make_transport(needs_skill=0.12)
        rec = AutomaticSkillRecommender(
            configured_candidates=catalog,
            routing_mode="hosted_sanitized",
            hosted_mode="always",
            public_or_sanitized_data_ack=True,
            client_factory=lambda: DecisionClient(api_key="fixture-key", transport=transport),
            two_stage=TwoStageConfig(early_stop=True, early_stop_threshold=0.30),
            adoption_capable=True,
            cache_seconds=0.0,
        )
        result = rec.recommend("Opaque request with no matching skill tokens")
        self.assertEqual(result["abstention_reason"], "hosted_abstention")
        receipt = rec.last_receipt
        assert receipt is not None
        self.assertTrue(receipt_state.validate_receipt(receipt))
        self.assertEqual(
            receipt["hosted_gate"],
            {
                "reasons": ["needs_skill_early_stop"],
                "top_candidate": None,
                "confidence": None,
                "needs_skill": 0.12,
                "winning_probability": None,
                "runner_up_probability": None,
            },
        )

    def test_stage2_none_option_records_hosted_none_option_and_candidate_probs(self):
        catalog = _catalog(300, extras={10: {"name": "github", "description": "GitHub CLI"}})
        _, transport = _make_transport(
            choice_name="github",
            select_none_option=True,
            confidence=0.90,
            needs_skill=0.85,
            top_prob=0.90,
        )
        rec = AutomaticSkillRecommender(
            configured_candidates=catalog,
            routing_mode="hosted_sanitized",
            hosted_mode="always",
            public_or_sanitized_data_ack=True,
            client_factory=lambda: DecisionClient(api_key="fixture-key", transport=transport),
            two_stage=TwoStageConfig(early_stop=False),
            adoption_capable=True,
            cache_seconds=0.0,
        )
        result = rec.recommend("Opaque multi-partition request")
        self.assertEqual(result["abstention_reason"], "hosted_abstention")
        receipt = rec.last_receipt
        assert receipt is not None
        gate = receipt["hosted_gate"]
        self.assertEqual(gate["reasons"], ["hosted_none_option"])
        self.assertIsNotNone(gate["top_candidate"])
        self.assertLess(gate["winning_probability"], 0.80)

    def test_offered_names_capped_at_32_on_trimmed_shortlist(self):
        extras = {
            index: {"name": f"docker-tool-{index:02d}", "description": "Docker container management."}
            for index in range(40)
        }
        catalog = _catalog(300, extras=extras)
        _, transport = _make_transport(choice_name="docker-tool-00", confidence=0.95, needs_skill=0.95)
        rec = AutomaticSkillRecommender(
            configured_candidates=catalog,
            routing_mode="hosted_sanitized",
            hosted_mode="always",
            public_or_sanitized_data_ack=True,
            client_factory=lambda: DecisionClient(api_key="fixture-key", transport=transport),
            prefilter_shortlist_size=40,
            adoption_capable=True,
            cache_seconds=0.0,
        )
        result = rec.recommend("Manage a Docker container")
        self.assertEqual(result["shortlist_policy"], SHORTLIST_POLICY_PREFILTER)
        receipt = rec.last_receipt
        assert receipt is not None
        self.assertTrue(receipt_state.validate_receipt(receipt))
        self.assertEqual(receipt["offered_count"], 40)
        self.assertEqual(receipt["excluded_count"], 260)
        self.assertEqual(len(receipt["offered_names"]), receipt_state.MAX_OFFERED_NAMES)
        self.assertIn(
            "Offered shortlist: 40 of 300 (first 32 names kept)",
            receipt_output.format_routing_receipt(receipt),
        )

    def test_extract_hosted_gate_edge_cases_and_unsafe_winner(self):
        # Unsafe winner must yield top_candidate=None while preserving exact top/runner-up probs.
        gate = _extract_hosted_gate(
            {
                "selected": None,
                "abstention_reason": (
                    "winning_probability_below_threshold; unknown_reason; winning_probability_below_threshold"
                ),
                "confidence": True,
                "needs_skill_probability": 0.77,
                "probabilities": {
                    NONE: 0.99,
                    "résumé-skill": 0.55,
                    "github": 0.30,
                    "git": 0.15,
                    "nan-skill": float("nan"),
                    "inf-skill": float("inf"),
                    "over-skill": 1.2,
                    "bool-skill": False,
                },
            }
        )
        assert gate is not None
        self.assertEqual(gate["reasons"], ["winning_probability_below_threshold"])
        self.assertIsNone(gate["top_candidate"])
        self.assertIsNone(gate["confidence"])
        self.assertAlmostEqual(gate["needs_skill"], 0.77, places=4)
        self.assertAlmostEqual(gate["winning_probability"], 0.55, places=4)
        self.assertAlmostEqual(gate["runner_up_probability"], 0.30, places=4)

    def test_hosted_error_and_partial_accounting_omit_hosted_gate(self):
        err_receipt = build_routing_receipt(
            {
                "status": "abstained",
                "selected": None,
                "source": "none",
                "hosted_attempted": True,
                "hosted_error": "transport_or_execution_failure",
                "hosted_error_detail": "timeout",
                "candidate_count": 40,
                "offered_count": 40,
                "excluded_count": 0,
                "jev_hosted_gate": {
                    "reasons": ["needs_skill_below_threshold"],
                    "top_candidate": "github",
                    "confidence": 0.9,
                    "needs_skill": 0.4,
                    "winning_probability": 0.5,
                    "runner_up_probability": 0.2,
                },
            }
        )
        self.assertTrue(receipt_state.validate_receipt(err_receipt))
        self.assertNotIn("hosted_gate", err_receipt)

        partial_receipt = build_routing_receipt(
            {
                "status": "abstained",
                "selected": None,
                "source": "none",
                "hosted_attempted": True,
                "hosted_error": "partial_accounting_failure",
                "hosted_error_detail": "unknown",
                "candidate_count": 300,
                "offered_count": 200,
                "excluded_count": 100,
                "request_count": 1,
                "jev_hosted_gate": {
                    "reasons": ["needs_skill_early_stop"],
                    "top_candidate": None,
                    "confidence": None,
                    "needs_skill": 0.1,
                    "winning_probability": None,
                    "runner_up_probability": None,
                },
            }
        )
        self.assertTrue(receipt_state.validate_receipt(partial_receipt))
        self.assertNotIn("hosted_gate", partial_receipt)

    def test_max_size_offered_names_and_hosted_gate_history_round_trip(self):
        max_names = [f"s{i:02d}-" + ("x" * 124) for i in range(receipt_state.MAX_OFFERED_NAMES)]
        self.assertTrue(all(len(name) == 128 for name in max_names))
        receipt = build_routing_receipt(
            {
                "status": "abstained",
                "selected": None,
                "source": "none",
                "abstention_reason": "hosted_abstention",
                "hosted_attempted": True,
                "hosted_error": None,
                "candidate_count": 400,
                "offered_count": 40,
                "excluded_count": 360,
                "shortlist_policy": SHORTLIST_POLICY_PREFILTER,
                "offered_names": max_names,
                "jev_hosted_gate": {
                    "reasons": sorted(receipt_state.HOSTED_GATE_REASONS),
                    "top_candidate": "x" * 128,
                    "confidence": 0.75,
                    "needs_skill": 0.65,
                    "winning_probability": 0.71,
                    "runner_up_probability": 0.14,
                },
            }
        )
        self.assertTrue(receipt_state.validate_receipt(receipt))
        self.assertTrue(
            receipt_history.append_receipt_history(
                receipt, session_id="s-" + ("a" * 100), turn_id="t-" + ("b" * 100), platform="cli"
            )
        )
        self.assertTrue(
            receipt_history.append_receipt_history(
                receipt, session_id="s-" + ("a" * 100), turn_id="t-" + ("b" * 254), platform="cli"
            )
        )
        loaded = receipt_history.read_history()
        self.assertEqual(len(loaded), 2)
        self.assertEqual(loaded[0]["receipt"]["offered_names"], max_names)
        self.assertEqual(loaded[0]["receipt"]["hosted_gate"], receipt["hosted_gate"])
        self.assertEqual(loaded[1]["turn_id"], "t-" + ("b" * 254))

    def test_receipt_validation_and_stats_aggregation_for_gate_reasons(self):
        base = build_routing_receipt(
            {
                "status": "abstained",
                "selected": None,
                "source": "none",
                "abstention_reason": "hosted_abstention",
                "hosted_attempted": True,
                "hosted_error": None,
                "candidate_count": 300,
                "offered_count": 16,
                "excluded_count": 284,
                "shortlist_policy": SHORTLIST_POLICY_PREFILTER,
                "jev_hosted_gate": {
                    "reasons": ["needs_skill_below_threshold", "winning_probability_below_threshold"],
                    "top_candidate": "github",
                    "confidence": 0.85,
                    "needs_skill": 0.61,
                    "winning_probability": 0.71,
                    "runner_up_probability": 0.14,
                },
                "offered_names": ["github", "git-ops"],
            }
        )
        self.assertTrue(receipt_state.validate_receipt(base))

        # Invalid hosted_gate / offered_names cases fail closed.
        self.assertFalse(
            receipt_state.validate_receipt(
                {**base, "hosted_gate": {**base["hosted_gate"], "reasons": ["arbitrary_reason"]}}
            )
        )
        self.assertFalse(
            receipt_state.validate_receipt(
                {**base, "hosted_gate": {**base["hosted_gate"], "confidence": True}}
            )
        )
        self.assertFalse(
            receipt_state.validate_receipt(
                {**base, "hosted_gate": {**base["hosted_gate"], "top_candidate": "bad candidate name"}}
            )
        )
        self.assertFalse(
            receipt_state.validate_receipt({**base, "offered_names": [f"s-{i}" for i in range(33)]})
        )
        self.assertFalse(
            receipt_state.validate_receipt({**base, "excluded_count": 0})
        )
        self.assertFalse(
            receipt_state.validate_receipt({**base, "shortlist_policy": SHORTLIST_POLICY_FULL_FAN_OUT})
        )
        self.assertFalse(
            receipt_state.validate_receipt({**base, "offered_count": 1})
        )
        self.assertFalse(
            receipt_state.validate_receipt(
                {**base, "terminal_state": "hosted_skipped", "hosted_attempted": False, "hosted_succeeded": False, "hosted_skip_reason": "local_confident"}
            )
        )

        # Stats surface hosted_gate_reasons without changing existing schema.
        stats = receipt_history.compute_stats([{"receipt": base}])
        self.assertEqual(
            stats["hosted_gate_reasons"],
            {"needs_skill_below_threshold": 1, "winning_probability_below_threshold": 1},
        )

    def test_single_request_byte_limit_triggers_shortlist_under_255_options(self):
        catalog = _catalog(100, extras={10: {"name": "docker-management", "description": "Manage Docker containers"}})
        _, transport = _make_transport(choice_name="docker-management", confidence=0.95, needs_skill=0.95)
        rec = AutomaticSkillRecommender(
            configured_candidates=catalog,
            routing_mode="hosted_sanitized",
            hosted_mode="always",
            public_or_sanitized_data_ack=True,
            client_factory=lambda: DecisionClient(api_key="fixture-key", transport=transport),
            two_stage=TwoStageConfig(hosted_detail="names"),
            adoption_capable=True,
            cache_seconds=0.0,
        )
        with mock.patch.object(automatic, "_skill_direct_request_fits", return_value=False):
            result = rec.recommend("Manage a Docker container")
        self.assertEqual(result["shortlist_policy"], SHORTLIST_POLICY_PREFILTER)
        assert rec.last_receipt is not None
        self.assertEqual(rec.last_receipt["offered_count"], DEFAULT_PREFILTER_MIN_SHORTLIST_SIZE)

        rec_detail = AutomaticSkillRecommender(
            configured_candidates=catalog,
            routing_mode="hosted_sanitized",
            hosted_mode="always",
            public_or_sanitized_data_ack=True,
            client_factory=lambda: DecisionClient(api_key="fixture-key", transport=transport),
            two_stage=TwoStageConfig(hosted_detail=HOSTED_DETAIL_DESCRIPTIONS),
            adoption_capable=True,
            cache_seconds=0.0,
        )
        with mock.patch.object(
            automatic, "plan_two_stage", return_value=SimpleNamespace(partitions=(("a",), ("b",)))
        ):
            detail_result = rec_detail.recommend("Manage a Docker container")
        self.assertEqual(detail_result["shortlist_policy"], SHORTLIST_POLICY_PREFILTER)
        assert rec_detail.last_receipt is not None
        self.assertEqual(rec_detail.last_receipt["offered_count"], DEFAULT_PREFILTER_MIN_SHORTLIST_SIZE)

    def test_cached_result_deep_copies_nested_gate_and_offered_names(self):
        catalog = _catalog(300, extras={5: {"name": "docker-management", "description": "Manage Docker containers"}})
        _, transport = _make_transport(choice_name="docker-management", confidence=0.80, needs_skill=0.60)
        rec = AutomaticSkillRecommender(
            configured_candidates=catalog,
            routing_mode="hosted_sanitized",
            hosted_mode="always",
            public_or_sanitized_data_ack=True,
            client_factory=lambda: DecisionClient(api_key="fixture-key", transport=transport),
            two_stage=TwoStageConfig(),
            adoption_capable=True,
            cache_seconds=30.0,
        )
        first = rec.recommend("Manage a Docker container")
        first["jev_hosted_gate"]["reasons"].append("tampered")
        first["offered_names"].append("tampered-skill")

        second = rec.recommend("Manage a Docker container")
        self.assertTrue(second["cache_hit"])
        self.assertNotIn("tampered", second["jev_hosted_gate"]["reasons"])
        self.assertNotIn("tampered-skill", second["offered_names"])

    def test_unattempted_offered_names_dropped_by_builder_and_rejected_by_validator(self):
        unattempted = build_routing_receipt(
            {
                "status": "abstained",
                "selected": None,
                "source": "none",
                "hosted_attempted": False,
                "hosted_skipped": "local_confident",
                "candidate_count": 300,
                "offered_count": 16,
                "excluded_count": 284,
                "shortlist_policy": SHORTLIST_POLICY_PREFILTER,
                "offered_names": ["github"],
            }
        )
        self.assertNotIn("offered_names", unattempted)
        self.assertTrue(receipt_state.validate_receipt(unattempted))
        self.assertFalse(receipt_state.validate_receipt({**unattempted, "offered_names": ["github"]}))

    def test_extract_hosted_gate_sorts_before_four_decimal_rounding(self):
        gate = _extract_hosted_gate(
            {
                "selected": None,
                "abstention_reason": "winning_probability_below_threshold",
                "confidence": 0.91,
                "needs_skill_probability": 0.90,
                "probabilities": {"zeta": 0.50004, "alpha": 0.50001},
            }
        )
        assert gate is not None
        self.assertEqual(gate["top_candidate"], "zeta")
        self.assertEqual(gate["winning_probability"], 0.5)
        self.assertEqual(gate["runner_up_probability"], 0.5)

        gate_unlisted = _extract_hosted_gate(
            {
                "selected": "other",
                "abstention_reason": "winning_probability_below_threshold",
                "confidence": 0.91,
                "needs_skill_probability": 0.90,
                "probabilities": {"github": 0.60, "git": 0.25},
            }
        )
        assert gate_unlisted is not None
        self.assertEqual(gate_unlisted["top_candidate"], "other")
        self.assertEqual(gate_unlisted["winning_probability"], 0.60)
        self.assertEqual(gate_unlisted["runner_up_probability"], 0.25)

    def test_human_receipt_shows_mismatching_top_candidate_on_selection(self):
        receipt = build_routing_receipt(
            {
                "status": "selected",
                "selected": "git-ops",
                "source": "jev",
                "hosted_attempted": True,
                "hosted_error": None,
                "candidate_count": 40,
                "offered_count": 40,
                "excluded_count": 0,
                "jev_hosted_gate": {
                    "reasons": [],
                    "top_candidate": "github",
                    "confidence": 0.92,
                    "needs_skill": 0.95,
                    "winning_probability": 0.85,
                    "runner_up_probability": 0.10,
                },
            }
        )
        rendered_mismatch = receipt_output.format_routing_receipt(receipt)
        self.assertIn("Top candidate: github", rendered_mismatch)

        matched = {**receipt, "selected": "github"}
        rendered_match = receipt_output.format_routing_receipt(matched)
        self.assertNotIn("Top candidate:", rendered_match)

    def test_hook_preserves_turn_receipt_when_shared_recommender_overwritten(self):
        catalog = _catalog(40, extras={5: {"name": "docker-management", "description": "Manage Docker containers"}})
        _, transport = _make_transport(choice_name="docker-management", confidence=0.96, needs_skill=0.95)
        recommender_ref: list[AutomaticSkillRecommender] = []

        def clobbering_loader(name, task_id=None):
            # Simulate an overlapping turn overwriting recommender.last_receipt mid-hook.
            recommender_ref[0].last_receipt = build_routing_receipt(
                {
                    "status": "abstained",
                    "selected": None,
                    "source": "none",
                    "abstention_reason": "hosted_abstention",
                    "hosted_attempted": True,
                    "candidate_count": 40,
                    "offered_count": 40,
                    "excluded_count": 0,
                    "jev_hosted_gate": {
                        "reasons": ["needs_skill_below_threshold"],
                        "top_candidate": "wrong-turn-skill",
                        "confidence": 0.4,
                        "needs_skill": 0.2,
                        "winning_probability": 0.3,
                        "runner_up_probability": 0.1,
                    },
                }
            )
            return f"LOADED:{name}"

        hook_isolated = build_pre_llm_call_hook(
            enabled=True,
            configured_candidates=catalog,
            routing_mode="hosted_sanitized",
            hosted_mode="always",
            public_or_sanitized_data_ack=True,
            client_factory=lambda: DecisionClient(api_key="fixture-key", transport=transport),
            consumer_mode="load",
            skill_loader=clobbering_loader,
            cache_seconds=0.0,
        )
        assert hook_isolated is not None
        recommender_iso = next(
            cell.cell_contents
            for cell in (hook_isolated.__closure__ or ())
            if isinstance(cell.cell_contents, AutomaticSkillRecommender)
        )
        recommender_ref.append(recommender_iso)
        response = hook_isolated(
            user_message="Manage a Docker container",
            session_id="iso-session",
            turn_id="iso-turn-1",
        )
        self.assertEqual(response["metadata"]["skill_recommendation"]["status"], "loaded")
        history = receipt_history.read_history(session_id="iso-session")
        self.assertEqual(len(history), 1)
        stored = history[0]["receipt"]
        self.assertEqual(stored["selected"], "docker-management")
        self.assertEqual(stored["hosted_gate"]["top_candidate"], "docker-management")
        self.assertEqual(recommender_iso.last_receipt["selected"], "docker-management")


if __name__ == "__main__":
    unittest.main()
