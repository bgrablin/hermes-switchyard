"""Regression tests for the defaults of a clean install.

A default install must not add per-request middleware to Hermes: no ``llm_request`` or
``tool_execution`` middleware (Hermes deep-copies the request for every registered
callback), no ``transform_llm_output`` or ``pre_tool_call`` hook, no computer-use system
prompt section, and no ``jev_computer_use`` schema in a session.

Predictive field projection, automatic skill routing (floored at 40 auto-discovered
skills), predictive skill staging, and the cache-locked context engine register only
lifecycle hooks or a context engine. Local activity notices observe existing callbacks.
Each turns off with its own setting. The three standing-ack features also turn off with
``public_or_sanitized_data_ack: false``.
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
from hermes_switchyard.two_stage_routing import DEFAULT_HOSTED_DETAIL
from hermes_switchyard.reasoning_effort_adapter import register_reasoning_effort_adapter

ROOT = Path(__file__).resolve().parent.parent
COMPUTER_USE_SECTION = "hermes-switchyard.computer-use"
PRELOADED_SKILLS_SECTION = "hermes-switchyard.preloaded-skills"
# Settings that are on by default; pin them off to observe one opt-in feature alone.
DEFAULT_ON_OFF = {
    "activity_notice_enabled": False,
    "predictive_field_projection": False,
    "automatic_skill_recommendation": False,
    "predictive_skill_staging": False,
    "cache_locked_compaction": False,
}
DEFAULT_HOOKS = [
    "pre_llm_call", "on_tool_start", "transform_tool_result",  # predictive field projection
    "post_tool_call", "post_llm_call", "on_skill_lifecycle",  # predictive skill staging
    "pre_llm_call", "post_tool_call",  # automatic skill routing
    "on_session_delete",  # provider-agnostic in-memory session disposal
]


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
        self.tools[name] = {"toolset": toolset, "check_fn": check_fn, "schema": _kwargs.get("schema")}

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


class _EngineContext(_Context):
    """A host that also accepts plugin context engines."""

    def __init__(self, config=None):
        super().__init__(config)
        self.engines: list = []

    def register_context_engine(self, engine):
        self.engines.append(engine)
        return True


class _CallbackContext(_Context):
    """A host that keeps each hook callback so a test can call it."""

    def __init__(self, config=None):
        super().__init__(config)
        self.callbacks: dict[str, list] = {}

    def register_hook(self, name, callback):
        super().register_hook(name, callback)
        self.callbacks.setdefault(name, []).append(callback)

def _register(config=None, platform="linux", context_type=_Context):
    context = context_type(config)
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
        self.assertEqual(context.hooks, DEFAULT_HOOKS)
        self.assertNotIn("transform_llm_output", context.hooks)
        self.assertNotIn("pre_tool_call", context.hooks)
        self.assertNotIn(COMPUTER_USE_SECTION, context.prompt_sections)
        self.assertIn(PRELOADED_SKILLS_SECTION, context.prompt_sections)
        self.assertIs(hermes_switchyard._RUNTIME_STATUS["reasoning_effort_adapter"]["enabled"], False)
        self.assertIs(hermes_switchyard._RUNTIME_STATUS["defer_tool_schemas"]["registered"], False)
        self.assertIs(hermes_switchyard._RUNTIME_STATUS["predictive_field_projection"]["enabled"], True)
        self.assertIs(hermes_switchyard._RUNTIME_STATUS["predictive_skill_staging"]["enabled"], True)
        self.assertEqual(hermes_switchyard._RUNTIME_STATUS["cache_cost_protection"], {
            "enabled": False, "min_incremental_cost": 0.002,
        })
        for name in ("jev_model_route", "jev_model_route_approved"):
            self.assertNotIn("cache_context", context.tools[name]["schema"]["parameters"]["properties"])
        self.assertEqual(hermes_switchyard._RUNTIME_STATUS["cache_locked_compaction"], {
            "enabled": False, "reason": "host_context_engine_unavailable",
        })
        self.assertEqual(hermes_switchyard._RUNTIME_STATUS["cohort_delegation_routing"], {"enabled": False})
        self.assertEqual(hermes_switchyard._RUNTIME_STATUS["speculative_verification"], {"enabled": False})
        self.assertEqual(context.delegation_providers, [])
        tool = context.tools["jev_computer_use"]
        self.assertEqual(tool["toolset"], PLUGIN_TOOLSET)
        self.assertEqual(TOOL_TOOLSETS["jev_computer_use"], PLUGIN_TOOLSET)
        self.assertEqual(REQUIRED_SESSION_TOOLSETS, (PLUGIN_TOOLSET,))
        self.assertIs(tool["check_fn"](), False)

    def test_default_on_features_register_the_cache_locked_engine(self):
        context = _register(context_type=_EngineContext)
        self.assertEqual(context.middleware, [])
        self.assertEqual(len(context.engines), 1)
        self.assertIs(hermes_switchyard._RUNTIME_STATUS["cache_locked_compaction"]["registered"], True)
        for callback in context.unload_callbacks:
            callback()

    def test_data_ack_off_disables_the_standing_ack_defaults(self):
        context = _register({"public_or_sanitized_data_ack": False}, context_type=_EngineContext)
        self.assertEqual(context.middleware, [])
        self.assertEqual(context.engines, [])
        # Skill routing keeps its own hosted ack; its two hooks and session disposal remain.
        self.assertEqual(context.hooks, ["pre_llm_call", "post_tool_call", "on_session_delete"])
        self.assertEqual(hermes_switchyard._RUNTIME_STATUS["predictive_field_projection"], {"enabled": False})
        self.assertEqual(hermes_switchyard._RUNTIME_STATUS["predictive_skill_staging"], {
            "enabled": False, "reason": "automatic_routing_and_data_ack_required",
        })
        self.assertEqual(hermes_switchyard._RUNTIME_STATUS["cache_locked_compaction"], {
            "enabled": False, "reason": "data_ack_required",
        })

    def test_each_default_on_feature_turns_off_with_its_own_setting(self):
        context = _register(DEFAULT_ON_OFF, context_type=_EngineContext)
        self.assertEqual((context.hooks, context.middleware, context.engines), ([], [], []))
        self.assertNotIn(PRELOADED_SKILLS_SECTION, context.prompt_sections)
        for key in ("predictive_field_projection", "predictive_skill_staging", "cache_locked_compaction"):
            with self.subTest(setting=key):
                self.assertEqual(hermes_switchyard._RUNTIME_STATUS[key], {"enabled": False})
        no_staging = _register({"predictive_skill_staging": False, "predictive_field_projection": False})
        self.assertEqual(no_staging.hooks, ["pre_llm_call", "post_tool_call", "on_session_delete"])

    def test_computer_use_opt_in_offers_the_tool_and_its_prompt_section(self):
        context = _register({**DEFAULT_ON_OFF, "computer_use_enabled": True})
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
        context = _register({**DEFAULT_ON_OFF, "predictive_field_projection": True})
        self.assertEqual(context.hooks, ["pre_llm_call", "on_tool_start", "transform_tool_result", "on_session_delete"])
        self.assertEqual(context.middleware, [])
        self.assertIs(hermes_switchyard._RUNTIME_STATUS["predictive_field_projection"]["enabled"], True)
        refused = _register({**DEFAULT_ON_OFF, "predictive_field_projection": True,
                             "public_or_sanitized_data_ack": False})
        self.assertEqual(refused.hooks, [])

    def test_cohort_routing_opt_in_registers_its_middleware_and_observers(self):
        class DelegationProvider:
            pass

        with mock.patch("hermes_switchyard.cohort_routing.host_attr", return_value=DelegationProvider):
            refused = _register({**DEFAULT_ON_OFF, "cohort_delegation_routing": True,
                                 "public_or_sanitized_data_ack": False})
            self.assertEqual((refused.hooks, refused.middleware, refused.delegation_providers), ([], [], []))
            context = _register({**DEFAULT_ON_OFF, "cohort_delegation_routing": True})
        self.assertIsInstance(context.delegation_providers[0], DelegationProvider)
        self.assertEqual(context.hooks, ["subagent_start", "subagent_stop", "on_session_delete"])
        self.assertEqual(context.middleware, ["tool_execution"])
        self.assertIs(hermes_switchyard._RUNTIME_STATUS["cohort_delegation_routing"]["enabled"], True)
        context.middleware_callbacks["tool_execution"]("delegate_task", {"tasks": [{"goal": "Single"}]}, lambda a: a)
        self.assertEqual(hermes_switchyard._runtime_status_value("cohort_delegation_routing")["bypassed"], 1)

    def test_cohort_routing_opt_in_without_host_provider_registers_nothing(self):
        with mock.patch("hermes_switchyard.cohort_routing.host_attr", return_value=None):
            context = _register({**DEFAULT_ON_OFF, "cohort_delegation_routing": True})
        self.assertEqual((context.hooks, context.middleware, context.delegation_providers), ([], [], []))
        self.assertEqual(hermes_switchyard._RUNTIME_STATUS["cohort_delegation_routing"], {
            "enabled": False, "reason": "host_delegation_provider_unavailable",
        })

    def test_speculative_verification_registers_only_with_valid_opt_in(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "check.py").touch()
            config = {
                **DEFAULT_ON_OFF,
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
            self.assertEqual(ctx.hooks, ["post_tool_call", "on_session_delete"])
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
        context = _register({**DEFAULT_ON_OFF, "automatic_skill_recommendation": True})
        self.assertEqual(context.hooks, ["pre_llm_call", "post_tool_call", "on_session_delete"])
        self.assertEqual(context.middleware, [])
        self.assertIn(PRELOADED_SKILLS_SECTION, context.prompt_sections)

    def test_advisory_skill_routing_adds_no_preload_prompt_section(self):
        context = _register({
            "automatic_skill_recommendation": True,
            "automatic_skill_consumer_mode": "advisory",
        })
        self.assertIn("pre_llm_call", context.hooks)
        self.assertNotIn(PRELOADED_SKILLS_SECTION, context.prompt_sections)

    def test_cache_cost_protection_alone_adds_no_hooks_or_middleware(self):
        context = _register({**DEFAULT_ON_OFF, "cache_cost_protection": True})
        self.assertEqual(context.hooks, [])
        self.assertEqual(context.middleware, [])
        self.assertEqual(hermes_switchyard._RUNTIME_STATUS["cache_cost_protection"], {
            "enabled": True, "min_incremental_cost": 0.002,
        })
        for name in ("jev_model_route", "jev_model_route_approved"):
            self.assertIn("cache_context", context.tools[name]["schema"]["parameters"]["properties"])
        for callback in context.unload_callbacks:
            callback()


class DefaultValueTests(unittest.TestCase):
    def test_manifest_defaults(self):
        expected = {
            "activity_notice_enabled": "true",
            "activity_notice_style": '"inline"',
            "approved_model_desktop_apply": "false",
            "adaptive_reasoning_effort": "false",
            "adaptive_reasoning_effort_step_adaptation": "false",
            "automatic_skill_recommendation": "true",
            "automatic_skill_min_catalog_size": "40",
            "automatic_skill_hosted_detail": '"descriptions"',
            "predictive_skill_staging": "true",
            "predictive_skill_staging_hybrid_shortlist": "false",
            "cache_locked_compaction": "true",
            "automatic_skill_record_skill_view": "false",
            "expose_operations_skill": "false",
            "evidence_finder_enabled": "false",
            "smart_approval_provider": "false",
            "consequential_tool_gate": "false",
            "repeated_output_compaction": "false",
            "cross_tool_stuck_detection": "false",
            "retrieved_screen_enabled": "false",
            "automatic_skill_early_light_bypass_before_discover": "true",
            "automatic_skill_honor_no_skill_gate": "true",
            "automatic_skill_max_preloaded_skills": "1",
            "automatic_skill_single_pass": "false",
            "computer_use_enabled": "false",
            "defer_switchyard_tool_schemas": "false",
            "predictive_field_projection": "true",
            "predictive_field_projection_doc_chrome": "false",
            "cohort_delegation_routing": "false",
            "speculative_verification": "false",
            "cache_cost_protection": "false",
            "cache_cost_min_incremental": "0.002",
        }
        for key, value in expected.items():
            with self.subTest(setting=key):
                self.assertEqual(_manifest_default(key), value)

    def test_code_defaults_match_the_manifest(self):
        effort = inspect.signature(register_reasoning_effort_adapter).parameters
        self.assertIs(effort["enabled"].default, False)
        self.assertIs(effort["step_adaptation"].default, False)
        routing = inspect.signature(build_pre_llm_call_hook).parameters
        self.assertIs(routing["enabled"].default, True)
        self.assertEqual(routing["min_catalog_size"].default, int(_manifest_default("automatic_skill_min_catalog_size")))
        self.assertIs(routing["early_light_bypass_before_discover"].default, True)
        self.assertIsNone(build_pre_llm_call_hook(enabled=False))
        self.assertEqual(f'"{DEFAULT_HOSTED_DETAIL}"', _manifest_default("automatic_skill_hosted_detail"))

    def test_register_defaults_match_the_manifest(self):
        hermes_switchyard.reset_runtime_status()
        self.addCleanup(hermes_switchyard.reset_runtime_status)
        on = _register(context_type=_EngineContext)
        # What an empty config registers, and what that one setting set to false removes.
        surfaces = {
            "activity_notice_enabled": ([], []),
            "predictive_field_projection": (["on_tool_start", "transform_tool_result"], []),
            "automatic_skill_recommendation": ([], []),
            "predictive_skill_staging": (["post_llm_call", "on_skill_lifecycle"], []),
            "cache_locked_compaction": ([], [1]),
        }
        self.assertEqual(on.hooks, DEFAULT_HOOKS)
        self.assertEqual(len(on.engines), 1)
        for callback in on.unload_callbacks:
            callback()
        for key, (hooks, engines) in surfaces.items():
            with self.subTest(setting=key):
                self.assertEqual(_manifest_default(key), "true")
                off = _register({key: False}, context_type=_EngineContext)
                for callback in off.unload_callbacks:
                    callback()
                for hook in hooks:
                    self.assertIn(hook, on.hooks)
                    self.assertNotIn(hook, off.hooks)
                self.assertEqual(len(off.engines), len(on.engines) - len(engines))
                if key == "activity_notice_enabled":
                    self.assertEqual(off.hooks, on.hooks)
                    self.assertEqual(len(off.unload_callbacks), len(on.unload_callbacks) - 1)
                if key == "automatic_skill_recommendation":
                    self.assertNotIn(PRELOADED_SKILLS_SECTION, off.prompt_sections)
                    self.assertEqual(off.hooks.count("pre_llm_call"), on.hooks.count("pre_llm_call") - 1)

    def test_registered_routing_hook_floors_discovered_catalogs_at_forty(self):
        self.assertEqual(_manifest_default("automatic_skill_min_catalog_size"), "40")
        context = _CallbackContext({"predictive_field_projection": False, "predictive_skill_staging": False})
        with tempfile.TemporaryDirectory(prefix="switchyard-defaults-home-") as home, mock.patch.dict(
            os.environ, {"HERMES_HOME": home}
        ), mock.patch.object(hermes_switchyard, "_secret", return_value=""):
            register(context)
            self.assertEqual(context.hooks, ["pre_llm_call", "post_tool_call", "on_session_delete"])
            hook = context.callbacks["pre_llm_call"][0]
            for size, skipped in ((39, True), (40, False)):
                catalog = tuple(
                    {"name": f"synthetic-skill-{n:02d}", "description": f"Manage synthetic service {n} deployments."}
                    for n in range(size)
                )
                with self.subTest(catalog_size=size), mock.patch(
                    "hermes_switchyard.automatic.discover_available_skill_candidates", return_value=catalog
                ):
                    response = hook(
                        user_message="Diagnose why the synthetic service deployment keeps restarting.",
                        session_id=f"session-{size}", turn_id="turn-1",
                    )
                    reason = response["metadata"].get("routing_reason")
                    if skipped:
                        self.assertEqual(reason, "small_catalog_bypass")
                        self.assertEqual(response["metadata"]["candidate_count"], size)
                    else:
                        self.assertNotEqual(reason, "small_catalog_bypass")
            for callback in context.unload_callbacks:
                callback()

if __name__ == "__main__":
    unittest.main()
