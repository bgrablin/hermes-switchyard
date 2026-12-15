"""Offline capability-resolver tests using injected ports and catalog snapshots.

No test calls the network or mocks ``sys.modules["agent.*"]``. One smoke test
verifies the real host lookup port when Hermes is importable and skips
otherwise.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hermes_switchyard import egress_redaction
from hermes_switchyard.effort_capabilities import (
    CONSERVATIVE_DEFAULT_EFFORTS,
    HERMES_REASONING_EFFORTS,
    OPENAI_COMPAT_WIDE_EFFORTS,
    EffortCapabilitiesResolver,
    EffortLookupPort,
    clamp_to_supported,
    default_host_lookup_port,
)
from hermes_switchyard.reasoning_effort_adapter import (
    LOCAL_TRIVIAL_REASON,
    ReasoningEffortController,
    apply_effort_to_request,
    clamp_effort_for_provider,
    last_receipt,
    strip_receipt_lines,
    wire_efforts_for_provider,
)

# Snapshots modeled after Hermes reasoning_caps.json for OpenRouter and Nous Portal.
NOUS_CATALOG_SNAPSHOT = {
    "openai/gpt-6.2-sol": {
        "supports_reasoning": True,
        "supported_efforts": ["max", "xhigh", "high", "medium", "low"],
        "mandatory": True,
    },
    "z-ai/glm-5.3": {
        "supports_reasoning": True,
        "supported_efforts": ["max", "high", "low"],
        "mandatory": True,
    },
    "moonshotai/kimi-k3": {
        "supports_reasoning": True,
        "supported_efforts": ["max", "high", "low"],
        "mandatory": True,
    },
    "openai/gpt-4o": {
        "supports_reasoning": False,
    },
}

OPENROUTER_CATALOG_SNAPSHOT = {
    "openai/gpt-6.2-sol": {
        "supports_reasoning": True,
        "supported_efforts": ["max", "xhigh", "high", "medium", "low"],
        "mandatory": True,
    },
    "z-ai/glm-5.3": {
        "supports_reasoning": True,
        "supported_efforts": ["max", "high", "low"],
        "mandatory": True,
    },
    "moonshotai/kimi-k3": {
        "supports_reasoning": True,
        "supported_efforts": ["max", "high", "low", "none"],
        "mandatory": False,
    },
    "anthropic/claude-opus-4.6": {
        "supports_reasoning": True,
        "supported_efforts": ["max", "high", "medium", "low", "none"],
        "mandatory": False,
    },
    "openai/gpt-4o": {
        "supports_reasoning": False,
    },
}

_ORDER = {level: idx for idx, level in enumerate(HERMES_REASONING_EFFORTS)}


class _CaptureJevClient:
    """Fake Jev client that records offered criteria and chooses the lowest level."""

    def __init__(self, *, pick_index: int = 0) -> None:
        self.pick_index = pick_index
        self.calls: list[tuple[dict, dict, dict]] = []

    def decide(self, state, questions, **kwargs):
        self.calls.append((state, questions, kwargs))
        levels = tuple(questions["reasoning_effort"]["criteria"])
        chosen = levels[self.pick_index]
        others = [level for level in levels if level != chosen]
        probs = (
            {chosen: 0.9, **{level: 0.1 / len(others) for level in others}}
            if others
            else {chosen: 1.0}
        )
        return {
            "answers": {
                "reasoning_effort": {
                    "choice": chosen,
                    "confidence": 0.9,
                    "probabilities": probs,
                },
                "stakes": {"noul": 0.05},
            }
        }


class _NeverCallJevClient:
    def decide(self, *args, **kwargs):  # pragma: no cover
        raise AssertionError("Jev must not be called for this route")


def _snapshot_port(
    *,
    declared: dict[tuple[str | None, str | None, str | None], tuple[str, ...]] | None = None,
    explicit: dict[tuple[str | None, str | None, str | None], tuple[str, ...]] | None = None,
    nous_catalog: dict[str, dict] | None = None,
    openrouter_catalog: dict[str, dict] | None = None,
    codex: dict[str, tuple[str, ...]] | None = None,
    route: dict[tuple[str | None, str | None, str | None], tuple[str, ...]] | None = None,
) -> EffortLookupPort:
    return EffortLookupPort(
        declared_route_efforts=(
            lambda p, m, b: (declared or {}).get((p, m, b), ())
        ),
        explicit_route_efforts=(
            lambda p, m, b: (explicit or {}).get((p, m, b), ())
        ),
        nous_model_caps=(
            lambda m: (nous_catalog or {}).get(str(m or ""))
        ),
        openrouter_model_caps=(
            lambda m: (openrouter_catalog or {}).get(str(m or ""))
        ),
        codex_supported_efforts=(
            lambda m: (codex or {}).get(str(m or ""), ())
        ),
        route_supported_efforts=(
            lambda p, m, a, b: (route or {}).get((p, m, a), ())
        ),
        clamp_effort=None,
    )


class EffortCapabilitiesResolverTests(unittest.TestCase):
    def setUp(self) -> None:
        egress_redaction._reset_for_tests(lambda text: text, loaded=True)
        self.addCleanup(egress_redaction._reset_for_tests)

    def test_catalog_snapshots_match_route_and_model(self) -> None:
        port = _snapshot_port(
            nous_catalog=NOUS_CATALOG_SNAPSHOT,
            openrouter_catalog=OPENROUTER_CATALOG_SNAPSHOT,
        )
        resolver = EffortCapabilitiesResolver(lookup=port)

        gpt62 = resolver.resolve(
            provider="nous", model="openai/gpt-6.2-sol", api_mode="chat_completions"
        )
        self.assertEqual(gpt62.source, "host_catalog")
        self.assertTrue(gpt62.supports_reasoning)
        self.assertTrue(gpt62.mandatory)
        self.assertEqual(gpt62.supported_efforts, ("low", "medium", "high", "xhigh", "max"))

        for provider in ("nous", "openrouter"):
            glm = resolver.resolve(
                provider=provider, model="z-ai/glm-5.3", api_mode="chat_completions"
            )
            self.assertEqual(glm.source, "host_catalog")
            self.assertTrue(glm.supports_reasoning)
            self.assertTrue(glm.mandatory)
            self.assertEqual(glm.supported_efforts, ("low", "high", "max"))
            self.assertNotIn("minimal", glm.supported_efforts)
            self.assertNotIn("medium", glm.supported_efforts)

        kimi_or = resolver.resolve(
            provider="openrouter", model="moonshotai/kimi-k3", api_mode="chat_completions"
        )
        self.assertEqual(kimi_or.source, "host_catalog")
        self.assertFalse(kimi_or.mandatory)
        self.assertEqual(kimi_or.supported_efforts, ("none", "low", "high", "max"))

        kimi_nous = resolver.resolve(
            provider="nous", model="moonshotai/kimi-k3", api_mode="chat_completions"
        )
        self.assertEqual(kimi_nous.source, "host_catalog")
        self.assertTrue(kimi_nous.mandatory)
        self.assertEqual(kimi_nous.supported_efforts, ("low", "high", "max"))

    def test_cold_cache_uses_conservative_default_without_minimal_or_none(self) -> None:
        port = _snapshot_port(
            nous_catalog={},
            openrouter_catalog={},
            route={
                ("nous", "openai/gpt-6.2-sol", "chat_completions"): OPENAI_COMPAT_WIDE_EFFORTS,
                ("nous", "z-ai/glm-5.3", "chat_completions"): OPENAI_COMPAT_WIDE_EFFORTS,
            },
        )
        resolver = EffortCapabilitiesResolver(lookup=port)

        for provider, model in (
            ("nous", "openai/gpt-6.2-sol"),
            ("nous", "z-ai/glm-5.3"),
            ("openrouter", "moonshotai/kimi-k3"),
            ("commandcode", "deepseek/deepseek-v4.1-flash"),
        ):
            with self.subTest(provider=provider, model=model):
                caps = resolver.resolve(
                    provider=provider, model=model, api_mode="chat_completions"
                )
                self.assertEqual(caps.source, "offline_default")
                self.assertEqual(caps.supported_efforts, CONSERVATIVE_DEFAULT_EFFORTS)
                self.assertNotIn("minimal", caps.supported_efforts)
                self.assertNotIn("none", caps.supported_efforts)
                self.assertNotIn("ultra", caps.supported_efforts)

        # A catalog entry that flags mandatory=True without listing supported_efforts
        # must still treat Hermes's generic wide fallback as unanswered (never invent minimal).
        mandatory_only_port = _snapshot_port(
            nous_catalog={"vendor/mandatory-no-list": {"supports_reasoning": True, "mandatory": True}},
            route={("nous", "vendor/mandatory-no-list", "chat_completions"): OPENAI_COMPAT_WIDE_EFFORTS},
        )
        mandatory_caps = EffortCapabilitiesResolver(lookup=mandatory_only_port).resolve(
            provider="nous", model="vendor/mandatory-no-list", api_mode="chat_completions"
        )
        self.assertEqual(mandatory_caps.source, "offline_default")
        self.assertEqual(mandatory_caps.supported_efforts, CONSERVATIVE_DEFAULT_EFFORTS)
        self.assertNotIn("minimal", mandatory_caps.supported_efforts)

        # Internal "ultra" is never offered in the adaptive ladder even when a host
        # route accepts explicit user "ultra", and clamps to "max" when unsupported.
        ultra_port = _snapshot_port(
            codex={"gpt-6-astra": ("low", "medium", "high", "xhigh", "max", "ultra")},
        )
        ultra_resolver = EffortCapabilitiesResolver(lookup=ultra_port)
        self.assertNotIn(
            "ultra",
            wire_efforts_for_provider(
                provider="openai-codex",
                model="gpt-6-astra",
                api_mode="codex_responses",
                capability_resolver=ultra_resolver,
            ),
        )
        self.assertEqual(clamp_to_supported("ultra", ("low", "medium", "high", "max")), "max")

    def test_supports_reasoning_false_skips_jev_and_local_trivial(self) -> None:
        port = _snapshot_port(
            nous_catalog=NOUS_CATALOG_SNAPSHOT,
            openrouter_catalog=OPENROUTER_CATALOG_SNAPSHOT,
        )
        resolver = EffortCapabilitiesResolver(lookup=port)
        caps = resolver.resolve(
            provider="nous", model="openai/gpt-4o", api_mode="chat_completions"
        )
        self.assertEqual(caps.source, "host_catalog")
        self.assertFalse(caps.supports_reasoning)
        self.assertEqual(caps.supported_efforts, ())
        self.assertEqual(
            wire_efforts_for_provider(
                provider="nous",
                model="openai/gpt-4o",
                api_mode="chat_completions",
                capability_resolver=resolver,
            ),
            (),
        )

        controller = ReasoningEffortController(
            client_factory=lambda: _NeverCallJevClient(),
            capability_resolver=resolver,
        )
        for message in ("hi", "analyze the architecture carefully"):
            with self.subTest(message=message):
                controller.build_pre_llm_call_hook()(
                    session_id="s-noreason",
                    task_id="s-noreason",
                    turn_id="t1",
                    user_message=message,
                )
                request = {"model": "openai/gpt-4o", "reasoning_effort": "high", "messages": []}
                result = controller.on_llm_request(
                    request,
                    session_id="s-noreason",
                    task_id="s-noreason",
                    turn_id="t1",
                    provider="nous",
                    model="openai/gpt-4o",
                    api_mode="chat_completions",
                )
                self.assertIsNone(result)
                self.assertEqual(request["reasoning_effort"], "high")
                self.assertEqual(last_receipt()["reason_code"], "unsupported_route")

    def test_resolution_precedence_order(self) -> None:
        # 1. User-declared beats catalog, codex, route, and default.
        base_url = "https://relay.example.invalid/v1"
        port = _snapshot_port(
            declared={("nous", "z-ai/glm-5.3", base_url): ("none", "minimal", "low", "high")},
            nous_catalog=NOUS_CATALOG_SNAPSHOT,
            codex={"gpt-6-astra": ("low", "medium", "high", "xhigh", "max")},
            route={
                ("xai", "grok-3-mini", "chat_completions"): ("low", "medium", "high"),
                ("xai", "grok-4.6", "responses"): ("low", "medium", "high", "xhigh"),
            },
        )
        resolver = EffortCapabilitiesResolver(lookup=port)

        declared_caps = resolver.resolve(
            provider="nous",
            model="z-ai/glm-5.3",
            api_mode="chat_completions",
            base_url=base_url,
        )
        self.assertEqual(declared_caps.source, "declared")
        self.assertEqual(declared_caps.supported_efforts, ("none", "minimal", "low", "high"))

        # 2. Without base_url declaration, Nous catalog wins.
        catalog_caps = resolver.resolve(
            provider="nous", model="z-ai/glm-5.3", api_mode="chat_completions"
        )
        self.assertEqual(catalog_caps.source, "host_catalog")
        self.assertEqual(catalog_caps.supported_efforts, ("low", "high", "max"))

        # 3. Codex Responses uses codex_supported_efforts.
        codex_caps = resolver.resolve(
            provider="openai-codex", model="gpt-6-astra", api_mode="codex_responses"
        )
        self.assertEqual(codex_caps.source, "codex")
        self.assertEqual(codex_caps.supported_efforts, ("low", "medium", "high", "xhigh", "max"))

        # 4. xAI Responses is NOT hijacked by codex_supported_efforts; route_supported_efforts answers.
        xai_chat = resolver.resolve(
            provider="xai", model="grok-3-mini", api_mode="chat_completions"
        )
        self.assertEqual(xai_chat.source, "host_route")
        self.assertEqual(xai_chat.supported_efforts, ("low", "medium", "high"))

        xai_resp = resolver.resolve(
            provider="xai", model="grok-4.6", api_mode="responses"
        )
        self.assertEqual(xai_resp.source, "host_route")
        self.assertEqual(xai_resp.supported_efforts, ("low", "medium", "high", "xhigh"))

    def test_clamp_never_steps_upward_when_weaker_level_exists(self) -> None:
        supported_sets = (
            ("low", "high", "max"),
            ("low", "medium", "high", "max"),
            ("low", "medium", "high"),
            ("low", "medium", "high", "xhigh"),
            ("none", "low", "high", "max"),
            ("low", "medium", "high", "xhigh", "max"),
        )
        for supported in supported_sets:
            enabled = [lvl for lvl in supported if lvl != "none"]
            floor_idx = min(_ORDER[lvl] for lvl in enabled)
            for requested in HERMES_REASONING_EFFORTS:
                with self.subTest(supported=supported, requested=requested):
                    clamped = clamp_to_supported(requested, supported)
                    self.assertIn(clamped, supported)
                    if _ORDER[requested] >= floor_idx:
                        self.assertLessEqual(
                            _ORDER[clamped],
                            _ORDER[requested],
                            f"clamp escalated {requested!r} -> {clamped!r} for {supported}",
                        )
                    # An enabled request must never degrade to "none".
                    if requested != "none":
                        self.assertNotEqual(clamped, "none")

        # Anthropic route omitting xhigh must clamp xhigh -> high, NEVER upward to max.
        port = _snapshot_port(
            route={("anthropic", "claude-opus-4-6", "anthropic_messages"): ("low", "medium", "high", "max")},
        )
        self.assertEqual(
            clamp_effort_for_provider(
                "xhigh",
                provider="anthropic",
                model="claude-opus-4-6",
                api_mode="anthropic_messages",
                capability_lookup=port,
            ),
            "high",
        )

    def test_jev_and_local_trivial_never_receive_or_emit_unsupported_levels(self) -> None:
        port = _snapshot_port(
            nous_catalog=NOUS_CATALOG_SNAPSHOT,
            openrouter_catalog=OPENROUTER_CATALOG_SNAPSHOT,
        )
        resolver = EffortCapabilitiesResolver(lookup=port)

        routes = (
            ("nous", "openai/gpt-6.2-sol", "chat_completions", ("low", "medium", "high", "xhigh", "max")),
            ("nous", "z-ai/glm-5.3", "chat_completions", ("low", "high", "max")),
            ("nous", "moonshotai/kimi-k3", "chat_completions", ("low", "high", "max")),
            ("openrouter", "moonshotai/kimi-k3", "chat_completions", ("low", "high", "max")),
            ("openrouter", "anthropic/claude-opus-4.6", "chat_completions", ("low", "medium", "high", "max")),
            ("nous", "unknown/cold-model", "chat_completions", CONSERVATIVE_DEFAULT_EFFORTS),
        )
        for idx, (provider, model, api_mode, expected_ladder) in enumerate(routes):
            with self.subTest(provider=provider, model=model):
                # 1. Trivial turn: local_trivial must pick lowest supported level, never minimal.
                triv_ctrl = ReasoningEffortController(
                    client_factory=lambda: _NeverCallJevClient(),
                    capability_resolver=resolver,
                )
                triv_ctrl.build_pre_llm_call_hook()(
                    session_id=f"triv-{idx}",
                    task_id=f"triv-{idx}",
                    turn_id="t1",
                    user_message="hi",
                )
                use_verbosity = provider == "openrouter" and model.startswith("anthropic/")
                triv_req = (
                    {"model": model, "verbosity": "max", "messages": []}
                    if use_verbosity
                    else {"model": model, "reasoning_effort": "max", "messages": []}
                )
                triv_res = triv_ctrl.on_llm_request(
                    triv_req,
                    session_id=f"triv-{idx}",
                    task_id=f"triv-{idx}",
                    turn_id="t1",
                    provider=provider,
                    model=model,
                    api_mode=api_mode,
                )
                self.assertIsNotNone(triv_res)
                assert triv_res is not None
                sent = (
                    triv_res["request"]["verbosity"]
                    if use_verbosity
                    else triv_res["request"]["reasoning_effort"]
                )
                self.assertEqual(sent, expected_ladder[0])
                self.assertIn(sent, expected_ladder)
                self.assertNotEqual(sent, "minimal")
                self.assertEqual(last_receipt()["reason_code"], LOCAL_TRIVIAL_REASON)

                # 2. Non-trivial turn: Jev criteria must be an exact subset of supported efforts.
                jev = _CaptureJevClient()
                jev_ctrl = ReasoningEffortController(
                    client_factory=lambda: jev,
                    capability_resolver=resolver,
                )
                jev_ctrl.build_pre_llm_call_hook()(
                    session_id=f"jev-{idx}",
                    task_id=f"jev-{idx}",
                    turn_id="t1",
                    user_message="summarize the release changelog",
                )
                jev_req = (
                    {"model": model, "verbosity": "max", "messages": []}
                    if use_verbosity
                    else {"model": model, "reasoning_effort": "max", "messages": []}
                )
                jev_res = jev_ctrl.on_llm_request(
                    jev_req,
                    session_id=f"jev-{idx}",
                    task_id=f"jev-{idx}",
                    turn_id="t1",
                    provider=provider,
                    model=model,
                    api_mode=api_mode,
                )
                self.assertEqual(len(jev.calls), 1)
                offered = tuple(jev.calls[0][1]["reasoning_effort"]["criteria"])
                self.assertEqual(offered, expected_ladder)
                self.assertNotIn("minimal", offered)
                self.assertNotIn("none", offered)
                self.assertNotIn("ultra", offered)
                self.assertIsNotNone(jev_res)
                assert jev_res is not None
                sent_jev = (
                    jev_res["request"]["verbosity"]
                    if use_verbosity
                    else jev_res["request"]["reasoning_effort"]
                )
                self.assertIn(sent_jev, expected_ladder)

    def test_resolver_caches_with_ttl_and_lru_eviction(self) -> None:
        calls: list[str] = []
        now = [100.0]

        def nous_caps(model: str | None):
            calls.append(str(model))
            return NOUS_CATALOG_SNAPSHOT.get(str(model or ""))

        port = EffortLookupPort(nous_model_caps=nous_caps)
        resolver = EffortCapabilitiesResolver(
            lookup=port,
            cache_ttl_seconds=60.0,
            max_cache_entries=2,
            clock=lambda: now[0],
        )
        resolver.resolve(provider="nous", model="openai/gpt-6.2-sol", api_mode="chat_completions")
        resolver.resolve(provider="nous", model="openai/gpt-6.2-sol", api_mode="chat_completions")
        self.assertEqual(calls, ["openai/gpt-6.2-sol"])

        # Advance past TTL -> re-queries host lookup.
        now[0] += 61.0
        resolver.resolve(provider="nous", model="openai/gpt-6.2-sol", api_mode="chat_completions")
        self.assertEqual(len(calls), 2)

        # Fill beyond max_cache_entries=2 -> LRU entry evicted.
        resolver.resolve(provider="nous", model="z-ai/glm-5.3", api_mode="chat_completions")
        resolver.resolve(provider="nous", model="moonshotai/kimi-k3", api_mode="chat_completions")
        resolver.resolve(provider="nous", model="openai/gpt-6.2-sol", api_mode="chat_completions")
        self.assertEqual(len(calls), 5)

        # Case-sensitive model IDs and base_url paths do not collide in cache.
        cs_port = _snapshot_port(
            declared={
                ("nous", "Org/Model", "https://relay.example.invalid/TeamA"): ("low", "high"),
                ("nous", "org/model", "https://relay.example.invalid/TeamA"): ("low", "medium", "high"),
                ("nous", "Org/Model", "https://relay.example.invalid/teama"): ("low", "max"),
            }
        )
        cs_resolver = EffortCapabilitiesResolver(lookup=cs_port, cache_ttl_seconds=60.0)
        self.assertEqual(
            cs_resolver.resolve(
                provider="nous", model="Org/Model", base_url="https://relay.example.invalid/TeamA"
            ).supported_efforts,
            ("low", "high"),
        )
        self.assertEqual(
            cs_resolver.resolve(
                provider="nous", model="org/model", base_url="https://relay.example.invalid/TeamA"
            ).supported_efforts,
            ("low", "medium", "high"),
        )
        self.assertEqual(
            cs_resolver.resolve(
                provider="nous", model="Org/Model", base_url="https://relay.example.invalid/teama"
            ).supported_efforts,
            ("low", "max"),
        )

        # A slower miss that started before clear_cache() must not resurrect stale data.
        stale_now = [200.0]
        stale_state = {"version": 1}

        def shifting_caps(model: str | None):
            if stale_state["version"] == 1:
                stale_state["version"] = 2
                stale_resolver.clear_cache()
                return {"supports_reasoning": True, "supported_efforts": ["low", "high"], "mandatory": True}
            return {"supports_reasoning": True, "supported_efforts": ["low", "medium", "high"], "mandatory": True}

        stale_resolver = EffortCapabilitiesResolver(
            lookup=EffortLookupPort(nous_model_caps=shifting_caps),
            cache_ttl_seconds=60.0,
            clock=lambda: stale_now[0],
        )
        stale_resolver.resolve(provider="nous", model="openai/gpt-6.2-sol")
        fresh = stale_resolver.resolve(provider="nous", model="openai/gpt-6.2-sol")
        self.assertEqual(fresh.supported_efforts, ("low", "medium", "high"))

    def test_apply_effort_to_request_preserves_wire_field_with_resolver(self) -> None:
        port = _snapshot_port(nous_catalog=NOUS_CATALOG_SNAPSHOT)
        req = {"model": "z-ai/glm-5.3", "reasoning_effort": "max", "messages": []}
        out = apply_effort_to_request(
            req,
            "medium",
            provider="nous",
            model="z-ai/glm-5.3",
            api_mode="chat_completions",
            capability_lookup=port,
        )
        self.assertEqual(out["reasoning_effort"], "low")
        self.assertEqual(req["reasoning_effort"], "max")

    def test_strip_receipt_lines_strips_low_confidence_receipt(self) -> None:
        replayed = {
            "messages": [
                {
                    "role": "assistant",
                    "content": "Done.\n\nReasoning: kept at max — low cloud confidence · 120 ms",
                }
            ]
        }
        cleaned = strip_receipt_lines(replayed)
        self.assertEqual(cleaned["messages"][0]["content"], "Done.")

    def test_native_claude_46_and_xai_transport_ceilings(self) -> None:
        # Native Claude 4.6 at max must never offer unsupported xhigh to Jev.
        jev = _CaptureJevClient()
        controller = ReasoningEffortController(
            client_factory=lambda: jev,
            capability_lookup=_snapshot_port(),
        )
        controller.build_pre_llm_call_hook()(
            session_id="s-c46",
            task_id="s-c46",
            turn_id="t1",
            user_message="summarize the module structure",
        )
        req = {
            "model": "claude-opus-4-6",
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": "max"},
            "messages": [],
        }
        controller.on_llm_request(
            req,
            session_id="s-c46",
            task_id="s-c46",
            turn_id="t1",
            provider="anthropic",
            model="claude-opus-4-6",
            api_mode="anthropic_messages",
        )
        self.assertEqual(len(jev.calls), 1)
        offered = tuple(jev.calls[0][1]["reasoning_effort"]["criteria"])
        self.assertEqual(offered, ("low", "medium", "high", "max"))
        self.assertNotIn("xhigh", offered)

        # xAI Responses: legacy grok-3-mini caps at high even when allow_raise=True;
        # grok-4.6 keeps xhigh.
        xai_resolver = EffortCapabilitiesResolver(lookup=_snapshot_port(), cache_ttl_seconds=0.0)
        self.assertEqual(
            xai_resolver.resolve(
                provider="xai", model="grok-3-mini", api_mode="responses"
            ).supported_efforts,
            ("low", "medium", "high"),
        )
        self.assertEqual(
            xai_resolver.resolve(
                provider="xai", model="grok-4.6", api_mode="responses"
            ).supported_efforts,
            ("low", "medium", "high", "xhigh"),
        )

    def test_native_claude_46_adaptive_max_default_lookup_omits_xhigh(self) -> None:
        # Exercise the default lookup path (no injected capability_lookup) with a
        # disposable HERMES_HOME and blocked network I/O.
        with tempfile.TemporaryDirectory(prefix="sy-c46-default-") as tmp:
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "HERMES_HOME": tmp,
                        "NOUS_INFERENCE_BASE_URL": "https://inference-api.nousresearch.com/v1",
                    },
                    clear=False,
                ),
                mock.patch("urllib.request.urlopen", side_effect=AssertionError("network blocked")),
            ):
                jev = _CaptureJevClient()
                controller = ReasoningEffortController(client_factory=lambda: jev)
                controller.build_pre_llm_call_hook()(
                    session_id="s-c46-default",
                    task_id="s-c46-default",
                    turn_id="t1",
                    user_message="summarize the module structure",
                )
                req = {
                    "model": "claude-opus-4-6",
                    "thinking": {"type": "adaptive"},
                    "output_config": {"effort": "max"},
                    "messages": [],
                }
                controller.on_llm_request(
                    req,
                    session_id="s-c46-default",
                    task_id="s-c46-default",
                    turn_id="t1",
                    provider="anthropic",
                    model="claude-opus-4-6",
                    api_mode="anthropic_messages",
                )
                self.assertEqual(len(jev.calls), 1)
                offered = tuple(jev.calls[0][1]["reasoning_effort"]["criteria"])
                self.assertEqual(offered, ("low", "medium", "high", "max"))
                self.assertNotIn("xhigh", offered)

                # Confirm newer Claude models still retain xhigh on the same default path.
                jev_newer = _CaptureJevClient()
                controller_newer = ReasoningEffortController(client_factory=lambda: jev_newer)
                controller_newer.build_pre_llm_call_hook()(
                    session_id="s-c55-default",
                    task_id="s-c55-default",
                    turn_id="t1",
                    user_message="summarize the module structure",
                )
                req_newer = {
                    "model": "claude-opus-5-5",
                    "thinking": {"type": "adaptive"},
                    "output_config": {"effort": "max"},
                    "messages": [],
                }
                controller_newer.on_llm_request(
                    req_newer,
                    session_id="s-c55-default",
                    task_id="s-c55-default",
                    turn_id="t1",
                    provider="anthropic",
                    model="claude-opus-5-5",
                    api_mode="anthropic_messages",
                )
                self.assertEqual(len(jev_newer.calls), 1)
                offered_newer = tuple(jev_newer.calls[0][1]["reasoning_effort"]["criteria"])
                self.assertIn("xhigh", offered_newer)

                # Cold-cache OpenRouter Chat Completions: anthropic/claude-opus-4.6 at
                # verbosity="max" must also omit unsupported xhigh, while 5.5 keeps it.
                jev_or_46 = _CaptureJevClient()
                controller_or_46 = ReasoningEffortController(client_factory=lambda: jev_or_46)
                controller_or_46.build_pre_llm_call_hook()(
                    session_id="s-or46-cold",
                    task_id="s-or46-cold",
                    turn_id="t1",
                    user_message="summarize the module structure",
                )
                req_or_46 = {
                    "model": "anthropic/claude-opus-4.6",
                    "verbosity": "max",
                    "messages": [],
                }
                controller_or_46.on_llm_request(
                    req_or_46,
                    session_id="s-or46-cold",
                    task_id="s-or46-cold",
                    turn_id="t1",
                    provider="openrouter",
                    model="anthropic/claude-opus-4.6",
                    api_mode="chat_completions",
                )
                self.assertEqual(len(jev_or_46.calls), 1)
                offered_or_46 = tuple(jev_or_46.calls[0][1]["reasoning_effort"]["criteria"])
                self.assertEqual(offered_or_46, ("low", "medium", "high", "max"))
                self.assertNotIn("xhigh", offered_or_46)

                jev_or_55 = _CaptureJevClient()
                controller_or_55 = ReasoningEffortController(client_factory=lambda: jev_or_55)
                controller_or_55.build_pre_llm_call_hook()(
                    session_id="s-or55-cold",
                    task_id="s-or55-cold",
                    turn_id="t1",
                    user_message="summarize the module structure",
                )
                req_or_55 = {
                    "model": "anthropic/claude-opus-5.5",
                    "verbosity": "max",
                    "messages": [],
                }
                controller_or_55.on_llm_request(
                    req_or_55,
                    session_id="s-or55-cold",
                    task_id="s-or55-cold",
                    turn_id="t1",
                    provider="openrouter",
                    model="anthropic/claude-opus-5.5",
                    api_mode="chat_completions",
                )
                self.assertEqual(len(jev_or_55.calls), 1)
                offered_or_55 = tuple(jev_or_55.calls[0][1]["reasoning_effort"]["criteria"])
                self.assertIn("xhigh", offered_or_55)

    def test_stale_step_choice_invalidated_when_catalog_removes_level(self) -> None:
        active_efforts = {"list": ["low", "medium", "high"]}
        port = EffortLookupPort(
            nous_model_caps=lambda _m: {
                "supports_reasoning": True,
                "supported_efforts": list(active_efforts["list"]),
                "mandatory": True,
            }
        )
        resolver = EffortCapabilitiesResolver(lookup=port, cache_ttl_seconds=0.0)
        # First Jev call (turn start) keeps high; step call picks medium (lowest of candidates[-2:]).
        class _StepJev:
            def __init__(self) -> None:
                self.calls = 0

            def decide(self, state, questions, **kwargs):
                self.calls += 1
                levels = tuple(questions["reasoning_effort"]["criteria"])
                chosen = "high" if self.calls == 1 else levels[0]
                others = [lvl for lvl in levels if lvl != chosen]
                probs = (
                    {chosen: 0.9, **{lvl: 0.1 / len(others) for lvl in others}}
                    if others
                    else {chosen: 1.0}
                )
                return {
                    "answers": {
                        "reasoning_effort": {
                            "choice": chosen,
                            "confidence": 0.9,
                            "probabilities": probs,
                        },
                        "stakes": {"noul": 0.05},
                    }
                }

        controller = ReasoningEffortController(
            client_factory=lambda: _StepJev(),
            capability_resolver=resolver,
            step_adaptation=True,
        )
        controller.build_pre_llm_call_hook()(
            session_id="s-step",
            task_id="s-step",
            turn_id="t1",
            user_message="inspect several files and summarize",
        )
        post = controller.build_post_tool_call_hook()
        route = {"provider": "nous", "model": "vendor/m", "api_mode": "chat_completions"}
        req = {"model": "vendor/m", "reasoning_effort": "high", "messages": []}
        controller.on_llm_request(req, session_id="s-step", task_id="s-step", turn_id="t1", **route)
        for _ in range(3):
            post(tool_name="read_file", result="ok", session_id="s-step", task_id="s-step")
            res = controller.on_llm_request(
                req, session_id="s-step", task_id="s-step", turn_id="t1", **route
            )
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res["request"]["reasoning_effort"], "medium")

        # Catalog refresh removes "medium": cached step_choice must be cleared so
        # sent effort and receipt stay identical (never logging "medium" while sending "low").
        active_efforts["list"] = ["low", "high"]
        post(tool_name="read_file", result="ok", session_id="s-step", task_id="s-step")
        res2 = controller.on_llm_request(
            req, session_id="s-step", task_id="s-step", turn_id="t1", **route
        )
        sent = res2["request"]["reasoning_effort"] if res2 is not None else req["reasoning_effort"]
        self.assertEqual(sent, "high")
        self.assertEqual(last_receipt()["effort"], sent)

    def test_real_host_smoke_when_hermes_importable(self) -> None:
        try:
            import agent.reasoning_effort  # noqa: F401
        except ModuleNotFoundError as exc:
            if exc.name not in {"agent", "agent.reasoning_effort"}:
                raise
            self.skipTest(f"Hermes host not importable: {exc}")

        with tempfile.TemporaryDirectory(prefix="sy-host-smoke-") as tmp:
            cache_dir = Path(tmp) / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            (cache_dir / "reasoning_caps.json").write_text(
                json.dumps(
                    {
                        "https://inference-api.nousresearch.com/v1/models": {
                            "ts": 1_900_000_000.0,
                            "caps": NOUS_CATALOG_SNAPSHOT,
                        }
                    }
                ),
                encoding="utf-8",
            )
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "HERMES_HOME": tmp,
                        "NOUS_INFERENCE_BASE_URL": "https://inference-api.nousresearch.com/v1",
                    },
                    clear=False,
                ),
                mock.patch("urllib.request.urlopen", side_effect=AssertionError("network blocked")),
            ):
                resolver = EffortCapabilitiesResolver(
                    lookup=default_host_lookup_port(), cache_ttl_seconds=0.0
                )
                gpt62 = resolver.resolve(
                    provider="nous", model="openai/gpt-6.2-sol", api_mode="chat_completions"
                )
                self.assertEqual(gpt62.source, "host_catalog")
                self.assertTrue(gpt62.supports_reasoning)
                self.assertNotIn("minimal", gpt62.supported_efforts)
                self.assertNotIn("none", gpt62.supported_efforts)
                self.assertEqual(
                    clamp_effort_for_provider(
                        "minimal",
                        provider="nous",
                        model="openai/gpt-6.2-sol",
                        api_mode="chat_completions",
                        capability_resolver=resolver,
                    ),
                    "low",
                )
                codex_astra = resolver.resolve(
                    provider="openai-codex", model="gpt-6-astra", api_mode="codex_responses"
                )
                self.assertEqual(codex_astra.source, "codex")
                self.assertNotIn("minimal", codex_astra.supported_efforts)
                self.assertNotIn("none", codex_astra.supported_efforts)


if __name__ == "__main__":
    unittest.main()
