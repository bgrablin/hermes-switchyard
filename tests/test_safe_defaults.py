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


class _Context:
    """Records hook, middleware, tool, and system prompt registrations."""

    def __init__(self, config=None):
        self.config = dict(config or {})
        self.hooks: list[str] = []
        self.middleware: list[str] = []
        self.tools: dict[str, dict] = {}
        self.prompt_sections: list[str] = []

    def get_config(self, key, default=None):
        return self.config.get(key, default)

    def register_hook(self, name, _callback):
        self.hooks.append(name)

    def register_middleware(self, name, _callback, **_kwargs):
        self.middleware.append(name)

    def register_tool(self, *, name, toolset, check_fn=None, **_kwargs):
        self.tools[name] = {"toolset": toolset, "check_fn": check_fn}

    def register_system_prompt_section(self, name, _text, **_kwargs):
        self.prompt_sections.append(name)

    def register_skill(self, *_args, **_kwargs):
        pass

    def register_auxiliary_task(self, *_args, **_kwargs):
        pass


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

    def test_default_install_registers_no_llm_request_middleware(self):
        context = _register()
        self.assertEqual(context.middleware, [])
        self.assertIs(hermes_switchyard._RUNTIME_STATUS["reasoning_effort_adapter"]["enabled"], False)
        self.assertIs(hermes_switchyard._RUNTIME_STATUS["defer_tool_schemas"]["registered"], False)

    def test_default_install_registers_no_transform_llm_output_hook(self):
        self.assertNotIn("transform_llm_output", _register().hooks)

    def test_default_install_registers_no_skill_routing_or_effort_hooks(self):
        hooks = _register().hooks
        for name in ("pre_llm_call", "post_llm_call", "post_tool_call", "post_api_request"):
            self.assertNotIn(name, hooks)

    def test_default_install_adds_no_computer_use_system_prompt_section(self):
        self.assertNotIn(COMPUTER_USE_SECTION, _register().prompt_sections)

    def test_jev_computer_use_is_registered_on_the_plugin_toolset_and_hidden_by_default(self):
        context = _register()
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

    def test_computer_use_opt_in_stays_hidden_on_an_unsupported_platform(self):
        context = _register({"computer_use_enabled": True}, platform="unsupported-os")
        with mock.patch.object(hermes_switchyard.sys, "platform", "unsupported-os"):
            self.assertIs(context.tools["jev_computer_use"]["check_fn"](), False)
        self.assertNotIn(COMPUTER_USE_SECTION, context.prompt_sections)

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

    def test_both_llm_request_features_register_one_composed_middleware(self):
        context = _register({"adaptive_reasoning_effort": True, "defer_switchyard_tool_schemas": True})
        self.assertEqual(context.middleware, ["llm_request"])

    def test_skill_routing_opt_in_registers_its_hooks(self):
        context = _register({"automatic_skill_recommendation": True})
        self.assertIn("pre_llm_call", context.hooks)
        self.assertEqual(context.middleware, [])


class DefaultValueTests(unittest.TestCase):
    def test_manifest_defaults(self):
        expected = {
            "adaptive_reasoning_effort": "false",
            "adaptive_reasoning_effort_step_adaptation": "false",
            "automatic_skill_recommendation": "false",
            "automatic_skill_early_light_bypass_before_discover": "true",
            "computer_use_enabled": "false",
            "defer_switchyard_tool_schemas": "false",
        }
        for key, value in expected.items():
            with self.subTest(setting=key):
                self.assertEqual(_manifest_default(key), value)

    def test_manifest_declares_no_transform_llm_output_hook(self):
        text = (ROOT / "plugin.yaml").read_text(encoding="utf-8")
        self.assertNotIn("transform_llm_output\n", text)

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
