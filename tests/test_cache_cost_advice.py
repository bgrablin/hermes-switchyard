"""Offline replay of local input estimates and the sub-16K effort change."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from hermes_switchyard import egress_redaction
from hermes_switchyard.desktop_model_apply import ApprovedModelDesktopOfferManager
from hermes_switchyard.effort_capabilities import EffortLookupPort
from hermes_switchyard.host_compat import host_local_model_pricing
from hermes_switchyard.model_policy import build_registry_pricing_lookup, recommend_approved_model
from hermes_switchyard.reasoning_effort_adapter import (
    CACHE_COST_PROTECTED_REASON,
    WARM_CACHE_LATCHED_REASON,
    ReasoningEffortController,
    build_effort_record,
    last_receipt,
    validate_effort_record,
)
from hermes_switchyard.routing import route_model
from scripts.ci.check_native_tool_invocation import _SyntheticConnection
from tests.test_desktop_model_apply import _FakeDesktopContext
from tests.test_model_policy import FakeClient as FitClient
from tests.test_reasoning_effort_adapter import FakeClient as EffortClient, capture_turn
from tests.test_reasoning_effort_user_cap import OPUS, Env, opus_request, sent_effort

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 15, tzinfo=timezone.utc)
VALID_UNTIL = "2099-12-31T00:00:00Z"
MODEL = "openai/gpt-6.2-sol"
ROUTE = {
    "provider": "nous",
    "model": MODEL,
    "api_mode": "chat_completions",
    "base_url": "https://inference-api.nousresearch.com/v1",
}
SESSION = "cache-cost-fixture"
HIGH_TASK = "Investigate the flaky upload test and find the root cause"
LOW_TASK = "status ping"
HOT_RATE = {"unit": "usd_per_1m_tokens", "input": 3, "cache_read": 0.3}
COLD_RATE = {"unit": "usd_per_1m_tokens", "input": 1}
CONTEXT = {
    "current_candidate_id": "warm",
    "cache_phase": "warm",
    "age_seconds": 3,
    "cached_tokens": 10_000,
    "uncached_input_tokens": 0,
}


def registry():
    return [
        {
            "id": "warm", "provider": "anthropic", "model": "claude-sonnet-4-6", "account": "fixture",
            "description": "A qualified text model", "approved": True, "cost": 1, "pricing": dict(HOT_RATE),
            "tool_capabilities": ["terminal"], "data_classes_allowed": ["public"], "context_limit": 50_000,
        },
        {
            "id": "cold", "provider": "anthropic", "model": "claude-haiku-4-5", "account": "fixture",
            "description": "A second qualified text model", "approved": True, "cost": 0, "pricing": dict(COLD_RATE),
            "tool_capabilities": ["terminal"], "data_classes_allowed": ["public"], "context_limit": 50_000,
        },
    ]


def effort_rate_registry():
    # The rate is a synthetic input for deterministic replay, independent of the provider's tariffs.
    return [{
        "id": "effort-fixture", "account": "fixture", "approved": True, "cost": 1,
        "model": MODEL, "provider": "nous", "base_url": ROUTE["base_url"],
        "pricing": {"unit": "usd_per_1m_tokens", "input": 2.5, "cache_read": 0.6},
    }]


def request(effort="high", *, followup=False):
    messages = [
        {"role": "system", "content": "Synthetic stable system prefix."},
        {"role": "user", "content": HIGH_TASK},
    ]
    if followup:
        messages += [{"role": "assistant", "content": "Synthetic response."}, {"role": "user", "content": LOW_TASK}]
    return {
        "model": MODEL,
        "messages": messages,
        "extra_body": {"session_id": SESSION, "reasoning": {"enabled": True, "effort": effort}},
    }


def nous_effort(payload):
    return payload["extra_body"]["reasoning"]["effort"]


class ModelRoutingCacheAdviceTests(unittest.TestCase):
    def recommend(self, **changes):
        kwargs = dict(
            task="Public repository analysis", requirements={}, registry=registry(),
            registry_version="fixture", valid_until=VALID_UNTIL, now=NOW, client=FitClient(),
            public_or_sanitized_data_ack=True, cache_cost_protection=True, cache_context=CONTEXT,
            trusted_cache_context=True,
        )
        kwargs.update(changes)
        return recommend_approved_model(**kwargs)

    def test_mixed_units_match_equal_units_with_identical_jev_input(self):
        client = FitClient()
        expected = self.recommend(client=client)
        choices = registry()
        choices[0]["pricing"] = {"unit": "usd_per_token", "input": 0.000003, "cache_read": 0.0000003}
        choices[1]["pricing"] = {"unit": "usd_per_1k_tokens", "input": 0.001}
        mixed = self.recommend(registry=choices, client=client)
        self.assertEqual(mixed, expected)
        self.assertEqual(client.calls[0], client.calls[1])
        outbound = json.dumps(client.calls[0])
        for field in ("cache_context", "cache_read", "pricing", "claude-sonnet", "account"):
            self.assertNotIn(field, outbound)
        self.assertEqual(mixed["selected"], "warm")
        self.assertEqual(mixed["recommendation"]["id"], "warm")
        self.assertEqual(mixed["alternative_recommendation"]["id"], "cold")
        self.assertIs(mixed["applied"], False)
        advice = mixed["cache_advice"]
        self.assertTrue(advice["estimate_only"])
        self.assertEqual(advice["evidence_source"], "trusted_caller_cache_context")
        self.assertEqual(
            (advice["warm_prefix_cost"], advice["cold_prefix_cost"], advice["incremental_cold_input_cost"]),
            (0.003, 0.01, 0.007),
        )

    def test_plain_tool_claim_cannot_change_recommendation_and_opt_out_preserves_result(self):
        result = self.recommend(trusted_cache_context=False)
        self.assertEqual(result["selected"], "cold")
        self.assertIs(result["applied"], False)
        self.assertNotIn("alternative_recommendation", result)
        self.assertEqual(result["cache_advice"]["evidence_source"], "caller_supplied_cache_context")
        self.assertFalse(result["cache_advice"]["protected"])
        self.assertEqual(result["cache_advice"]["reason"], "caller_estimate_only")
        self.assertEqual(result["cache_advice"]["incremental_cold_input_cost"], 0.007)
        off = self.recommend(cache_cost_protection=False)
        self.assertEqual(off, self.recommend(cache_context=None, cache_cost_protection=False))
        self.assertEqual(off["selected"], "cold")
        self.assertNotIn("cache_advice", off)

    def test_desktop_offer_binds_only_the_approved_recommendation(self):
        result = self.recommend(trusted_cache_context=False)
        alternative = {"id": "unapproved", "model": "unapproved-model", "provider": "custom", "account": "fixture"}
        ctx = _FakeDesktopContext({
            "approved_model_desktop_apply": True,
            "approved_model_registry": registry(),
            "approved_model_registry_version": "fixture",
            "approved_model_registry_valid_until": VALID_UNTIL,
        })
        manager = ApprovedModelDesktopOfferManager(ctx, now_fn=lambda: NOW)
        self.addCleanup(manager.close)
        self.assertTrue(manager.publish_recommendation({
            **result,
            "alternative_selected": alternative["id"],
            "alternative_recommendation": alternative,
            "desktop_advisory_note": "Estimated input cost.",
        }, session_id=SESSION))
        _, _, offer = ctx.emitted[0]
        expected = result["recommendation"]
        self.assertEqual(offer["candidate_id"], expected["id"])
        self.assertEqual(offer["model"], expected["model"])
        self.assertEqual(offer["note"], "Estimated input cost.")
        self.assertNotIn("unapproved", json.dumps(offer))
        refused = manager.authorize_apply({**offer, **alternative}, session_id=SESSION)
        self.assertEqual(refused["reason"], "offer_payload_mismatch")
        allowed = manager.authorize_apply(offer, session_id=SESSION)
        self.assertTrue(allowed["authorized"])
        self.assertEqual(allowed["config_set_value"], f"{expected['model']} --provider {expected['provider']} --session")
        self.assertIs(result["applied"], False)

    def test_fit_and_existing_policy_gates_still_control_warm_eligibility(self):
        for overrides, requirements in (
            ({"approved": False}, {}),
            ({}, {"budget": 0.5}),
            ({"tool_capabilities": []}, {"tool_capabilities": ["terminal"]}),
            ({"context_limit": 20_000}, {"context_limit": 30_000}),
            ({"data_classes_allowed": []}, {"data_classes": ["public"]}),
        ):
            with self.subTest(overrides=overrides, requirements=requirements):
                choices = registry()
                choices[0].update(overrides)
                result = self.recommend(registry=choices, requirements=requirements)
                self.assertEqual(result["selected"], "cold")
                self.assertEqual(result["cache_advice"]["reason"], "current_not_qualified")

        class LowFirstFit(FitClient):
            def decide(self, *args, **kwargs):
                answer = super().decide(*args, **kwargs)
                answer["answers"]["fit_0"]["noul"] = 0.1
                return answer

        result = self.recommend(client=LowFirstFit())
        self.assertEqual(result["selected"], "cold")
        self.assertEqual(result["cache_advice"]["reason"], "current_not_qualified")
        self.assertEqual(self.recommend(valid_until="2026-01-01T00:00:00Z")["status"], "stale_registry")

    def test_cache_size_and_uncached_input_change_the_tradeoff(self):
        for cached, uncached, choice, reason in (
            (0, 0, "cold", "zero_cached_tokens"),
            (300, 0, "cold", "below_min_incremental_cost"),
            (3_502, 0, "warm", "warm_prefix_cost_protected"),
            (10_000, 4_000, "cold", "no_cold_input_penalty"),
        ):
            with self.subTest(cached=cached, uncached=uncached):
                result = self.recommend(cache_context={**CONTEXT, "cached_tokens": cached, "uncached_input_tokens": uncached})
                self.assertEqual(result["selected"], choice)
                self.assertEqual(result["cache_advice"]["reason"], reason)
        tiered = registry()
        tiered[1]["pricing"].update(tier_threshold_tokens=9_000, input_above=2)
        self.assertEqual(self.recommend(registry=tiered)["cache_advice"]["cold_prefix_cost"], 0.02)

    def test_cache_evidence_must_still_be_fresh_after_scoring(self):
        for age, ttl, elapsed, expected in (
            (299, 300, 0.5, "warm"),
            (299, 300, 2, "cold"),
            (299, 3600, 1, "cold"),
            (4.5, 5, 0.5, "cold"),
        ):
            with self.subTest(age=age, ttl=ttl, elapsed=elapsed), mock.patch("time.monotonic", return_value=10) as clock:
                class TimedClient(FitClient):
                    def decide(self, *args, **kwargs):
                        clock.return_value += elapsed
                        return super().decide(*args, **kwargs)

                result = self.recommend(
                    client=TimedClient(), deadline_seconds=10,
                    cache_context={**CONTEXT, "age_seconds": age, "ttl_seconds": ttl},
                )
                self.assertEqual(result["selected"], expected)
                self.assertIs(result["applied"], False)
                self.assertEqual(result["request_count"], 1)
                if expected == "cold":
                    self.assertEqual(result["cache_advice"]["reason"], "stale_cache_context")
                    self.assertFalse(result["cache_advice"]["protected"])
                    self.assertNotIn("incremental_cold_input_cost", result["cache_advice"])
                    self.assertNotIn("alternative_selected", result)

    def test_unavailable_prefix_evidence_leaves_normal_advice(self):
        for evidence, reason in (
            (None, "no_cache_evidence"),
            ({"current_candidate_id": "warm", "cached_tokens": 10_000}, "cache_context_incomplete"),
            ({**CONTEXT, "age_seconds": 300, "ttl_seconds": 3600}, "stale_cache_context"),
            ({**CONTEXT, "age_seconds": 5, "ttl_seconds": 5}, "stale_cache_context"),
            ({**CONTEXT, "cache_phase": "cold"}, "cache_phase_cold"),
            ({**CONTEXT, "cache_phase": "unknown"}, "cache_phase_unknown"),
            ({**CONTEXT, "current_candidate_id": "unapproved"}, "current_not_qualified"),
        ):
            with self.subTest(evidence=evidence):
                result = self.recommend(cache_context=evidence)
                self.assertEqual(result["selected"], "cold")
                self.assertEqual(result["cache_advice"]["reason"], reason)
                self.assertNotIn("incremental_cold_input_cost", result["cache_advice"])

    def test_sparse_rates_and_zero_are_distinct_from_missing_or_included_rates(self):
        choices = registry()
        del choices[0]["pricing"]["input"]
        self.assertEqual(self.recommend(registry=choices)["selected"], "warm")
        suffix = self.recommend(registry=choices, cache_context={**CONTEXT, "uncached_input_tokens": 10})
        self.assertEqual(suffix["selected"], "cold")
        self.assertEqual(suffix["cache_advice"]["incremental_cold_input_cost"], 0.007)
        self.assertNotIn("net_input_cost_delta", suffix["cache_advice"])
        no_suffix = {key: value for key, value in CONTEXT.items() if key != "uncached_input_tokens"}
        self.assertEqual(self.recommend(cache_context=no_suffix)["cache_advice"]["reason"], "prefix_estimate_only")
        choices[0]["pricing"]["cache_read"] = 0
        free_read = self.recommend(registry=choices)["cache_advice"]
        self.assertEqual(free_read["warm_prefix_cost"], 0)
        del choices[0]["pricing"]["cache_read"]
        self.assertEqual(self.recommend(registry=choices)["cache_advice"]["reason"], "insufficient_rate_data")
        choices = registry()
        choices[1]["pricing"] = {"unit": "unknown"}
        self.assertEqual(self.recommend(registry=choices)["cache_advice"]["reason"], "missing_model_rate")
        self.assertEqual(self.recommend(registry=choices, cache_cost_protection=False)["selected"], "cold")
        choices[1].update(provider="openai-codex", pricing=None)
        self.assertEqual(self.recommend(registry=choices)["cache_advice"]["reason"], "missing_model_rate")
        choices[1].update(provider="custom", model="synthetic-model")
        self.assertEqual(self.recommend(registry=choices)["cache_advice"]["reason"], "missing_model_rate")
        choices[1].update(model=choices[0]["model"], provider=choices[0]["provider"])
        self.assertEqual(self.recommend(registry=choices)["cache_advice"]["reason"], "cache_reuse_unknown")

    def test_credit_units_convert_but_different_currencies_do_not(self):
        choices = registry()
        choices[0]["pricing"] = {"unit": "credits_per_1k_tokens", "input": 0.003, "cache_read": 0.0003}
        self.assertEqual(self.recommend(registry=choices)["cache_advice"]["reason"], "incompatible_price_units")
        choices[1]["pricing"] = {"unit": "credits_per_1m_tokens", "input": 1}
        advice = self.recommend(registry=choices)["cache_advice"]
        self.assertEqual((advice["currency"], advice["net_input_cost_delta"]), ("credits", 0.007))

    def test_malformed_evidence_is_rejected_before_jev_and_consent_still_applies(self):
        client = FitClient()
        for extra in ({"cached_tokens": -1}, {"cached_tokens": True}, {"age_seconds": float("nan")},
                      {"ttl_seconds": 0}, {"trusted_cache_context": True}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.recommend(cache_context={**CONTEXT, **extra}, client=client)
        with self.assertRaises(PermissionError):
            route_model(task="Public fixture", candidates=registry(), requirements={}, client=client,
                        cache_cost_protection=True, cache_context=CONTEXT, public_or_sanitized_data_ack=False)
        self.assertEqual(client.calls, [])

    def test_registry_price_requires_single_current_approved_route(self):
        for rows, valid, version in (
            (effort_rate_registry(), "2000-01-01T00:00:00Z", "fixture"),
            (effort_rate_registry(), VALID_UNTIL, ""),
            ([{**effort_rate_registry()[0], "base_url": "https://example.invalid/v1"}], VALID_UNTIL, "fixture"),
            (effort_rate_registry() + [{**effort_rate_registry()[0], "id": "other", "pricing": None}],
             VALID_UNTIL, "fixture"),
        ):
            lookup = build_registry_pricing_lookup(rows, valid_until=valid, registry_version=version)
            self.assertIsNone(lookup("nous", MODEL, ROUTE["base_url"]) if lookup is not None else None)


class EffortReplayTests(unittest.TestCase):
    def setUp(self):
        egress_redaction._reset_for_tests(lambda text: text, loaded=True)
        self.addCleanup(egress_redaction._reset_for_tests)
        self.now = 10.0

    def controller(self, enabled=True, *, priced=True):
        client = EffortClient(choice="low")
        lookup = build_registry_pricing_lookup(
            effort_rate_registry(), valid_until=VALID_UNTIL, registry_version="fixture",
        ) if priced else None
        controller = ReasoningEffortController(
            client_factory=lambda: client, session_env=Env(),
            capability_lookup=EffortLookupPort(declared_route_efforts=lambda *_: ("low", "medium", "high")),
            cache_cost_protection=enabled, pricing_lookup=lookup, clock=lambda: self.now,
        )
        self.addCleanup(controller.close)
        return controller, client

    def send(self, controller, payload, turn, request_id, *, text=None, route=ROUTE):
        if text is not None:
            capture_turn(controller, text, session_id=SESSION, task_id=SESSION, turn_id=turn)
        result = controller.on_llm_request(
            payload, session_id=SESSION, task_id=SESSION, turn_id=turn, api_request_id=request_id, **route,
        )
        if route["provider"] == "nous":
            return nous_effort(result["request"] if result else payload)
        return sent_effort(payload, result)

    def usage(self, controller, reads, *, request_id="r1", route=ROUTE, session=SESSION):
        controller.build_post_api_request_hook()(
            api_request_id=request_id, session_id=session, **route,
            usage=None if reads is None else {"cache_read_tokens": reads, "cache_write_tokens": 0},
        )

    def test_short_warm_sub16k_and_existing_16k_latch_replay(self):
        for reads, stock, opted_in in (
            (0, "low", "low"), (300, "low", "low"), (1_046, "low", "low"),
            (3_502, "low", "high"), (16_000, "high", "high"), (22_000, "high", "high"),
        ):
            for enabled, expected in ((False, stock), (True, opted_in)):
                with self.subTest(reads=reads, enabled=enabled):
                    controller, client = self.controller(enabled)
                    self.assertEqual(self.send(controller, request(), "t1", "r1", text=HIGH_TASK), "high")
                    self.usage(controller, reads)
                    self.assertEqual(self.send(controller, request(followup=True), "t2", "r2", text=LOW_TASK), expected)
                    receipt = last_receipt()
                    if reads >= 16_000:
                        self.assertEqual(receipt["reason_code"], WARM_CACHE_LATCHED_REASON)
                        self.assertFalse(client.calls)
                    elif reads == 3_502 and enabled:
                        self.assertEqual(receipt["reason_code"], CACHE_COST_PROTECTED_REASON)
                        self.assertEqual(receipt["cache_advice"]["incremental_cold_input_cost"], 0.0066538)
                        record = build_effort_record(receipt, now=NOW)
                        self.assertTrue(validate_effort_record(record))
                        self.assertNotIn("cache_advice", record)
                        self.assertNotIn("Synthetic stable system prefix", json.dumps(receipt))
                    else:
                        self.assertEqual(expected, "low")

    def test_timeout_preserves_wire_and_uses_subsequent_model_usage(self):
        for case in ("matched", "cached_unchanged", "no_usage", "wrong_request", "opted_out"):
            with self.subTest(case=case):
                controller, client = self.controller(enabled=case != "opted_out")
                client.error = TimeoutError()
                capture_turn(controller, session_id=SESSION, task_id=SESSION, turn_id="t1")
                payload = request()
                attempts = ("r1", "retry") if case == "cached_unchanged" else ("r1",)
                for request_id in attempts:
                    result = controller.on_llm_request(
                        payload, session_id=SESSION, task_id=SESSION, turn_id="t1", api_request_id=request_id, **ROUTE,
                    )
                    self.assertIsNone(result)
                    self.assertEqual(payload, request())
                    receipt = last_receipt()
                    reason = "cached_unchanged" if request_id == "retry" else "kept_requested_on_jev_timeout"
                    self.assertEqual(receipt["reason_code"], reason)
                    self.assertEqual(receipt["effort"], "high")
                    self.assertFalse(receipt["applied"])
                    self.assertFalse(any(key.startswith("_") for key in receipt))
                    self.assertNotIn("Synthetic stable system prefix", json.dumps(receipt))
                if case != "no_usage":
                    self.usage(controller, 3_502, request_id="other" if case == "wrong_request" else attempts[-1])
                followup = self.send(controller, request(followup=True), "t2", "r2", text="thanks")
                self.assertEqual(len(client.calls), 1)
                if case in ("matched", "cached_unchanged"):
                    self.assertEqual(followup, "high")
                    self.assertEqual(last_receipt()["reason_code"], CACHE_COST_PROTECTED_REASON)
                    self.assertEqual(last_receipt()["cache_advice"]["incremental_cold_input_cost"], 0.0066538)
                else:
                    self.assertEqual(followup, "low")

    def test_pinned_and_delegated_high_requests_do_not_capture_prefixes(self):
        for pinned in (True, False):
            with self.subTest(pinned=pinned):
                controller, client = self.controller()
                if pinned:
                    controller.set_mode("pinned", session_id=SESSION)
                with mock.patch("hermes_switchyard.reasoning_effort_adapter.prompt_prefix") as fingerprint:
                    result = controller.on_llm_request(
                        request(), session_id=SESSION, task_id=SESSION if pinned else "child",
                        turn_id="t1", api_request_id="r1", **ROUTE,
                    )
                self.assertIsNone(result)
                self.assertFalse(client.calls)
                fingerprint.assert_not_called()
                self.usage(controller, 3_502)
                if pinned:
                    controller.set_mode("auto", session_id=SESSION)
                self.assertEqual(self.send(controller, request(followup=True), "t2", "r2", text="thanks"), "low")

    def test_missing_stale_changed_or_unmatched_read_does_not_hold(self):
        for case in (
            "unpriced", "stale", "missing", "other_session", "other_route", "different_prefix",
            "different_tools", "different_affinity", "different_wire_model", "no_new_usage", "pinned",
        ):
            with self.subTest(case=case):
                self.now = 10.0
                controller, _ = self.controller(priced=case != "unpriced")
                self.send(controller, request(), "t1", "r1", text=HIGH_TASK)
                self.usage(
                    controller, None if case == "missing" else 3_502,
                    session="other-session" if case == "other_session" else SESSION,
                    route={**ROUTE, "base_url": "https://example.invalid/v1"} if case == "other_route" else ROUTE,
                )
                if case == "no_new_usage":
                    self.send(controller, request(), "t1", "r2")
                if case == "stale":
                    self.now += 300
                payload = request(followup=True)
                if case == "different_prefix":
                    payload["messages"][0]["content"] = "Replaced prefix."
                if case == "different_tools":
                    payload["tools"] = [{"type": "function", "function": {"name": "example"}}]
                if case == "different_affinity":
                    payload["extra_body"]["session_id"] = "different-affinity"
                if case == "different_wire_model":
                    payload["model"] = "different-model"
                if case == "pinned":
                    controller.set_mode("pinned", session_id=SESSION)
                expected = "high" if case == "pinned" else "low"
                self.assertEqual(self.send(controller, payload, "t2", "r3", text=LOW_TASK), expected)
                self.assertNotEqual(last_receipt()["reason_code"], CACHE_COST_PROTECTED_REASON)

    def test_lowered_operator_cap_and_other_provider_remain_unmodified(self):
        controller, _ = self.controller()
        self.send(controller, request(), "t1", "r1", text=HIGH_TASK)
        self.usage(controller, 3_502)
        self.assertEqual(self.send(controller, request("low", followup=True), "t2", "r2", text=LOW_TASK), "low")
        controller, _ = self.controller()
        self.send(controller, opus_request("high"), "t1", "r1", text=HIGH_TASK, route=OPUS)
        self.usage(controller, 3_502, route=OPUS)
        self.assertEqual(self.send(controller, opus_request("high"), "t2", "r2", text=LOW_TASK, route=OPUS), "low")

    def test_same_turn_failure_recovery_does_not_reask_after_success(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                controller, client = self.controller(enabled)
                tool_hook = controller.build_post_tool_call_hook()
                self.assertEqual(self.send(controller, request(), "t1", "r1", text=LOW_TASK), "low")
                tool_hook(tool_name="terminal", status="error", error_message="exit 1", session_id=SESSION, task_id=SESSION)
                self.assertEqual(self.send(controller, request(), "t1", "r2"), "high")
                self.usage(controller, 3_502, request_id="r2")
                calls = len(client.calls)
                tool_hook(tool_name="terminal", result='{"ok": true}', session_id=SESSION, task_id=SESSION)
                self.assertEqual(self.send(controller, request(), "t1", "r3"), "high")
                self.assertEqual(len(client.calls), calls)
                self.assertFalse(last_receipt()["jev_called"])


class NativeHermesCacheContracts(unittest.TestCase):
    def test_pinned_dispatch_estimates_and_real_usage_hook_protects_matched_request(self):
        try:
            from hermes_cli import config as hermes_config
            from hermes_cli import plugins as hermes_plugins
            from hermes_cli.middleware import apply_llm_request_middleware
            from tools.registry import registry as host_registry
        except ModuleNotFoundError as exc:
            if exc.name not in {"hermes_cli", "tools"}:
                raise
            if os.environ.get("SWITCHYARD_REQUIRE_HERMES") == "1":
                raise
            self.skipTest("Native Hermes runtime unavailable")

        candidates = registry()
        for candidate in candidates:
            candidate.pop("pricing")  # use the real Hermes snapshots
        settings = {
            "approved_model_registry": candidates + effort_rate_registry(),
            "approved_model_registry_version": "native-fixture",
            "approved_model_registry_valid_until": VALID_UNTIL,
            "cache_cost_protection": True,
            "adaptive_reasoning_effort": True,
        }
        config = {
            "plugins": {"entries": {"hermes-switchyard": {"enabled": True, "settings": settings}}},
            "providers": {
                "nous": {"base_url": ROUTE["base_url"], "models": {MODEL: {"reasoning_efforts": ["low", "medium", "high"]}}},
            },
        }
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            stage = root / "plugins" / "hermes-switchyard"
            stage.mkdir(parents=True)
            for filename in ("plugin.yaml", "__init__.py"):
                shutil.copy2(ROOT / filename, stage)
            shutil.copytree(ROOT / "hermes_switchyard", stage / "hermes_switchyard", ignore=shutil.ignore_patterns("__pycache__"))
            connection = _SyntheticConnection()
            with (
                mock.patch.dict(os.environ, {"HOME": temp, "USERPROFILE": temp, "HERMES_HOME": str(root / "hermes")}),
                mock.patch.object(hermes_plugins, "load_config_readonly", return_value=config),
                mock.patch.object(hermes_config, "load_config_readonly", return_value=config),
                mock.patch("agent.secret_scope.get_secret", side_effect={"OPENROUTER_API_KEY": "fixture-only"}.get),
                mock.patch("socket.socket.connect", side_effect=AssertionError("unexpected external connection")),
                mock.patch("socket.getaddrinfo", side_effect=AssertionError("unexpected DNS lookup")),
                mock.patch("http.client.HTTPSConnection", return_value=connection),
            ):
                manager = hermes_plugins.PluginManager()
                manifest, = manager._scan_directory(stage.parent, source="project")
                manager._load_plugin(manifest)
                try:
                    with mock.patch.object(hermes_plugins, "_delivery_manager", return_value=manager):
                        self.verify_native_model_tools(manager, host_registry)
                        self.verify_native_effort(manager, apply_llm_request_middleware)
                finally:
                    manager.unload(manifest.key or manifest.name)
            self.assertEqual(len(connection.requests), 2)
            self.assertNotIn("cache_context", json.dumps(connection.requests))
            self.assertNotIn("cache_read", json.dumps(connection.requests))

    def verify_native_model_tools(self, manager, host_registry):
        result = json.loads(host_registry.dispatch(
            "jev_model_route_approved",
            {"task": "Public fixture", "cache_context": CONTEXT, "requirements": {"tool_capabilities": ["terminal"]}},
            scope=manager.scope_key, session_id=SESSION,
        ))
        self.assertEqual(result.get("status"), "selected", result.get("error"))
        self.assertEqual(result["selected"], "cold")
        self.assertEqual(result["recommendation"]["id"], "cold")
        self.assertIs(result["applied"], False)
        self.assertNotIn("alternative_recommendation", result)
        advice = result["cache_advice"]
        self.assertEqual(advice["reason"], "caller_estimate_only")
        self.assertEqual(advice["rate_sources"]["current"], "host_official_docs_snapshot")
        self.assertEqual(advice["incremental_cold_input_cost"], 0.007)
        self.assertIsNone(host_local_model_pricing("anthropic", "claude-sonnet-4-6", "https://example.invalid"))
        self.assertIsNone(host_local_model_pricing("openai-codex", "gpt-5.6-sol-900k"))

        generic = json.loads(host_registry.dispatch(
            "jev_model_route",
            {"task": "Public fixture", "cache_context": CONTEXT, "requirements": {},
             "candidates": [{key: value for key, value in row.items() if key != "account"} for row in registry()]},
            scope=manager.scope_key, session_id=SESSION,
        ))
        self.assertEqual(generic["selected"], "cold")
        self.assertIs(generic["applied"], False)
        self.assertNotIn("alternative_selected", generic)
        self.assertEqual(generic["cache_advice"]["rate_sources"]["current"], "caller_supplied_pricing")

    def verify_native_effort(self, manager, middleware):
        from agent.api_request_hooks import ApiRequestHooksMixin
        from agent.transports import get_transport
        from agent.turn_response_intake import _fire_post_api_request_hook
        from hermes_cli import plugins as hermes_plugins

        # The offline runner disables bundled discovery. Load the pinned Nous
        # profile directly and keep its registration local to this test.
        bundled = Path(hermes_plugins.__file__).resolve().parents[1] / "plugins"
        profile_file = bundled / "model-providers" / "nous" / "__init__.py"
        spec = spec_from_file_location("switchyard_test_nous_profile", profile_file)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = module_from_spec(spec)
        with mock.patch("providers.register_provider") as register:
            spec.loader.exec_module(module)
        register.assert_called_once()
        profile = register.call_args.args[0]
        transport = get_transport(ROUTE["api_mode"])

        def build_payload(followup=False):
            messages = request(followup=followup)["messages"]
            if followup:
                messages[-1]["content"] = "thanks"
            return transport.build_kwargs(
                MODEL, messages,
                provider_profile=profile, provider_name=ROUTE["provider"], base_url=ROUTE["base_url"],
                session_id=SESSION, supports_reasoning=True, reasoning_config={"enabled": True, "effort": "high"},
            )

        turn = {"session_id": SESSION, "task_id": SESSION, **ROUTE}
        manager.invoke_hook("pre_llm_call", **turn, turn_id="t1", user_message=HIGH_TASK)
        before = middleware(build_payload(), **turn, turn_id="t1", api_request_id="r1")
        self.assertEqual(nous_effort(before.payload), "high")
        agent = ApiRequestHooksMixin()
        vars(agent).update(**ROUTE, session_id=SESSION, platform="cli")
        response = SimpleNamespace(model=MODEL, usage={
            "prompt_tokens": 3_622,
            "completion_tokens": 40,
            "prompt_tokens_details": {"cached_tokens": 3_502},
        })
        assistant_message = SimpleNamespace(content="Synthetic response.", tool_calls=[])

        def complete(payload, count, turn_id, request_id):
            _fire_post_api_request_hook(
                agent, response, assistant_message, "stop", api_messages=payload["messages"],
                api_call_count=count, api_duration=0.1, api_start_time=float(count),
                api_request_id=request_id, effective_task_id=SESSION, turn_id=turn_id,
            )

        complete(before.payload, 1, "t1", "r1")
        manager.invoke_hook("pre_llm_call", **turn, turn_id="t2", user_message="thanks")
        after = middleware(build_payload(followup=True), **turn, turn_id="t2", api_request_id="r2")
        self.assertEqual(nous_effort(after.payload), "high")
        # An altered prefix is a negative control through the same loaded middleware.
        complete(after.payload, 2, "t2", "r2")
        manager.invoke_hook("pre_llm_call", **turn, turn_id="t3", user_message="thanks")
        rewritten = build_payload(followup=True)
        rewritten["messages"][0]["content"] = "A different prefix."
        unprotected = middleware(rewritten, **turn, turn_id="t3", api_request_id="r3")
        self.assertEqual(nous_effort(unprotected.payload), "low")
