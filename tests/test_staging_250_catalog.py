"""Offline 250-skill regression and baseline-vs-candidate tests (#303 / #302).

Every Jev request uses a deterministic in-process synthetic client or transport.
No test calls a live hosted endpoint, real Hermes profile, or desktop GUI.
"""
from __future__ import annotations

import os
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import hermes_switchyard
from hermes_switchyard import egress_redaction, predictive_skill_stager as pss, receipt_history
from hermes_switchyard.automatic import (
    AutomaticSkillRecommender,
    build_pre_llm_call_hook,
    build_routing_receipt,
    clear_skill_discovery_cache,
)
from hermes_switchyard.client import DecisionClient, EXPECTED_MODEL
from hermes_switchyard.routing import (
    DEFAULT_SKILL_CHOICE_CONFIDENCE_THRESHOLD,
    DEFAULT_SKILL_NEEDS_THRESHOLD,
    DEFAULT_SKILL_WINNING_PROBABILITY_THRESHOLD,
)
from hermes_switchyard.two_stage_routing import (
    HOSTED_DETAIL_COMPACT_DESCRIPTIONS,
    HOSTED_DETAIL_DESCRIPTIONS,
    HOSTED_DETAIL_EXCERPT,
    HOSTED_DETAIL_NAMES,
    TwoStageConfig,
)

try:
    from test_support import HermesHomeTestCase
except ModuleNotFoundError:
    from tests.test_support import HermesHomeTestCase

try:
    from catalog_250_fixtures import (
        CATALOG_250,
        MULTI_TURN_250_CASES,
        FieldBoundRoutingTransport,
        MultiTurn250Case,
        ScriptedStagerJev,
        make_client_factory,
        summarize_comparison,
    )
except ModuleNotFoundError:
    from tests.catalog_250_fixtures import (
        CATALOG_250,
        MULTI_TURN_250_CASES,
        FieldBoundRoutingTransport,
        MultiTurn250Case,
        ScriptedStagerJev,
        make_client_factory,
        summarize_comparison,
    )

ROOT = Path(__file__).resolve().parents[1]


class _DeferredService:
    """Deterministic single-process job queue for off-path staging tests."""

    def __init__(self) -> None:
        self.jobs: list[tuple[Any, Any]] = []
        self.closed = False

    def submit(self, key: Any, fn: Any, *, metadata: Any = None) -> bool:
        del metadata
        if self.closed:
            return False
        self.jobs.append((key, fn))
        return True

    def run_all(self) -> int:
        jobs, self.jobs = self.jobs, []
        for _, fn in jobs:
            fn()
        return len(jobs)

    def shutdown(self) -> None:
        self.closed = True


class _HookContext:
    def __init__(self, settings: dict[str, object]) -> None:
        self.settings = dict(settings)
        self.hooks: dict[str, list[Any]] = {}
        self.unload: list[Any] = []

    def get_config(self, key: str, default: object = None) -> object:
        return self.settings.get(key, default)

    def register_hook(self, name: str, callback: Any) -> None:
        self.hooks.setdefault(name, []).append(callback)

    def register_tool(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def register_skill(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def register_auxiliary_task(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def on_unload(self, callback: Any) -> None:
        self.unload.append(callback)


class Staging250ComparisonTests(HermesHomeTestCase):
    """Compare baseline (hybrid off) vs candidate (opt-in hybrid) on 250 skills."""

    def setUp(self) -> None:
        super().setUp()
        egress_redaction._reset_for_tests(lambda text: text, loaded=True)
        self.addCleanup(egress_redaction._reset_for_tests)
        clear_skill_discovery_cache()
        self.addCleanup(clear_skill_discovery_cache)

    def _run_case(
        self,
        case: MultiTurn250Case,
        *,
        hybrid_shortlist: bool,
        session_id: str,
    ) -> dict[str, Any]:
        service = _DeferredService()
        stager_jev = ScriptedStagerJev(choice=case.staged_choice, fit=case.staged_fit)
        stager = pss.PredictiveSkillStager(
            stager_jev.factory,
            enabled=lambda: True,
            hybrid_shortlist=hybrid_shortlist,
            service=service,
            cache=pss.SkillFacetCache(lambda: self.hermes_home / "facets"),
            clock=lambda: 1_000.0,
        )
        transport = FieldBoundRoutingTransport(
            semantic_target=case.semantic_target,
            force_no_fit=case.force_no_fit,
        )
        hook = build_pre_llm_call_hook(
            enabled=True,
            configured_candidates=list(CATALOG_250),
            routing_mode="hosted_sanitized",
            client_factory=make_client_factory(transport),
            consumer_mode="load",
            skill_loader=lambda name, **_: f"# {name}\nSynthetic skill body.",
            context_max_chars=lambda: 100_000,
            predictive_stager=stager,
            honor_no_skill_gate=True,
            early_light_bypass_before_discover=case.early_light_bypass,
            deadline_seconds=5.0,
            cache_seconds=0.0,
            two_stage=TwoStageConfig(hosted_detail=HOSTED_DETAIL_DESCRIPTIONS),
        )
        # Seed Turn 1 directly into stager so Turn 2 exercises exact staged shortlists.
        stager.resolve_for_turn(session_id, case.prior_prompt, CATALOG_250, turn_id="t1", egress_allowed=True)
        stager._stages[session_id] = {
            "top_skill": case.staged_choice,
            "top_fit": case.staged_fit,
            "shortlist": list(case.staged_shortlist),
            "domain_tokens": sorted(pss._tokens(case.prior_prompt))[: pss.MAX_DOMAIN_TOKENS],
            "source_seq": stager._turn_seq[session_id],
            "source_turn_id": "t1",
            "ts": 1_000.0,
        }
        transport.calls.clear()
        started = time.perf_counter()
        response = hook(user_message=case.turn_prompt, session_id=session_id, turn_id="t2")
        cpu_ms = (time.perf_counter() - started) * 1000.0
        receipt = receipt_history.read_history(session_id=session_id)[-1]["receipt"]
        staging = receipt.get("staging")
        full_scan = any(call["offered_count"] >= 240 for call in transport.calls)
        return {
            "case_id": case.case_id,
            "category": case.category,
            "expected_skill": case.expected_skill,
            "selected": receipt["selected"],
            "staging": staging,
            "staging_mode": staging["mode"] if staging else "early_bypass",
            "staging_reason": staging["reason"] if staging else receipt.get("bypass_reason"),
            "fallback_reason": staging.get("fallback_reason") if staging else None,
            "narrowed_count": staging["narrowed_count"] if staging else 0,
            "routing_requests": len(transport.calls),
            "offered_slots": sum(call["offered_count"] for call in transport.calls),
            "full_catalog_scan": full_scan,
            "max_offered": max((call["offered_count"] for call in transport.calls), default=0),
            "calls": transport.calls,
            "metadata_stage": response["metadata"].get("predictive_skill_stage"),
            "synthetic_cpu_ms": cpu_ms,
        }

    def _run_arm(self, *, hybrid_shortlist: bool) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
        prefix = "cand" if hybrid_shortlist else "base"
        rows = [
            self._run_case(case, hybrid_shortlist=hybrid_shortlist, session_id=f"{prefix}-{case.case_id}")
            for case in MULTI_TURN_250_CASES
        ]
        summary = summarize_comparison(rows)
        arm_records = [
            record
            for record in receipt_history.read_history()
            if isinstance(record.get("session_id"), str) and record["session_id"].startswith(f"{prefix}-")
        ]
        stats = receipt_history.compute_stats(arm_records)
        return rows, summary, stats

    def test_baseline_vs_opt_in_hybrid_250_skill_comparison(self) -> None:
        base_rows, base_summary, base_stats = self._run_arm(hybrid_shortlist=False)
        cand_rows, cand_summary, cand_stats = self._run_arm(hybrid_shortlist=True)

        base_by_id = {row["case_id"]: row for row in base_rows}
        cand_by_id = {row["case_id"]: row for row in cand_rows}

        for case in MULTI_TURN_250_CASES:
            with self.subTest(case=case.case_id):
                base = base_by_id[case.case_id]
                cand = cand_by_id[case.case_id]
                self.assertEqual(base["selected"], case.expected_skill)
                self.assertEqual(cand["selected"], case.expected_skill)
                self.assertEqual(base["staging_mode"], case.expected_baseline_mode)
                self.assertEqual(base["staging_reason"], case.expected_baseline_reason)
                self.assertEqual(base["fallback_reason"], case.expected_fallback_reason)
                self.assertEqual(cand["staging_mode"], case.expected_candidate_mode)
                self.assertEqual(cand["staging_reason"], case.expected_candidate_reason)
                self.assertEqual(cand["fallback_reason"], case.expected_fallback_reason)
                if cand["staging_reason"] == "hybrid_shortlist_hit":
                    self.assertLessEqual(cand["narrowed_count"], pss.MAX_HYBRID_SHORTLIST)
                    self.assertEqual(cand["routing_requests"], 1)
                    self.assertFalse(cand["full_catalog_scan"])
                    self.assertTrue(cand["calls"][0]["has_snippet_text"])

        # Deterministic before/after comparison invariants (offline synthetic 250-skill suite).
        self.assertEqual(base_summary["recall_hits"], base_summary["recall_total"])
        self.assertEqual(cand_summary["recall_hits"], cand_summary["recall_total"])
        self.assertEqual(base_summary["false_positives"], 0)
        self.assertEqual(cand_summary["false_positives"], 0)
        self.assertEqual(base_summary["hybrid_shortlist_hits"], 0)
        self.assertEqual(cand_summary["hybrid_shortlist_hits"], 4)
        self.assertEqual(base_summary["pivot_fallbacks"], 10)
        self.assertEqual(cand_summary["pivot_fallbacks"], 5)
        self.assertEqual(base_summary["full_catalog_scans"], 8)
        self.assertEqual(cand_summary["full_catalog_scans"], 4)
        self.assertLess(cand_summary["routing_requests"], base_summary["routing_requests"])
        self.assertEqual(base_summary["routing_requests"], 18)
        self.assertEqual(cand_summary["routing_requests"], 15)
        self.assertLess(cand_summary["offered_slots"], base_summary["offered_slots"])

        # Unmet-need full-catalog retry fires cleanly when soft-pivot hybrid lacks the target.
        retry = cand_by_id["soft_pivot_unmet_need_retry"]
        self.assertEqual(retry["routing_requests"], 3)  # 1 hybrid compact request + 2-stage full scan retry
        self.assertTrue(retry["full_catalog_scan"])
        self.assertEqual(retry["staging_reason"], "shortlist_miss_fallback")
        self.assertEqual(retry["fallback_reason"], "outside_outscored")

        # Hard pivots and rank-25 dense overflow jump straight to full 250-skill scan without hybrid detour.
        for direct_full in (
            "hard_pivot_no_inside_match",
            "hard_pivot_overwhelming_lead",
            "near_miss_dense_rank25_fail_closed",
        ):
            self.assertEqual(cand_by_id[direct_full]["routing_requests"], 2)
            self.assertTrue(cand_by_id[direct_full]["full_catalog_scan"])

        # Receipt history stats capture fallback sub-reasons and hybrid hits separately.
        self.assertEqual(
            base_stats["staging"]["by_fallback_reason"],
            {"bypass_or_empty": 1, "no_inside_match": 1, "no_shortlist_tokens": 1, "outside_outscored": 7},
        )
        self.assertEqual(
            cand_stats["staging"]["by_fallback_reason"],
            {"bypass_or_empty": 1, "no_inside_match": 1, "no_shortlist_tokens": 1, "outside_outscored": 7},
        )
        self.assertEqual(cand_stats["staging"]["hybrid_shortlist_hits"], 4)
        self.assertGreaterEqual(base_summary["synthetic_cpu_ms"], 0.0)
        self.assertGreaterEqual(cand_summary["synthetic_cpu_ms"], 0.0)

    def test_hybrid_shortlist_preserves_privacy_detail_modes_and_unchanged_defaults(self) -> None:
        # Defaults, pivot thresholds, and Jev abstention gates remain unchanged.
        self.assertEqual(pss.PIVOT_MIN_RATIO, 1.25)
        self.assertEqual(pss.PIVOT_MIN_MARGIN, 0.02)
        self.assertEqual(DEFAULT_SKILL_CHOICE_CONFIDENCE_THRESHOLD, 0.80)
        self.assertEqual(DEFAULT_SKILL_NEEDS_THRESHOLD, 0.80)
        self.assertEqual(DEFAULT_SKILL_WINNING_PROBABILITY_THRESHOLD, 0.80)
        self.assertFalse(TwoStageConfig().single_pass)

        soft_case = next(c for c in MULTI_TURN_250_CASES if c.case_id == "soft_pivot_adjacent_specialist")
        for detail, max_preloaded, expected_requests, expect_snippets in (
            (HOSTED_DETAIL_NAMES, 1, 1, False),
            (HOSTED_DETAIL_DESCRIPTIONS, 1, 1, True),
            (HOSTED_DETAIL_EXCERPT, 1, 2, False),
            (HOSTED_DETAIL_DESCRIPTIONS, 2, 2, False),
        ):
            with self.subTest(detail=detail, max_preloaded=max_preloaded):
                service = _DeferredService()
                stager = pss.PredictiveSkillStager(
                    ScriptedStagerJev(choice=soft_case.staged_choice, fit=0.6).factory,
                    enabled=lambda: True,
                    send_descriptions=(detail != HOSTED_DETAIL_NAMES),
                    hybrid_shortlist=True,
                    service=service,
                    cache=pss.SkillFacetCache(lambda: self.hermes_home / f"f-{detail}-{max_preloaded}"),
                    clock=lambda: 1_000.0,
                )
                transport = FieldBoundRoutingTransport()
                hook = build_pre_llm_call_hook(
                    enabled=True,
                    configured_candidates=list(CATALOG_250),
                    routing_mode="hosted_sanitized",
                    client_factory=make_client_factory(transport),
                    consumer_mode="load",
                    skill_loader=lambda name, **_: f"# {name}\nBody.",
                    excerpt_loader=lambda name: f"Excerpt for {name}",
                    context_max_chars=lambda: 100_000,
                    predictive_stager=stager,
                    deadline_seconds=5.0,
                    cache_seconds=0.0,
                    two_stage=TwoStageConfig(hosted_detail=detail, max_preloaded_skills=max_preloaded),
                )
                sid = f"s-{detail}-{max_preloaded}"
                stager.resolve_for_turn(sid, soft_case.prior_prompt, CATALOG_250, turn_id="t1", egress_allowed=True)
                stager._stages[sid] = {
                    "top_skill": soft_case.staged_choice,
                    "top_fit": 0.6,
                    "shortlist": list(soft_case.staged_shortlist),
                    "domain_tokens": ["docker", "compose"],
                    "source_seq": stager._turn_seq[sid],
                    "source_turn_id": "t1",
                    "ts": 1_000.0,
                }
                transport.calls.clear()
                response = hook(user_message=soft_case.turn_prompt, session_id=sid, turn_id="t2")
                self.assertEqual(len(transport.calls), expected_requests)
                self.assertLessEqual(transport.calls[0]["offered_count"], pss.MAX_HYBRID_SHORTLIST)
                self.assertEqual(transport.calls[0]["has_snippet_text"], expect_snippets)
                self.assertEqual(response["metadata"]["predictive_skill_stage"]["reason"], "hybrid_shortlist_hit")

        # Without Hermes' redactor, hosted routing fails closed with zero hosted requests.
        egress_redaction._reset_for_tests(None, loaded=True)
        service = _DeferredService()
        stager = pss.PredictiveSkillStager(
            ScriptedStagerJev(choice=soft_case.staged_choice, fit=0.6).factory,
            enabled=lambda: True,
            hybrid_shortlist=True,
            service=service,
            cache=pss.SkillFacetCache(lambda: self.hermes_home / "f-noredact"),
            clock=lambda: 1_000.0,
        )
        transport = FieldBoundRoutingTransport()
        hook = build_pre_llm_call_hook(
            enabled=True,
            configured_candidates=list(CATALOG_250),
            routing_mode="hosted_sanitized",
            client_factory=make_client_factory(transport),
            consumer_mode="load",
            skill_loader=lambda name, **_: f"# {name}",
            predictive_stager=stager,
            cache_seconds=0.0,
            two_stage=TwoStageConfig(hosted_detail=HOSTED_DETAIL_DESCRIPTIONS),
        )
        stager.resolve_for_turn("s-nr", soft_case.prior_prompt, CATALOG_250, turn_id="t1", egress_allowed=True)
        stager._stages["s-nr"] = {
            "top_skill": soft_case.staged_choice,
            "top_fit": 0.6,
            "shortlist": list(soft_case.staged_shortlist),
            "domain_tokens": ["docker", "compose"],
            "source_seq": stager._turn_seq["s-nr"],
            "source_turn_id": "t1",
            "ts": 1_000.0,
        }
        transport.calls.clear()
        denied = hook(user_message=soft_case.turn_prompt, session_id="s-nr", turn_id="t2")
        self.assertEqual(transport.calls, [])
        self.assertEqual(denied["metadata"]["routing_reason"], "redaction_unavailable")

    def test_issue_302_shared_250_skill_recall_and_threshold_controls(self) -> None:
        # 1. Low-confidence Stage-2 top-1 abstention preserves top_candidate without lowering 0.80 gates.
        target = "switchyard-effectiveness-audit"

        def low_conf_transport(payload: dict[str, Any]) -> dict[str, Any]:
            questions = payload["questions"]
            ckey = next(k for k, spec in questions.items() if spec["type"] == "choice")
            criteria = questions[ckey]["criteria"]
            offered = [name for name in criteria if name != "__jev_none_of_these__"]
            pick = target if target in offered else offered[0]
            probs = {name: 0.0 for name in criteria}
            probs[pick] = 0.55 if payload["state"].get("stage") == 2 else 0.90
            probs["__jev_none_of_these__"] = round(1.0 - probs[pick], 6)
            is_stage2 = payload["state"].get("stage") == 2
            return {
                "model": EXPECTED_MODEL,
                "answers": {
                    ckey: {
                        "choice": pick,
                        "confidence": 0.18 if is_stage2 else 0.90,
                        "probabilities": probs,
                    },
                    "needs_skill": {"noul": 0.74 if is_stage2 else 0.90},
                },
                "latency_ms": 20.0,
                "usage": {"total_tokens": 60, "cost": 0.00001},
            }

        with AutomaticSkillRecommender(
            configured_candidates=list(CATALOG_250),
            routing_mode="hosted_sanitized",
            hosted_mode="always",
            adoption_capable=True,
            client_factory=lambda: DecisionClient(api_key="fixture-key", transport=low_conf_transport),
            two_stage=TwoStageConfig(hosted_detail=HOSTED_DETAIL_DESCRIPTIONS),
            cache_seconds=0.0,
        ) as router:
            receipt = build_routing_receipt(
                router.recommend("Audit Switchyard routing and compaction failures")
            )
        self.assertIsNone(receipt["selected"])
        self.assertEqual(receipt["terminal_state"], "hosted_abstention")
        self.assertEqual(receipt["hosted_gate"]["top_candidate"], target)
        self.assertIn("choice_confidence_below_threshold", receipt["hosted_gate"]["reasons"])
        self.assertIn("needs_skill_below_threshold", receipt["hosted_gate"]["reasons"])
        self.assertIn("winning_probability_below_threshold", receipt["hosted_gate"]["reasons"])

        # 2. Names-only Stage-1 vocabulary mismatch (himalaya) misses under names-only vs compact_descriptions.
        vocab_prompt = "Send and read email messages over IMAP and SMTP from terminal"
        names_transport = FieldBoundRoutingTransport()
        compact_transport = FieldBoundRoutingTransport()
        with AutomaticSkillRecommender(
            configured_candidates=list(CATALOG_250),
            routing_mode="hosted_sanitized",
            hosted_mode="always",
            adoption_capable=True,
            client_factory=lambda: DecisionClient(api_key="fixture-key", transport=names_transport),
            two_stage=TwoStageConfig(hosted_detail=HOSTED_DETAIL_NAMES),
            cache_seconds=0.0,
        ) as names_router:
            names_receipt = build_routing_receipt(names_router.recommend(vocab_prompt))
        with AutomaticSkillRecommender(
            configured_candidates=list(CATALOG_250),
            routing_mode="hosted_sanitized",
            hosted_mode="always",
            adoption_capable=True,
            client_factory=lambda: DecisionClient(api_key="fixture-key", transport=compact_transport),
            two_stage=TwoStageConfig(hosted_detail=HOSTED_DETAIL_COMPACT_DESCRIPTIONS),
            cache_seconds=0.0,
        ) as compact_router:
            compact_receipt = build_routing_receipt(compact_router.recommend(vocab_prompt))
        self.assertIsNone(names_receipt["selected"])
        self.assertEqual(compact_receipt["selected"], "himalaya")

        # 3. Rank-25 local shortlist cut vs two-stage full 250-skill catalog + no-fit control.
        broad = "Check whether Hermes Switchyard works. Review the plugin activity report and what needs fixing."
        unrelated = "Review the Hermes desktop plugin activity report."
        for task, single_pass, expected_sel, expected_offered in (
            (broad, True, None, 24),
            (broad, False, target, 250),
            (unrelated, True, None, 23),
            (unrelated, False, None, 249),
        ):
            with self.subTest(task=task, single_pass=single_pass):
                transport = FieldBoundRoutingTransport(
                    semantic_target=None if task == unrelated else target,
                    force_no_fit=(task == unrelated),
                )
                with AutomaticSkillRecommender(
                    configured_candidates=list(CATALOG_250),
                    routing_mode="hosted_sanitized",
                    hosted_mode="always",
                    adoption_capable=True,
                    client_factory=lambda: DecisionClient(api_key="fixture-key", transport=transport),
                    two_stage=TwoStageConfig(single_pass=single_pass),
                    cache_seconds=0.0,
                ) as router:
                    rec = build_routing_receipt(router.recommend(task))
                self.assertEqual(rec["selected"], expected_sel)
                self.assertEqual(rec["offered_count"], expected_offered)


class NativeHermes250SkillIntegrationTests(HermesHomeTestCase):
    """Real pinned Hermes schema, skills_list discovery, redaction, and register() hooks."""

    def setUp(self) -> None:
        super().setUp()
        hermes_switchyard.reset_runtime_status()
        self.addCleanup(hermes_switchyard.reset_runtime_status)
        clear_skill_discovery_cache()
        self.addCleanup(clear_skill_discovery_cache)
        egress_redaction._reset_for_tests()
        self.addCleanup(egress_redaction._reset_for_tests)

    def test_pinned_hermes_manifest_discovery_and_hybrid_staging_flow(self) -> None:
        try:
            from ruamel.yaml import YAML
        except ModuleNotFoundError as exc:
            if exc.name in {"ruamel", "ruamel.yaml"}:
                self.skipTest(f"ruamel.yaml is unavailable on this host: {exc}")
            raise
        try:
            import agent.redact  # noqa: F401
            from hermes_cli.plugins_manifest import validate_config_schema
            from hermes_cli.plugins_settings.fields import plugin_settings_fields
            from tools.skills_tool import skills_list
        except ModuleNotFoundError as exc:
            if exc.name in {
                "agent",
                "agent.redact",
                "hermes_cli",
                "hermes_cli.plugins_manifest",
                "hermes_cli.plugins_settings",
                "hermes_cli.plugins_settings.fields",
                "tools",
                "tools.skills_tool",
            }:
                self.skipTest(f"Pinned native Hermes runtime is unavailable on this host: {exc}")
            raise

        manifest = YAML(typ="safe").load((ROOT / "plugin.yaml").read_text(encoding="utf-8"))
        schema = manifest["config_schema"]
        self.assertEqual(validate_config_schema("hermes-switchyard", schema, {}), [])
        self.assertEqual(
            validate_config_schema(
                "hermes-switchyard",
                schema,
                {"predictive_skill_staging_hybrid_shortlist": True},
            ),
            [],
        )
        with mock.patch("hermes_cli.config.load_config_readonly", return_value={}), mock.patch(
            "hermes_cli.config.get_env_value", return_value=""
        ):
            by_key = {f["key"]: f for f in plugin_settings_fields("hermes-switchyard", ROOT)}
        hybrid_field = by_key["predictive_skill_staging_hybrid_shortlist"]
        self.assertEqual(hybrid_field["type"], "boolean")
        self.assertIs(hybrid_field["default"], False)

        # Populate 250 real SKILL.md files in the disposable HERMES_HOME.
        skills_dir = self.hermes_home / "skills"
        for item in CATALOG_250:
            sdir = skills_dir / item["name"]
            sdir.mkdir(parents=True, exist_ok=True)
            (sdir / "SKILL.md").write_text(
                f"---\nname: {item['name']}\ndescription: {item['description']}\n---\n# {item['name']}\nSynthetic guide.\n",
                encoding="utf-8",
            )
        discovered_raw = skills_list()
        self.assertIn("docker-management", discovered_raw)

        soft_case = next(c for c in MULTI_TURN_250_CASES if c.case_id == "soft_pivot_adjacent_specialist")
        transport = FieldBoundRoutingTransport()
        stager_jev = ScriptedStagerJev(choice=soft_case.staged_choice, fit=0.6)

        ctx = _HookContext(
            {
                "predictive_field_projection": False,
                "cache_locked_compaction": False,
                "predictive_skill_staging": True,
                "predictive_skill_staging_hybrid_shortlist": True,
                "automatic_skill_recommendation": True,
                "automatic_skill_mandatory_skills": [],
                "automatic_skill_cache_seconds": 0.0,
            }
        )

        def fake_client_factory():
            # Route both stager background calls and foreground routing calls cleanly offline.
            class _DualClient:
                def __init__(self) -> None:
                    self._delegate = DecisionClient(api_key="fixture-key", transport=transport)

                def decide(self, state: Any, questions: Any, *, public_or_sanitized_data_ack: bool = True) -> dict[str, Any]:
                    if "turn_summary" in (state or {}) or any(k.startswith("s0_") for k in questions):
                        return stager_jev.decide(
                            state, questions, public_or_sanitized_data_ack=public_or_sanitized_data_ack
                        )
                    return self._delegate.decide(
                        state, questions, public_or_sanitized_data_ack=public_or_sanitized_data_ack
                    )

                def close(self) -> None:
                    self._delegate.close()

            return _DualClient()

        with mock.patch.object(hermes_switchyard, "_load_skill_context", self._real_skill_loader), mock.patch.object(
            hermes_switchyard, "_secret", return_value="fixture-key"
        ), mock.patch.object(
            hermes_switchyard, "DecisionClient", side_effect=lambda *a, **kw: fake_client_factory()
        ), mock.patch.dict(os.environ, {"HERMES_HOME": str(self.hermes_home)}):
            hermes_switchyard.register(ctx)
            self.addCleanup(lambda: [cb() for cb in ctx.unload])
            stager = ctx.hooks["on_skill_lifecycle"][0].__self__
            self.addCleanup(stager.close)
            self.assertTrue(stager.hybrid_shortlist)
            pre_hook = ctx.hooks["pre_llm_call"][0]
            post_hook = next(fn for fn in ctx.hooks["post_llm_call"] if fn.__self__ is stager)

            # Turn 1: real skills_list() discovers 250 SKILL.md files (operations skill guarded -> 249 candidates).
            t1 = pre_hook(user_message=soft_case.prior_prompt, session_id="native-s1", turn_id="t1")
            self.assertEqual(t1["metadata"]["candidate_count"], 249)
            post_hook(session_id="native-s1", user_message=soft_case.prior_prompt, turn_id="t1")
            deadline = time.monotonic() + 5.0
            while "native-s1" not in stager._stages and time.monotonic() < deadline:
                threading.Event().wait(0.01)
            self.assertIn("native-s1", stager._stages)

            # Seed deterministic 8-skill shortlist and verify Turn 2 soft pivot uses hybrid shortlist.
            stager._stages["native-s1"]["shortlist"] = list(soft_case.staged_shortlist)
            stager._stages["native-s1"]["top_fit"] = 0.60
            transport.calls.clear()
            t2 = pre_hook(user_message=soft_case.turn_prompt, session_id="native-s1", turn_id="t2")

        stage_meta = t2["metadata"]["predictive_skill_stage"]
        self.assertEqual(stage_meta["mode"], "shortlist")
        self.assertEqual(stage_meta["reason"], "hybrid_shortlist_hit")
        self.assertEqual(stage_meta["fallback_reason"], "outside_outscored")
        self.assertLessEqual(stage_meta["narrowed_count"], pss.MAX_HYBRID_SHORTLIST)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(t2["metadata"]["skill_recommendation"]["selected"], "container-healthcheck")
        self.assertEqual(t2["metadata"]["skill_recommendation"]["status"], "loaded")
        self.assertIn("Synthetic guide.", t2["context"])

        stats = receipt_history.compute_stats(receipt_history.read_history(session_id="native-s1"))
        self.assertEqual(stats["staging"]["hybrid_shortlist_hits"], 1)
        self.assertEqual(stats["staging"]["by_fallback_reason"], {"outside_outscored": 1})


if __name__ == "__main__":
    unittest.main()
