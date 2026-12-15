import json
import unittest

from hermes_switchyard.reasoning_effort_adapter import (
    MAX_TASK_CHARS,
    ReasoningEffortController,
    apply_effort_to_request,
    choose_reasoning_effort,
    clamp_effort_for_provider,
)


class CaptureClient:
    def __init__(self, error=None):
        self.error = error
        self.calls = []

    def decide(self, state, questions, **kwargs):
        self.calls.append((state, questions, kwargs))
        if self.error:
            raise self.error
        levels = tuple(questions["reasoning_effort"]["criteria"])
        selected = "high" if "high" in levels else levels[0]
        others = [level for level in levels if level != selected]
        probs = {selected: 0.9, **{level: 0.1 / len(others) for level in others}} if others else {selected: 1.0}
        return {"answers": {"reasoning_effort": {"choice": selected, "confidence": 0.9, "probabilities": probs},
                            "stakes": {"noul": 0.0}}}


class ProviderWireAuditTests(unittest.TestCase):
    def test_unmarked_responses_request_does_not_invent_reasoning(self):
        request = {"model": "future-unknown", "input": []}
        result = apply_effort_to_request(
            request,
            "high",
            provider="openai-codex",
            model="future-unknown",
            api_mode="codex_responses",
        )
        self.assertEqual(result, request)

    def test_codex_responses_strips_unsupported_reasoning_aliases(self):
        payload = [{"role": "user", "content": "synthetic input"}]
        request = {
            "input": payload,
            "reasoning_effort": "low",
            "reasoning_config": {"enabled": True, "effort": "low"},
            "extra_body": {"reasoning_effort": "low", "marker": "preserve"},
            "reasoning": {"effort": "medium", "summary": "auto", "enabled": True},
        }
        result = apply_effort_to_request(request, "high", provider="openai-codex", model="unknown-future", api_mode="codex_responses")
        self.assertNotIn("reasoning_effort", result)
        self.assertNotIn("reasoning_config", result)
        self.assertNotIn("reasoning_effort", result["extra_body"])
        self.assertEqual(result["reasoning"], {"effort": "high", "summary": "auto"})
        self.assertEqual(result["extra_body"]["marker"], "preserve")
        self.assertIs(result["input"], payload)

    def test_codex_drops_extra_body_reasoning_alias_and_preserves_safe_sibling(self):
        request = {"model": "future-codex", "input": [], "reasoning_effort": "medium", "reasoning_config": {"enabled": True}, "reasoning": {"enabled": True, "effort": "medium", "summary": "auto"}, "extra_body": {"reasoning_effort": "medium", "reasoning": {"enabled": True, "effort": "medium"}, "safe_setting": "keep"}}
        result = apply_effort_to_request(request, "high", provider="openai-codex", model="future-codex", api_mode="codex_responses")
        self.assertEqual(result["reasoning"], {"effort": "high", "summary": "auto"})
        self.assertEqual(result["extra_body"], {"safe_setting": "keep"})
        self.assertIn("reasoning_effort", request)

    def test_codex_drops_nested_reasoning_config_without_losing_other_options(self):
        request = {
            "input": [],
            "reasoning": {"effort": "medium"},
            "extra_body": {"reasoning_config": {"enabled": True}, "marker": "keep"},
        }
        result = apply_effort_to_request(
            request, "high", provider="openai-codex", model="future-codex", api_mode="codex_responses"
        )
        self.assertEqual(result["extra_body"], {"marker": "keep"})
        self.assertEqual(result["reasoning"], {"effort": "high"})
        self.assertIn("reasoning_config", request["extra_body"])

    def test_anthropic_adaptive_and_manual_thinking(self):
        request = {"model": "future-claude", "messages": [], "thinking": {"type": "adaptive", "display": "summarized"}, "output_config": {"effort": "medium"}, "reasoning_effort": "low", "reasoning_config": {"enabled": True}}
        result = apply_effort_to_request(request, "high", provider="anthropic", model="future-claude", api_mode="anthropic_messages")
        self.assertEqual(result["output_config"], {"effort": "high"})
        self.assertEqual(result["thinking"], request["thinking"])
        self.assertNotIn("reasoning_effort", result)
        self.assertNotIn("reasoning_config", result)
        manual = {"model": "manual-claude", "thinking": {"type": "enabled", "budget_tokens": 8192}}
        self.assertEqual(apply_effort_to_request(manual, "high", provider="anthropic", api_mode="anthropic_messages"), manual)

    def test_anthropic_removes_nested_reasoning_config_without_losing_other_options(self):
        request = {
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": "medium"},
            "extra_body": {"reasoning_config": {"enabled": True}, "marker": "keep"},
        }
        result = apply_effort_to_request(
            request, "high", provider="anthropic", model="future-claude", api_mode="anthropic_messages"
        )
        self.assertEqual(result["extra_body"], {"marker": "keep"})
        self.assertEqual(result["output_config"], {"effort": "high"})
        self.assertIn("reasoning_config", request["extra_body"])

    def test_anthropic_adaptive_never_emits_none_as_output_effort(self):
        from hermes_switchyard.effort_capabilities import EffortLookupPort
        from hermes_switchyard.reasoning_effort_adapter import wire_efforts_for_provider

        route = {"provider": "anthropic", "model": "future-claude", "api_mode": "anthropic_messages"}
        self.assertNotIn("none", wire_efforts_for_provider(**route))
        request = {"thinking": {"type": "adaptive"}, "output_config": {"effort": "high", "format": {"type": "json_schema"}}}
        result = apply_effort_to_request(request, "none", **route)
        self.assertEqual(result["thinking"], {"type": "adaptive"})
        self.assertEqual(result["output_config"], {"effort": "low", "format": {"type": "json_schema"}})
        self.assertEqual(request["output_config"]["effort"], "high")
        # Legacy optional-reasoning Claude on OpenRouter retains "none" when catalog/declared supports it;
        # mandatory Claude (verbosity wire) never emits "none" or "minimal".
        optional_lookup = EffortLookupPort(
            openrouter_model_caps=lambda model: {
                "supports_reasoning": True,
                "supported_efforts": ["max", "xhigh", "high", "medium", "low", "minimal", "none"],
                "mandatory": False,
            },
        )
        self.assertIn(
            "none",
            wire_efforts_for_provider(
                provider="openrouter", model="anthropic/claude-sonnet-4.5", api_mode="chat_completions",
                capability_lookup=optional_lookup,
            ),
        )
        for mandatory_model in ("anthropic/claude-future", "anthropic/claude-opus-5.5", "anthropic/claude-opus-4.6"):
            wire = wire_efforts_for_provider(provider="openrouter", model=mandatory_model, api_mode="chat_completions")
            self.assertNotIn("none", wire)
            self.assertNotIn("minimal", wire)

    def test_native_anthropic_adaptive_xhigh_never_escalates_upward(self):
        from hermes_switchyard.effort_capabilities import EffortLookupPort
        from hermes_switchyard.reasoning_effort_adapter import wire_efforts_for_provider

        # When a route's supported set omits xhigh, clamp must step DOWN to high, never UP to max.
        no_xhigh_lookup = EffortLookupPort(
            declared_route_efforts=lambda p, m, b: ("low", "medium", "high", "max"),
        )
        for model in ("claude-opus-4-6", "future-claude-model"):
            with self.subTest(model=model):
                route = {"provider": "anthropic", "model": model, "api_mode": "anthropic_messages"}
                self.assertEqual(clamp_effort_for_provider("xhigh", capability_lookup=no_xhigh_lookup, **route), "high")
                self.assertNotIn("xhigh", wire_efforts_for_provider(capability_lookup=no_xhigh_lookup, **route))
                request = {"thinking": {"type": "adaptive"}, "output_config": {"effort": "medium", "format": {"type": "json_schema"}}}
                self.assertEqual(
                    apply_effort_to_request(request, "xhigh", capability_lookup=no_xhigh_lookup, **route)["output_config"],
                    {"effort": "high", "format": {"type": "json_schema"}},
                )
                self.assertEqual(request["output_config"]["effort"], "medium")
                # Without a narrower declaration, Claude 4.6 still clamps xhigh -> high
                # (never escalates to max), while future models keep xhigh.
                expected_default = "high" if model == "claude-opus-4-6" else "xhigh"
                self.assertEqual(clamp_effort_for_provider("xhigh", **route), expected_default)

    def test_openrouter_claude_names_do_not_trigger_native_anthropic_clamping(self):
        from hermes_switchyard.effort_capabilities import EffortLookupPort

        # Legacy optional-reasoning Claude models on OpenRouter use generic OpenRouter fields
        # and honor catalog-declared minimal/xhigh.
        optional_lookup = EffortLookupPort(
            openrouter_model_caps=lambda model: {
                "supports_reasoning": True,
                "supported_efforts": ["max", "xhigh", "high", "medium", "low", "minimal", "none"],
                "mandatory": False,
            },
        )
        optional_route = {"provider": "openrouter", "model": "anthropic/claude-sonnet-4.5", "api_mode": "chat_completions"}
        self.assertEqual(clamp_effort_for_provider("minimal", capability_lookup=optional_lookup, **optional_route), "minimal")
        self.assertEqual(clamp_effort_for_provider("xhigh", capability_lookup=optional_lookup, **optional_route), "xhigh")
        optional_req = {"reasoning_effort": "xhigh"}
        self.assertEqual(apply_effort_to_request(optional_req, "xhigh", capability_lookup=optional_lookup, **optional_route), optional_req)

        # Mandatory-reasoning Claude 4.7+/5.5 on OpenRouter keep xhigh
        # and rewrite top-level verbosity without creating output_config, thinking, or reasoning fields.
        for model in ("anthropic/claude-opus-5.5", "anthropic/claude-opus-4.7"):
            with self.subTest(model=model):
                route = {"provider": "openrouter", "model": model, "api_mode": "chat_completions"}
                self.assertEqual(clamp_effort_for_provider("xhigh", **route), "xhigh")
                self.assertEqual(clamp_effort_for_provider("minimal", **route), "low")
                self.assertEqual(clamp_effort_for_provider("none", **route), "low")
                self.assertEqual(clamp_effort_for_provider("ultra", **route), "max")
                request = {"model": model, "verbosity": "high", "messages": [{"role": "user", "content": "hi"}]}
                applied = apply_effort_to_request(request, "low", **route)
                self.assertEqual(applied["verbosity"], "low")
                for forbidden in ("output_config", "thinking", "reasoning", "reasoning_effort", "reasoning_config", "extra_body"):
                    self.assertNotIn(forbidden, applied)

        # Mandatory-reasoning Claude 4.6 on OpenRouter clamps xhigh -> high via catalog metadata.
        claude46_lookup = EffortLookupPort(
            openrouter_model_caps=lambda model: {
                "supports_reasoning": True,
                "supported_efforts": ["max", "high", "medium", "low", "none"],
                "mandatory": False,
            },
        )
        for model in ("anthropic/claude-opus-4-6", "anthropic/claude-sonnet-4.6"):
            with self.subTest(model=model):
                route = {"provider": "openrouter", "model": model, "api_mode": "chat_completions"}
                self.assertEqual(clamp_effort_for_provider("xhigh", capability_lookup=claude46_lookup, **route), "high")
                self.assertEqual(clamp_effort_for_provider("minimal", capability_lookup=claude46_lookup, **route), "low")
                self.assertEqual(clamp_effort_for_provider("none", capability_lookup=claude46_lookup, **route), "low")
                self.assertEqual(clamp_effort_for_provider("ultra", capability_lookup=claude46_lookup, **route), "max")

    def test_bedrock_and_generic_chat_without_host_effort_unchanged(self):
        bedrock = {"modelId": "some-model", "messages": [], "reasoning_effort": "high", "reasoning_config": {"enabled": True}}
        self.assertEqual(apply_effort_to_request(bedrock, "low", provider="bedrock", api_mode="bedrock_converse"), bedrock)
        request = {"model": "future-chat", "messages": []}
        self.assertEqual(apply_effort_to_request(request, "high", provider="openai", model="future", api_mode="chat_completions"), request)

    def test_codex_capability_respects_installed_host_function_unknown_models(self):
        try:
            from agent.reasoning_effort import codex_supported_efforts
        except ModuleNotFoundError as exc:
            if exc.name not in {"agent", "agent.reasoning_effort"}:
                raise
            self.skipTest(f"Hermes host capability helper unavailable: {exc}")
        for model in ("gpt-6-luna-900k", "unknown-future-model"):
            allowed = codex_supported_efforts(model)
            for effort in ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"):
                actual = clamp_effort_for_provider(effort, provider="openai-codex", model=model, api_mode="codex_responses")
                self.assertIn(actual, allowed)

    def test_explicit_host_effort_preserved_on_jev_failure(self):
        client = CaptureClient(error=RuntimeError("synthetic failure"))
        controller = ReasoningEffortController(client_factory=lambda: client)
        request = {"model": "future-codex", "input": "synthetic prompt", "reasoning": {"effort": "high", "summary": "auto"}}
        result = controller.on_llm_request(request, session_id="synthetic", provider="openai-codex", model="future-codex", api_mode="codex_responses")
        self.assertIsNone(result)
        self.assertEqual(request["reasoning"]["effort"], "high")
        preserved = controller._state_for(session_id="synthetic").last_choice
        self.assertFalse(preserved["applied"])
        self.assertEqual(preserved["effort"], "high")
        self.assertEqual(preserved["source"], "host_request_preserved")

    def test_unsupported_route_skips_jev(self):
        client = CaptureClient()
        controller = ReasoningEffortController(client_factory=lambda: client)
        result = controller.on_llm_request({"modelId": "model", "messages": []}, session_id="synthetic", provider="bedrock", api_mode="bedrock_converse")
        self.assertIsNone(result)
        self.assertEqual(client.calls, [])

    def test_jev_receives_clean_task_but_no_tool_details_or_wire_text(self):
        # #121 contract: the clean pre_llm_call message reaches Jev as bounded
        # state.current_request. Tool names, tool error details, and provider wire
        # text (history, sidecars, tool results) never reach Jev.
        opus = {"provider": "anthropic", "model": "claude-opus-5-5", "api_mode": "anthropic_messages"}
        client = CaptureClient()
        controller = ReasoningEffortController(client_factory=lambda: client)
        controller.build_pre_llm_call_hook()(
            session_id="synthetic", task_id="synthetic", turn_id="t1",
            user_message="synthetic public task marker " + "padding " * 400,
            conversation_history=[{"role": "user", "content": "synthetic-history-marker"}],
            is_first_turn=True, model="claude-opus-5-5", platform="cli",
        )
        controller.build_post_tool_call_hook()(
            tool_name="synthetic_tool_name_marker", error="synthetic-secret-error",
            result="synthetic-tool-result-marker", session_id="synthetic", task_id="synthetic",
        )
        request = {
            "model": "claude-opus-5-5", "max_tokens": 32,
            "thinking": {"type": "adaptive"}, "output_config": {"effort": "medium"},
            "messages": [
                {"role": "user", "content": "<memory-context>synthetic-sidecar-marker</memory-context>"},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_synthetic",
                                              "content": "synthetic-tool-result-marker"}]},
            ],
        }
        result = controller.on_llm_request(request, session_id="synthetic", task_id="synthetic", turn_id="t1", **opus)

        self.assertEqual(len(client.calls), 1)
        state, questions, call_kwargs = client.calls[0]
        self.assertTrue(state["current_request"].startswith("synthetic public task marker"))
        self.assertLessEqual(len(state["current_request"]), MAX_TASK_CHARS)
        self.assertEqual(state["recent_tool_statuses"], ["error"])
        self.assertIs(state["latest_tool_failed"], True)
        self.assertEqual(set(questions), {"reasoning_effort", "stakes"})
        sent = json.dumps([state, questions, call_kwargs], default=str)
        for marker in ("synthetic_tool_name_marker", "synthetic-secret-error", "synthetic-tool-result-marker",
                       "synthetic-sidecar-marker", "synthetic-history-marker", "toolu_synthetic"):
            self.assertNotIn(marker, sent)
        # The requested level stays the cap. Jev answered validly and chose lower, but after a
        # failed tool the deterministic floor keeps the requested level (not a parse failure).
        self.assertEqual(list(questions["reasoning_effort"]["criteria"])[-1], "medium")
        self.assertIsNone(result)
        self.assertEqual(request["output_config"]["effort"], "medium")
        receipt = controller._state_for(session_id="synthetic", task_id="synthetic").last_choice
        self.assertEqual(receipt["reason_code"], "kept_requested_after_tool_failure")
        self.assertNotIn("synthetic public task marker", json.dumps(receipt, default=str))

    def test_secret_value_is_masked_on_the_wire_to_jev(self):
        """#122 rework: the secret is masked in the Jev request; the decision still runs."""
        opus = {"provider": "anthropic", "model": "claude-opus-5-5", "api_mode": "anthropic_messages"}
        client = CaptureClient()
        controller = ReasoningEffortController(client_factory=lambda: client)
        value = "SYNTHETIC0INERT0VALUE0E123"
        controller.build_pre_llm_call_hook()(
            session_id="synthetic", task_id="synthetic", turn_id="t1",
            user_message="deploy with api" + "_key=" + "sk-" + value,
            conversation_history=[], is_first_turn=True, model="claude-opus-5-5", platform="cli",
        )
        request = {"model": "claude-opus-5-5", "max_tokens": 32, "thinking": {"type": "adaptive"},
                   "output_config": {"effort": "high"}, "messages": [{"role": "user", "content": "synthetic"}]}
        controller.on_llm_request(request, session_id="synthetic", task_id="synthetic", turn_id="t1", **opus)
        self.assertEqual(len(client.calls), 1)
        self.assertNotIn(value, json.dumps(client.calls, default=str))
        direct = choose_reasoning_effort(task="use pass" + "word=" + value, recent_tool_outcomes=[],
                                         requested_effort="high", client=client)
        self.assertEqual(len(client.calls), 2)
        self.assertNotIn(value, json.dumps(client.calls, default=str))
        self.assertIn(direct["effort"], {"low", "medium", "high"})


if __name__ == "__main__":
    unittest.main()
