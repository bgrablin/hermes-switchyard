"""Regression tests for the opt-in defaults of a clean install.

A default install must not add per-request work to Hermes: no ``llm_request`` middleware
(Hermes deep-copies the request for every registered callback), no ``transform_llm_output``
hook, no computer-use system prompt section, and no ``jev_computer_use`` schema in a session.
Each feature stays available behind its own setting.
"""

from __future__ import annotations

import inspect
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import hermes_switchyard
from hermes_switchyard import PLUGIN_TOOLSET, REQUIRED_SESSION_TOOLSETS, TOOL_TOOLSETS, register
from hermes_switchyard.automatic import build_pre_llm_call_hook
from hermes_switchyard.reasoning_effort_adapter import register_reasoning_effort_adapter

ROOT = Path(__file__).resolve().parent.parent
COMPUTER_USE_SECTION = "hermes-switchyard.computer-use"
PRELOADED_SKILLS_SECTION = "hermes-switchyard.preloaded-skills"


class _Context:
    """Records hook, middleware, tool, and system prompt registrations."""

    def __init__(self, config=None):
        self.config = dict(config or {})
        self.hooks: list[str] = []
        self.middleware: list[str] = []
        self.middleware_callbacks: dict[str, object] = {}
        self.tools: dict[str, dict] = {}
        self.prompt_sections: list[str] = []
        self.delegation_providers: list = []
        self.unload_callbacks: list = []

    def get_config(self, key, default=None):
        return self.config.get(key, default)

    def register_hook(self, name, _callback):
        self.hooks.append(name)

    def register_middleware(self, name, _callback, **_kwargs):
        self.middleware.append(name)
        self.middleware_callbacks[name] = _callback

    def register_tool(self, *, name, toolset, check_fn=None, **_kwargs):
        self.tools[name] = {"toolset": toolset, "check_fn": check_fn}

    def register_system_prompt_section(self, name, _text, **_kwargs):
        self.prompt_sections.append(name)

    def register_skill(self, *_args, **_kwargs):
        pass

    def register_auxiliary_task(self, *_args, **_kwargs):
        pass

    def register_delegation_provider(self, provider):
        self.delegation_providers.append(provider)

    def on_unload(self, callback):
        self.unload_callbacks.append(callback)


def _register(config=None, platform="linux"):
    context = _Context(config)
    with tempfile.TemporaryDirectory(prefix="switchyard-defaults-home-") as home, mock.patch.dict(
        os.environ, {"HERMES_HOME": home}
    ), mock.patch.object(hermes_switchyard, "_secret", return_value=""), mock.patch.object(
        hermes_switchyard.sys, "platform", platform
    ):
        register(context)
    return context


def _manifest_default(key: str) -> str:
    for line in (ROOT / "plugin.yaml").read_text(encoding="utf-8").splitlines():
        if line.startswith(f"  {key}: {{"):
            match = re.search(r"\bdefault: ([^,}]+)", line)
            if match:
                return match.group(1).strip()
    raise AssertionError(f"plugin.yaml has no inline default for {key}")


class CleanInstallRegistrationTests(unittest.TestCase):
    def setUp(self):
        hermes_switchyard.reset_runtime_status()
        self.addCleanup(hermes_switchyard.reset_runtime_status)

    def test_default_install_surface(self):
        context = _register()
        self.assertEqual(context.middleware, [])
        self.assertEqual(context.hooks, [])
        self.assertNotIn(COMPUTER_USE_SECTION, context.prompt_sections)
        self.assertNotIn(PRELOADED_SKILLS_SECTION, context.prompt_sections)
        self.assertIs(hermes_switchyard._RUNTIME_STATUS["reasoning_effort_adapter"]["enabled"], False)
        self.assertIs(hermes_switchyard._RUNTIME_STATUS["defer_tool_schemas"]["registered"], False)
        self.assertEqual(hermes_switchyard._RUNTIME_STATUS["predictive_field_projection"], {"enabled": False})
        self.assertEqual(hermes_switchyard._RUNTIME_STATUS["cohort_delegation_routing"], {"enabled": False})
        self.assertEqual(hermes_switchyard._RUNTIME_STATUS["speculative_verification"], {"enabled": False})
        self.assertEqual(context.delegation_providers, [])
        tool = context.tools["jev_computer_use"]
        self.assertEqual(tool["toolset"], PLUGIN_TOOLSET)
        self.assertEqual(TOOL_TOOLSETS["jev_computer_use"], PLUGIN_TOOLSET)
        self.assertEqual(REQUIRED_SESSION_TOOLSETS, (PLUGIN_TOOLSET,))
        self.assertIs(tool["check_fn"](), False)

    def test_computer_use_opt_in_offers_the_tool_and_its_prompt_section(self):
        context = _register({"computer_use_enabled": True})
        self.assertIs(context.tools["jev_computer_use"]["check_fn"](), True)
        self.assertIn(COMPUTER_USE_SECTION, context.prompt_sections)
        self.assertEqual(context.middleware, [])

    def test_computer_use_check_reads_the_live_setting(self):
        context = _register()
        check = context.tools["jev_computer_use"]["check_fn"]
        self.assertIs(check(), False)
        context.config["computer_use_enabled"] = True
        self.assertIs(check(), True)
        context.config["computer_use_enabled"] = "true"
        self.assertIs(check(), False, "only a real boolean opts in")

    def test_adaptive_effort_opt_in_registers_one_llm_request_middleware(self):
        context = _register({"adaptive_reasoning_effort": True})
        self.assertEqual(context.middleware, ["llm_request"])
        self.assertNotIn("transform_llm_output", context.hooks)
        for name in ("pre_llm_call", "post_llm_call", "post_tool_call", "post_api_request"):
            self.assertIn(name, context.hooks)
        status = hermes_switchyard._RUNTIME_STATUS["reasoning_effort_adapter"]
        self.assertIs(status["transform_llm_output_registered"], False)
        self.assertIs(status["settings"]["step_adaptation"], False)

    def test_schema_deferral_opt_in_alone_registers_one_llm_request_middleware(self):
        context = _register({"defer_switchyard_tool_schemas": True})
        self.assertEqual(context.middleware, ["llm_request"])

    def test_predictive_projection_opt_in_registers_its_hooks(self):
        context = _register({"predictive_field_projection": True})
        self.assertEqual(context.hooks, ["pre_llm_call", "on_tool_start", "transform_tool_result"])
        self.assertEqual(context.middleware, [])
        self.assertIs(hermes_switchyard._RUNTIME_STATUS["predictive_field_projection"]["enabled"], True)
        refused = _register({"predictive_field_projection": True, "public_or_sanitized_data_ack": False})
        self.assertEqual(refused.hooks, [])

    def test_cohort_routing_opt_in_registers_its_middleware_and_observers(self):
        class DelegationProvider:
            pass

        with mock.patch("hermes_switchyard.cohort_routing.host_attr", return_value=DelegationProvider):
            refused = _register({"cohort_delegation_routing": True, "public_or_sanitized_data_ack": False})
            self.assertEqual((refused.hooks, refused.middleware, refused.delegation_providers), ([], [], []))
            context = _register({"cohort_delegation_routing": True})
        self.assertIsInstance(context.delegation_providers[0], DelegationProvider)
        self.assertEqual(context.hooks, ["subagent_start", "subagent_stop"])
        self.assertEqual(context.middleware, ["tool_execution"])
        self.assertIs(hermes_switchyard._RUNTIME_STATUS["cohort_delegation_routing"]["enabled"], True)
        context.middleware_callbacks["tool_execution"]("delegate_task", {"tasks": [{"goal": "Single"}]}, lambda a: a)
        self.assertEqual(hermes_switchyard._runtime_status_value("cohort_delegation_routing")["bypassed"], 1)

    def test_cohort_routing_opt_in_without_host_provider_registers_nothing(self):
        with mock.patch("hermes_switchyard.cohort_routing.host_attr", return_value=None):
            context = _register({"cohort_delegation_routing": True})
        self.assertEqual((context.hooks, context.middleware, context.delegation_providers), ([], [], []))
        self.assertEqual(hermes_switchyard._RUNTIME_STATUS["cohort_delegation_routing"], {
            "enabled": False, "reason": "host_delegation_provider_unavailable",
        })

    def test_speculative_verification_registers_only_with_valid_opt_in(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "check.py").touch()
            config = {
                "speculative_verification": True,
                "public_or_sanitized_data_ack": True,
                "speculative_verification_root": str(root),
                "speculative_verification_recipes": [{
                    "id": "check", "version": "1", "description": "Run the check",
                    "command": "python check.py", "argv": ["python", "check.py"],
                    "inputs": ["check.py"],
                }],
            }
            for key, value in (
                ("speculative_verification", False), ("public_or_sanitized_data_ack", False),
                ("speculative_verification_root", ""), ("speculative_verification_root", "relative"),
                ("speculative_verification_recipes", []), ("speculative_verification_recipes", [{}]),
            ):
                with self.subTest(key=key, value=value):
                    refused = _register({**config, key: value})
                    self.assertEqual((refused.hooks, refused.middleware), ([], []))
            ctx = _register(config)
            self.assertEqual(ctx.hooks, ["post_tool_call"])
            self.assertEqual(ctx.middleware, ["tool_execution"])
            callback = ctx.middleware_callbacks["tool_execution"]
            self.assertEqual(
                callback("terminal", {"command": "python check.py", "workdir": str(root)}, lambda _: "native"),
                "native",
            )
            status = hermes_switchyard._runtime_status_value("speculative_verification")
            self.assertTrue(status["enabled"])
            self.assertEqual(status["cache_misses"], 1)
            ctx.config["public_or_sanitized_data_ack"] = False
            self.assertFalse(hermes_switchyard._runtime_status_value("speculative_verification")["enabled"])
            self.assertEqual(len(ctx.unload_callbacks), 1)
            ctx.unload_callbacks[0]()

    def test_skill_routing_opt_in_registers_its_hooks(self):
        context = _register({"automatic_skill_recommendation": True})
        self.assertIn("pre_llm_call", context.hooks)
        self.assertEqual(context.middleware, [])
        self.assertIn(PRELOADED_SKILLS_SECTION, context.prompt_sections)

    def test_advisory_skill_routing_adds_no_preload_prompt_section(self):
        context = _register({
            "automatic_skill_recommendation": True,
            "automatic_skill_consumer_mode": "advisory",
        })
        self.assertIn("pre_llm_call", context.hooks)
        self.assertNotIn(PRELOADED_SKILLS_SECTION, context.prompt_sections)


class DefaultValueTests(unittest.TestCase):
    def test_manifest_defaults(self):
        expected = {
            "adaptive_reasoning_effort": "false",
            "adaptive_reasoning_effort_step_adaptation": "false",
            "automatic_skill_recommendation": "false",
            "automatic_skill_early_light_bypass_before_discover": "true",
            "automatic_skill_honor_no_skill_gate": "true",
            "automatic_skill_max_preloaded_skills": "1",
            "computer_use_enabled": "false",
            "defer_switchyard_tool_schemas": "false",
            "predictive_field_projection": "false",
            "cohort_delegation_routing": "false",
            "speculative_verification": "false",
        }
        for key, value in expected.items():
            with self.subTest(setting=key):
                self.assertEqual(_manifest_default(key), value)

    def test_code_defaults_match_the_manifest(self):
        effort = inspect.signature(register_reasoning_effort_adapter).parameters
        self.assertIs(effort["enabled"].default, False)
        self.assertIs(effort["step_adaptation"].default, False)
        routing = inspect.signature(build_pre_llm_call_hook).parameters
        self.assertIs(routing["enabled"].default, False)
        self.assertIs(routing["early_light_bypass_before_discover"].default, True)
        self.assertIsNone(build_pre_llm_call_hook())


if __name__ == "__main__":
    unittest.main()
