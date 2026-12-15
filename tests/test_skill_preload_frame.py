"""Issue #225: framed skill pre-loads, the hook context gate, and re-fetch receipts.

Synthetic fixtures only. No test contacts a provider or loads an operator skill;
the Hermes ``skill_view`` tool is replaced by in-memory fakes.
"""
from __future__ import annotations

import json
import sys
import time
import types
import unittest
from unittest import mock

import hermes_switchyard
from hermes_switchyard import outcome_labels, receipt_history, receipt_output, receipt_state
from hermes_switchyard.automatic import (
    DEFAULT_HOOK_CONTEXT_MAX_CHARS,
    SkillAlreadyLoaded,
    build_pre_llm_call_hook,
    format_already_loaded_skill,
    format_deferred_skill,
    format_preloaded_skill,
    hook_context_max_chars,
)
from test_support import HermesHomeTestCase

SKILL = "docker-management"
CANDIDATES = [
    {"name": SKILL, "description": "Manage Docker containers and Compose services."},
    {"name": "network-printer-operations", "description": "Operate network printers and scanners."},
]
TASK = "Diagnose an exiting Docker Compose container"
BODY = "# Docker management\nSynthetic fixture skill body."


def _loader(calls=None, body=BODY):
    def load(name, task_id=None):
        if calls is not None:
            calls.append((name, task_id))
        return body

    return load


def _hook(**overrides):
    options = {
        "enabled": True,
        "configured_candidates": CANDIDATES,
        "routing_mode": "local_only",
        "consumer_mode": "load",
        "skill_loader": _loader(),
        "context_max_chars": lambda: DEFAULT_HOOK_CONTEXT_MAX_CHARS,
    }
    options.update(overrides)
    hook = build_pre_llm_call_hook(**options)
    assert hook is not None
    return hook


def _history():
    return receipt_history.read_history()


class FrameTextTests(unittest.TestCase):
    def test_frame_names_the_skill_and_the_view_that_already_ran(self):
        text = format_preloaded_skill(SKILL, BODY + "\n\n")
        self.assertTrue(text.startswith('[Switchyard pre-loaded skill: "docker-management"]\n'))
        self.assertIn('already ran skill_view(name="docker-management") for this turn', text)
        self.assertIn('do not call skill_view for "docker-management" again', text)
        self.assertIn('skill_view(name="docker-management", file_path=...)', text)
        self.assertIn("take precedence", text)
        self.assertTrue(text.endswith(f"--- SKILL.md: {SKILL} ---\n{BODY}\n--- end of SKILL.md: {SKILL} ---"))
        # The frame does not promise a dedup stub: by default nothing is recorded.
        self.assertNotIn("stub", text)
        self.assertNotIn("unchanged", text)

    def test_deferred_pointer_never_claims_the_skill_is_loaded(self):
        text = format_deferred_skill(SKILL)
        self.assertIn('load it with skill_view(name="docker-management") before acting', text)
        self.assertIn("Switchyard did not load it.", text)
        self.assertNotIn("is loaded", text)

    def test_already_loaded_note_points_at_the_earlier_copy(self):
        text = format_already_loaded_skill(SKILL)
        self.assertIn("already loaded earlier in this conversation", text)
        self.assertIn("did not repeat it", text)


class HookContextLimitTests(unittest.TestCase):
    # Hermes moved hook_output_spill from tools/ to agent/ (hermes-agent 54bcf3c).
    # Fake both paths, so a real Hermes module on sys.path cannot hide a wrong import.
    @staticmethod
    def _spill_module(name, config=None, error=None):
        module = types.ModuleType(name)

        def get_spill_config():
            if error is not None:
                raise error
            return config

        module.get_spill_config = get_spill_config
        return module

    def _with_spill_config(self, config=None, error=None):
        modules = {}
        for package_name in ("agent", "tools"):
            name = f"{package_name}.hook_output_spill"
            modules[package_name] = sys.modules.get(package_name) or types.ModuleType(package_name)
            modules[name] = self._spill_module(name, config, error)
        return mock.patch.dict(sys.modules, modules)

    def test_reads_hermes_spill_limit(self):
        with self._with_spill_config({"enabled": True, "max_chars": 4321}):
            self.assertEqual(hook_context_max_chars(), 4321)

    def test_disabled_spill_has_no_limit(self):
        with self._with_spill_config({"enabled": False, "max_chars": 4321}):
            self.assertIsNone(hook_context_max_chars())

    def test_prefers_the_agent_module_path(self):
        agent = sys.modules.get("agent") or types.ModuleType("agent")
        tools = sys.modules.get("tools") or types.ModuleType("tools")
        modules = {
            "agent": agent,
            "tools": tools,
            "agent.hook_output_spill": self._spill_module(
                "agent.hook_output_spill", {"enabled": True, "max_chars": 50000}
            ),
            "tools.hook_output_spill": self._spill_module(
                "tools.hook_output_spill", {"enabled": True, "max_chars": 1234}
            ),
        }
        with mock.patch.dict(sys.modules, modules):
            self.assertEqual(hook_context_max_chars(), 50000)

    def test_falls_back_to_the_old_tools_module_path(self):
        tools = sys.modules.get("tools") or types.ModuleType("tools")
        modules = {
            "tools": tools,
            "agent.hook_output_spill": None,
            "tools.hook_output_spill": self._spill_module(
                "tools.hook_output_spill", {"enabled": True, "max_chars": 4321}
            ),
        }
        with mock.patch.dict(sys.modules, modules):
            self.assertEqual(hook_context_max_chars(), 4321)

    def test_failure_or_junk_assumes_the_shipped_default(self):
        with self._with_spill_config(error=RuntimeError("config unreadable")):
            self.assertEqual(hook_context_max_chars(), DEFAULT_HOOK_CONTEXT_MAX_CHARS)
        with self._with_spill_config({"enabled": True, "max_chars": "big"}):
            self.assertEqual(hook_context_max_chars(), DEFAULT_HOOK_CONTEXT_MAX_CHARS)
        with mock.patch.dict(
            sys.modules, {"agent.hook_output_spill": None, "tools.hook_output_spill": None}
        ):
            self.assertEqual(hook_context_max_chars(), DEFAULT_HOOK_CONTEXT_MAX_CHARS)

    def test_real_host_hook_output_spill_import_when_available(self):
        try:
            import agent.hook_output_spill as real_spill
        except ModuleNotFoundError as exc:
            if exc.name not in {"agent", "agent.hook_output_spill"}:
                raise
            self.skipTest(f"Hermes agent.hook_output_spill not importable: {exc}")
        self.assertTrue(callable(getattr(real_spill, "get_spill_config", None)))
        limit = hook_context_max_chars()
        self.assertTrue(limit is None or (isinstance(limit, int) and limit > 0))


class ConsumerGateTests(HermesHomeTestCase):
    def test_framed_body_within_the_limit_is_loaded(self):
        calls = []
        hook = _hook(skill_loader=_loader(calls))
        result = hook(user_message=TASK, session_id="s1", turn_id="t1", task_id="task-1")

        self.assertEqual(calls, [(SKILL, "task-1")])
        self.assertEqual(result["context"], format_preloaded_skill(SKILL, BODY))
        self.assertEqual(result["metadata"]["skill_recommendation"]["status"], "loaded")
        self.assertTrue(result["metadata"]["skill_recommendation"]["loaded_once"])
        self.assertEqual(hook.last_receipt["consumer_status"], "loaded")
        self.assertEqual(hook.last_receipt["loaded_skill"], SKILL)

    def test_task_id_falls_back_to_session_id(self):
        calls = []
        hook = _hook(skill_loader=_loader(calls))
        hook(user_message=TASK, session_id="s1", turn_id="t1")
        self.assertEqual(calls, [(SKILL, "s1")])

    def test_body_that_would_be_spilled_is_deferred_not_truncated(self):
        framed = format_preloaded_skill(SKILL, BODY)
        hook = _hook(context_max_chars=lambda: len(framed) - 1)
        result = hook(user_message=TASK, session_id="s1", turn_id="t1")

        self.assertEqual(result["context"], format_deferred_skill(SKILL))
        self.assertNotIn(BODY, result["context"])
        recommendation = result["metadata"]["skill_recommendation"]
        self.assertEqual(recommendation["status"], "load_deferred")
        self.assertFalse(recommendation["loaded_once"])
        self.assertEqual(
            (recommendation["delivery_status"], recommendation["adoption_status"]),
            ("delivered", "not_adopted"),
        )
        receipt = hook.last_receipt
        self.assertEqual(receipt["consumer_status"], "load_deferred")
        self.assertIsNone(receipt["loaded_skill"])
        self.assertIsNone(receipt["loaded_source"])
        self.assertIs(receipt["skill_load_verified"], False)
        self.assertIs(receipt["advisory_only"], True)
        self.assertTrue(receipt_state.validate_receipt(receipt_state.canonicalize_receipt(receipt)))
        self.assertEqual(_history()[0]["receipt"]["consumer_status"], "load_deferred")

    def test_exact_limit_still_loads(self):
        framed = format_preloaded_skill(SKILL, BODY)
        hook = _hook(context_max_chars=lambda: len(framed))
        self.assertEqual(hook(user_message=TASK, session_id="s1", turn_id="t1")["context"], framed)

    def test_disabled_spill_loads_any_length(self):
        body = "x" * (DEFAULT_HOOK_CONTEXT_MAX_CHARS * 3)
        hook = _hook(skill_loader=_loader(body=body), context_max_chars=lambda: None)
        result = hook(user_message=TASK, session_id="s1", turn_id="t1")
        self.assertEqual(result["metadata"]["skill_recommendation"]["status"], "loaded")

    def test_default_limit_applies_without_an_explicit_source(self):
        body = "x" * DEFAULT_HOOK_CONTEXT_MAX_CHARS
        with mock.patch("hermes_switchyard.automatic.hook_context_max_chars", return_value=DEFAULT_HOOK_CONTEXT_MAX_CHARS):
            hook = _hook(skill_loader=_loader(body=body), context_max_chars=None)
            result = hook(user_message=TASK, session_id="s1", turn_id="t1")
        self.assertEqual(result["metadata"]["skill_recommendation"]["status"], "load_deferred")

    def test_loader_failure_still_falls_back_to_advisory_context(self):
        def failing(name, task_id=None):
            raise RuntimeError("synthetic loader failure")

        hook = _hook(skill_loader=failing)
        with self.assertLogs("hermes_switchyard.automatic", level="WARNING"):
            result = hook(user_message=TASK, session_id="s1", turn_id="t1")
        self.assertEqual(result["metadata"]["skill_recommendation"]["status"], "load_failed")
        self.assertIn("The plugin did not load it.", result["context"])


class RecorderTests(HermesHomeTestCase):
    def test_recorder_runs_only_after_the_body_fits(self):
        recorded = []
        hook = _hook(skill_view_recorder=lambda name, task_id: recorded.append((name, task_id)))
        result = hook(user_message=TASK, session_id="s1", turn_id="t1", task_id="task-1")
        self.assertEqual(recorded, [(SKILL, "task-1")])
        self.assertEqual(result["metadata"]["skill_recommendation"]["status"], "loaded")

        recorded.clear()
        deferred = _hook(
            skill_view_recorder=lambda name, task_id: recorded.append((name, task_id)),
            context_max_chars=lambda: 10,
        )
        deferred(user_message=TASK, session_id="s1", turn_id="t2", task_id="task-1")
        self.assertEqual(recorded, [])

    def test_unchanged_stub_is_recorded_as_already_loaded(self):
        def recorder(name, task_id):
            raise SkillAlreadyLoaded(name)

        hook = _hook(skill_view_recorder=recorder)
        result = hook(user_message=TASK, session_id="s1", turn_id="t1")
        self.assertEqual(result["context"], format_already_loaded_skill(SKILL))
        recommendation = result["metadata"]["skill_recommendation"]
        self.assertEqual(recommendation["status"], "already_loaded")
        self.assertFalse(recommendation["loaded_once"])
        self.assertEqual(
            (recommendation["delivery_status"], recommendation["adoption_status"]),
            ("delivered", "adopted"),
        )
        receipt = hook.last_receipt
        self.assertIsNone(receipt["loaded_skill"])
        self.assertIs(receipt["skill_load_verified"], False)
        self.assertTrue(receipt_state.validate_receipt(receipt_state.canonicalize_receipt(receipt)))

    def test_recorder_failure_keeps_the_load(self):
        def recorder(name, task_id):
            raise RuntimeError("synthetic dispatch failure")

        hook = _hook(skill_view_recorder=recorder)
        result = hook(user_message=TASK, session_id="s1", turn_id="t1")
        self.assertEqual(result["metadata"]["skill_recommendation"]["status"], "loaded")
        self.assertEqual(result["context"], format_preloaded_skill(SKILL, BODY))


class SkillViewDispatchTests(HermesHomeTestCase):
    def _real(self):
        return mock.patch.object(hermes_switchyard, "_load_skill_context", self._real_skill_loader)

    @staticmethod
    def _skills_api():
        try:
            from tools import skills_tool
        except ModuleNotFoundError as exc:
            if exc.name not in {"tools", "tools.skills_tool"}:
                raise
            raise unittest.SkipTest(f"Hermes skills API unavailable: {exc}") from exc
        return skills_tool

    def test_body_comes_from_the_plain_loader_for_the_task(self):
        payload = json.dumps({"success": True, "name": SKILL, "content": BODY})
        with self._real(), mock.patch.object(self._skills_api(), "skill_view", return_value=payload) as view:
            body = hermes_switchyard._load_skill_context(SKILL, task_id="task-1")
        self.assertEqual(body, BODY)
        view.assert_called_once_with(name=SKILL, task_id="task-1")

    def test_errors_and_setup_needed_are_load_failures(self):
        for response in (
            json.dumps({"error": "Unknown skill"}),
            {"error": "boom"},
            "not json",
            json.dumps({"success": True, "name": SKILL, "content": BODY, "setup_needed": True}),
            json.dumps({"success": True, "name": SKILL, "content": BODY, "readiness_status": "setup_needed"}),
        ):
            with self.subTest(response=response), self._real(), mock.patch.object(
                self._skills_api(), "skill_view", return_value=response
            ), self.assertRaises((RuntimeError, ValueError)):
                hermes_switchyard._load_skill_context(SKILL, task_id="task-1")

    def test_discovery_excludes_setup_only_from_automatic_routing(self):
        from hermes_switchyard import automatic

        for flag in ({"setup_needed": True}, {"readiness_status": "setup_needed"}):
            rows = [dict(CANDIDATES[0], **flag), CANDIDATES[1]]
            calls = []
            hook = _hook(configured_candidates=None, min_catalog_size=0, skill_loader=_loader(calls))
            automatic.clear_skill_discovery_cache()
            self.addCleanup(automatic.clear_skill_discovery_cache)
            with self.subTest(flag=flag), mock.patch.object(
                automatic, "require_host_attr", return_value=lambda: {"skills": rows}
            ):
                hook(user_message=TASK, session_id="s1", turn_id="t1")
                self.assertEqual(calls, [])
                self.assertEqual(hook.last_receipt["candidate_count"], 1)
                explicit = hook(user_message=f"Use {SKILL}", session_id="s1", turn_id="t2")
                self.assertEqual(explicit["metadata"]["skill_recommendation"]["status"], "explicit_override")

    def test_setup_known_only_at_view_suppresses_reselection_in_this_session_until_expiry(self):
        api = self._skills_api()
        setup = {"success": True, "name": SKILL, "content": BODY, "setup_needed": True}
        ready = dict(setup, setup_needed=False)
        hook = _hook(skill_loader=self._real_skill_loader)
        with (
            mock.patch("hermes_switchyard.automatic.discover_available_skill_candidates", return_value=()),
            mock.patch.object(api, "skill_view", side_effect=[setup, ready, ready]) as view,
        ):
            first = hook(user_message=TASK, session_id="s1", turn_id="t1")
            self.assertEqual(first["metadata"]["skill_recommendation"]["status"], "setup_needed")
            self.assertNotIn("context", first)
            self.assertEqual(_history()[0]["receipt"]["consumer_status"], "setup_needed")
            hook(user_message=TASK, session_id="s1", turn_id="t2")
            self.assertIsNone(hook.last_receipt["selected"])
            self.assertEqual(view.call_count, 1)
            hook(user_message=TASK, session_id="s2", turn_id="t3")
            self.assertEqual(hook.last_receipt["consumer_status"], "loaded")
            with mock.patch("hermes_switchyard.automatic.time.monotonic", return_value=time.monotonic() + 301):
                hook(user_message=TASK, session_id="s1", turn_id="t4")
            self.assertEqual(hook.last_receipt["consumer_status"], "loaded")
            self.assertEqual(view.call_count, 3)

    def test_record_raises_on_the_unchanged_stub(self):
        stub = json.dumps({"success": True, "status": "unchanged", "name": SKILL, "dedup": True})
        dispatch = mock.Mock(return_value=stub)
        with self.assertRaises(SkillAlreadyLoaded):
            hermes_switchyard._record_skill_view(SKILL, task_id="task-1", dispatch=dispatch)
        dispatch.assert_called_once_with("skill_view", {"name": SKILL}, task_id="task-1")
        dispatch.return_value = json.dumps({"success": True, "name": SKILL, "content": BODY})
        self.assertIsNone(hermes_switchyard._record_skill_view(SKILL, task_id="task-1", dispatch=dispatch))


class _Context:
    def __init__(self, settings, dispatch=None):
        self.settings = dict(settings)
        self.hooks: dict[str, list] = {}
        if dispatch is not None:
            self.dispatch_tool = dispatch

    def get_config(self, key, default=None):
        return self.settings.get(key, default)

    def register_hook(self, name, callback):
        self.hooks.setdefault(name, []).append(callback)

    def register_tool(self, **_kwargs):
        pass

    def register_auxiliary_task(self, *_args, **_kwargs):
        pass

    def register_skill(self, *_args, **_kwargs):
        pass


class RegisterWiringTests(HermesHomeTestCase):
    SETTINGS = {
        "automatic_skill_recommendation": True,
        "automatic_skill_candidates": CANDIDATES,
        "automatic_skill_routing_mode": "local_only",
        "automatic_skill_consumer_mode": "load",
    }

    def _register(self, settings, dispatch):
        context = _Context(settings, dispatch)
        with mock.patch.object(hermes_switchyard, "_load_skill_context", _loader()):
            hermes_switchyard.register(context)
        return context

    def _automatic_hook(self, context):
        return next(hook for hook in context.hooks["pre_llm_call"] if hasattr(hook, "post_tool_call"))

    def test_register_does_not_record_by_default(self):
        dispatch = mock.Mock(return_value=json.dumps({"success": True, "name": SKILL, "content": BODY}))
        context = self._register(self.SETTINGS, dispatch)
        hook = self._automatic_hook(context)
        self.assertIn(hook.post_tool_call, context.hooks["post_tool_call"])

        result = hook(user_message=TASK, session_id="s1", turn_id="t1", task_id="task-1")
        self.assertEqual(result["context"], format_preloaded_skill(SKILL, BODY))
        dispatch.assert_not_called()

    def test_opt_in_records_the_view_for_the_task(self):
        dispatch = mock.Mock(return_value=json.dumps({"success": True, "name": SKILL, "content": BODY}))
        settings = dict(self.SETTINGS, automatic_skill_record_skill_view=True)
        hook = self._automatic_hook(self._register(settings, dispatch))
        hook(user_message=TASK, session_id="s1", turn_id="t1", task_id="task-1")
        dispatch.assert_called_once_with("skill_view", {"name": SKILL}, task_id="task-1")

        dispatch.return_value = json.dumps({"success": True, "status": "unchanged", "name": SKILL, "dedup": True})
        result = hook(user_message=TASK, session_id="s1", turn_id="t2", task_id="task-1")
        self.assertEqual(result["metadata"]["skill_recommendation"]["status"], "already_loaded")

    def test_opt_in_record_can_report_setup_after_plain_view(self):
        dispatch = mock.Mock(return_value=json.dumps({"success": True, "name": SKILL, "setup_needed": True}))
        hook = self._automatic_hook(self._register(dict(self.SETTINGS, automatic_skill_record_skill_view=True), dispatch))
        result = hook(user_message=TASK, session_id="s1", turn_id="t1", task_id="task-1")
        self.assertNotIn("context", result)
        self.assertEqual(hook.last_receipt["consumer_status"], "setup_needed")


class RefetchObservationTests(HermesHomeTestCase):
    def _view(self, hook, name, *, result=None, session="s1", turn="t1", file_path=None):
        args = {"name": name}
        if file_path is not None:
            args["file_path"] = file_path
        if result is None:
            result = json.dumps({"success": True, "name": name, "content": BODY})
        hook.post_tool_call(tool_name="skill_view", args=args, result=result, session_id=session, turn_id=turn)

    def test_pre_load_starts_observed_with_no_refetch(self):
        hook = _hook()
        hook(user_message=TASK, session_id="s1", turn_id="t1")
        receipt = _history()[0]["receipt"]
        self.assertEqual(receipt["model_skill_views"], [])
        self.assertIs(receipt["skill_refetched"], False)
        # The latest-receipt file carries no observation.
        self.assertNotIn("model_skill_views", hook.last_receipt)

    def test_setup_response_is_not_a_model_load_and_a_ready_view_unblocks_routing(self):
        hook = _hook()
        hook(user_message=f"Use {SKILL}", session_id="s1", turn_id="t1")
        self._view(hook, SKILL, result=json.dumps({"success": True, "setup_needed": True}))
        self.assertEqual(_history()[0]["receipt"]["model_skill_views"], [])
        hook(user_message=TASK, session_id="s1", turn_id="t2")
        self.assertIsNone(hook.last_receipt["selected"])
        self._view(hook, SKILL, turn="t2", result={"success": True, "readiness_status": "available"})
        hook(user_message=TASK, session_id="s1", turn_id="t3")
        self.assertEqual(hook.last_receipt["consumer_status"], "loaded")

    def test_setup_and_available_views_share_the_routing_catalog_identity(self):
        for qualified in (f"devops/{SKILL}", f"plugin:{SKILL}"):
            for blocked, ready in ((SKILL, qualified), (qualified, SKILL)):
                with self.subTest(blocked=blocked, ready=ready), mock.patch(
                    "hermes_switchyard.automatic.discover_available_skill_candidates", return_value=CANDIDATES
                ):
                    hook = _hook(configured_candidates=[dict(CANDIDATES[0], name=qualified)])
                    hook(user_message=f"Use {qualified}", session_id="s1", turn_id="t1")
                    self._view(hook, blocked, result={"success": True, "name": SKILL, "setup_needed": True})
                    hook(user_message=TASK, session_id="s1", turn_id="t2")
                    self.assertIsNone(hook.last_receipt["selected"])
                    self._view(hook, ready, turn="t2", result={
                        "success": True, "name": SKILL, "readiness_status": "available",
                    })
                    hook(user_message=TASK, session_id="s1", turn_id="t3")
                    self.assertEqual(hook.last_receipt["selected"], qualified)

    def test_ambiguous_short_name_cannot_clear_a_specific_setup_hold(self):
        qualified = f"devops/{SKILL}"
        catalog = [dict(CANDIDATES[0], name=qualified), dict(CANDIDATES[1], name=f"other/{SKILL}")]
        with mock.patch("hermes_switchyard.automatic.discover_available_skill_candidates", return_value=()):
            hook = _hook(configured_candidates=catalog)
            hook(user_message=f"Use {qualified}", session_id="s1", turn_id="t1")
            self._view(hook, qualified, result={"success": True, "setup_needed": True})
            self._view(hook, SKILL, result={"success": True, "name": SKILL, "readiness_status": "available"})
            hook(user_message=TASK, session_id="s1", turn_id="t2")
            self.assertEqual(hook.last_receipt["candidate_count"], 1)
            self.assertNotEqual(hook.last_receipt["selected"], qualified)

    def test_configured_subset_cannot_hide_an_ambiguous_view(self):
        qualified = f"devops/{SKILL}"
        catalog = [dict(CANDIDATES[0], name=qualified), dict(CANDIDATES[1], name=f"other/{SKILL}")]
        with mock.patch("hermes_switchyard.automatic.discover_available_skill_candidates", return_value=catalog):
            hook = _hook(configured_candidates=catalog[:1])
            hook(user_message=f"Use {qualified}", session_id="s1", turn_id="t1")
            self._view(hook, qualified, result={"success": True, "setup_needed": True})
            ready = {"success": True, "name": SKILL, "readiness_status": "available"}
            self._view(hook, SKILL, result=ready)
            hook(user_message=TASK, session_id="s1", turn_id="t2")
            self.assertIsNone(hook.last_receipt["selected"])
            self._view(hook, qualified, turn="t2", result=ready)
            hook(user_message=TASK, session_id="s1", turn_id="t3")
            self.assertEqual(hook.last_receipt["selected"], qualified)

    def test_bypass_cannot_use_a_configured_subset_to_clear_a_qualified_hold(self):
        qualified = f"devops/{SKILL}"
        catalog = [dict(CANDIDATES[0], name=qualified), dict(CANDIDATES[1], name=f"other/{SKILL}")]
        ready = {"success": True, "name": SKILL, "readiness_status": "available"}
        with mock.patch(
            "hermes_switchyard.automatic.discover_available_skill_candidates", return_value=catalog
        ) as discover:
            hook = _hook(configured_candidates=catalog[:1])
            hook(user_message=f"Use {qualified}", session_id="s1", turn_id="t1")
            self._view(hook, qualified, result={"success": True, "setup_needed": True})
            discover.reset_mock()
            hook(user_message="Thanks", session_id="s1", turn_id="t2")
            self._view(hook, SKILL, turn="t2", result=ready)
            discover.assert_not_called()
            hook(user_message=TASK, session_id="s1", turn_id="t3")
            self.assertIsNone(hook.last_receipt["selected"])

    def test_available_view_clears_a_short_hold_recorded_before_discovery(self):
        qualified = f"devops/{SKILL}"
        catalog = [dict(CANDIDATES[0], name=qualified), CANDIDATES[1]]
        setup = {"success": True, "name": SKILL, "setup_needed": True}
        ready = {"success": True, "name": SKILL, "readiness_status": "available"}
        with mock.patch(
            "hermes_switchyard.automatic.discover_available_skill_candidates", return_value=catalog
        ) as discover:
            hook = _hook(configured_candidates=None, min_catalog_size=0)
            for session in ("s1", "s2"):
                hook(user_message="Thanks", session_id=session, turn_id="t1")
                self._view(hook, SKILL, session=session, result=setup)
            discover.assert_not_called()
            hook(user_message=TASK, session_id="s1", turn_id="t2")
            self.assertIsNone(hook.last_receipt["selected"])
            self._view(hook, SKILL, turn="t2", result=ready)
            hook(user_message=TASK, session_id="s1", turn_id="t3")
            self.assertEqual(hook.last_receipt["selected"], qualified)
            hook(user_message=TASK, session_id="s2", turn_id="t2")
            self.assertIsNone(hook.last_receipt["selected"])

    def test_available_view_refreshes_stale_discovery_without_a_fingerprint_change(self):
        from hermes_switchyard import automatic

        catalog = [dict(CANDIDATES[0], name=f"devops/{SKILL}", setup_needed=True), CANDIDATES[1]]
        listing = mock.Mock(return_value={"skills": catalog})
        automatic.clear_skill_discovery_cache()
        self.addCleanup(automatic.clear_skill_discovery_cache)
        hook = _hook(configured_candidates=None, min_catalog_size=0)
        with (mock.patch.object(automatic, "_discovery_fingerprint", return_value="same-profile"),
              mock.patch.object(automatic, "require_host_attr", return_value=listing)):
            hook(user_message=TASK, session_id="s1", turn_id="t1")
            self.assertIsNone(hook.last_receipt["selected"])
            catalog[0]["setup_needed"] = False
            self._view(hook, CANDIDATES[1]["name"], result={"success": True, "readiness_status": "available"})
            hook(user_message=TASK, session_id="s1", turn_id="t2")
            listing.assert_called_once()
            self.assertIsNone(hook.last_receipt["selected"])
            self._view(hook, SKILL, turn="t2", result={
                "success": True, "name": SKILL, "readiness_status": "available",
            })
            hook(user_message=TASK, session_id="s1", turn_id="t3")
            self.assertEqual(hook.last_receipt["selected"], catalog[0]["name"])
            self.assertEqual(listing.call_count, 2)

    def test_inflight_discovery_cannot_cache_setup_after_an_available_view(self):
        from hermes_switchyard import automatic

        self.addCleanup(automatic.clear_skill_discovery_cache)
        stale = {"skills": [dict(CANDIDATES[0], setup_needed=True), CANDIDATES[1]]}

        def snapshots(hook):
            yield stale
            # Deliver the view between the registry snapshot and cache publication.
            self._view(hook, SKILL, result={"success": True, "readiness_status": "available"})
            yield stale
            yield {"skills": CANDIDATES}

        for cold in (False, True):
            automatic.clear_skill_discovery_cache()
            hook = _hook(configured_candidates=None, min_catalog_size=0)
            listing = mock.Mock(side_effect=snapshots(hook))
            with (self.subTest(cold=cold),
                  mock.patch.object(automatic, "_discovery_fingerprint", return_value="same-profile"),
                  mock.patch.object(automatic, "require_host_attr", return_value=listing)):
                hook(user_message=TASK, session_id="s1", turn_id="t1")
                self.assertIsNone(hook.last_receipt["selected"])
                if cold:
                    automatic.clear_skill_discovery_cache()
                automatic.discover_available_skill_candidates(force_refresh=True)
                hook(user_message=TASK, session_id="s1", turn_id="t2")
                self.assertEqual(hook.last_receipt["selected"], SKILL)
                self.assertEqual(listing.call_count, 3)

    def test_repeat_view_of_the_pre_loaded_skill_is_a_refetch(self):
        hook = _hook()
        hook(user_message=TASK, session_id="s1", turn_id="t1")
        hook(user_message="Thanks, and fix the printer queue too", session_id="s1", turn_id="t2")
        recorded_at = _history()[0]["recorded_at"]
        self._view(hook, SKILL)
        records = _history()
        self.assertEqual([record["turn_id"] for record in records], ["t1", "t2"])
        self.assertEqual(records[0]["recorded_at"], recorded_at)
        self.assertEqual(records[0]["receipt"]["model_skill_views"], [SKILL])
        self.assertIs(records[0]["receipt"]["skill_refetched"], True)
        self.assertTrue(receipt_history.validate_history_record(records[0]))

        stats = receipt_history.compute_stats(records)
        self.assertEqual(stats["skill_refetched"], 1)
        self.assertEqual(stats["skill_refetch_eligible_turns"], 1)
        self.assertEqual(stats["skill_refetch_rate"], 1.0)
        self.assertEqual(stats["skill_view_observed_turns"], 2)

    def test_other_skill_linked_files_and_failures_are_not_refetches(self):
        hook = _hook()
        hook(user_message=TASK, session_id="s1", turn_id="t1")
        self._view(hook, SKILL, file_path="references/compose.md")
        self._view(hook, SKILL, result=json.dumps({"success": False, "error": "not found"}))
        self._view(hook, "network-printer-operations")
        self._view(hook, "network-printer-operations")
        hook.post_tool_call(tool_name="read_file", args={"name": SKILL}, result="{}", session_id="s1", turn_id="t1")
        self._view(hook, SKILL, turn="other-turn")
        receipt = _history()[0]["receipt"]
        self.assertEqual(receipt["model_skill_views"], ["network-printer-operations"])
        self.assertIs(receipt["skill_refetched"], False)

    def test_only_catalog_or_resolved_names_are_kept(self):
        hook = _hook()
        hook(user_message=TASK, session_id="s1", turn_id="t1")
        self._view(hook, "private text the model typed", result="spilled preview, not JSON")
        self._view(hook, "category/docker-management", result=json.dumps({"success": True, "name": SKILL}))
        self._view(hook, "network-printer-operations", result="spilled preview, not JSON")
        receipt = _history()[0]["receipt"]
        self.assertEqual(receipt["model_skill_views"], [SKILL, "network-printer-operations"])
        self.assertIs(receipt["skill_refetched"], True)

    def test_path_form_catalog_name_matches_the_resolved_view(self):
        catalog = [{"name": "devops/docker-management", "description": CANDIDATES[0]["description"]}]
        hook = _hook(configured_candidates=catalog)
        hook(user_message=TASK, session_id="s1", turn_id="t1")
        self.assertEqual(hook.last_receipt["selected"], "devops/docker-management")
        self._view(hook, SKILL)
        receipt = _history()[0]["receipt"]
        self.assertEqual(receipt["model_skill_views"], [SKILL])
        self.assertIs(receipt["skill_refetched"], True)

    def test_failed_write_is_retried_by_the_next_view(self):
        hook = _hook()
        hook(user_message=TASK, session_id="s1", turn_id="t1")
        with mock.patch.object(receipt_history, "update_turn_receipt", return_value=False):
            self._view(hook, SKILL)
        self.assertEqual(_history()[0]["receipt"]["model_skill_views"], [])
        self._view(hook, SKILL)
        self.assertIs(_history()[0]["receipt"]["skill_refetched"], True)

    def test_ids_that_history_would_rewrite_are_not_observed(self):
        hook = _hook()
        hook(user_message=TASK, session_id="bad id with spaces", turn_id="t1")
        self.assertNotIn("model_skill_views", _history()[0]["receipt"])

    def test_explicit_override_is_not_counted_as_an_abstention(self):
        hook = _hook()
        hook(user_message="Use network-printer-operations to clear the queue", session_id="s1", turn_id="t1")
        self.assertEqual(hook.last_receipt["abstention_reason"], "explicit_override")
        self._view(hook, "network-printer-operations")
        stats = receipt_history.compute_stats(_history())
        self.assertEqual(stats["abstained_then_model_loaded"], 0)
        self.assertIsNone(stats["abstained_then_model_loaded_rate"])

    def test_wow_reports_observed_refetches(self):
        from hermes_switchyard import wow

        hook = _hook()
        hook(user_message=TASK, session_id="s1", turn_id="t1")
        self._view(hook, SKILL)
        metric = wow.build_report(days=7, plugin_registered=True)["metrics"]["skills_refetched"]
        self.assertEqual(metric, {"count": 1, "n": 1, "status": "observed"})

    def test_turn_without_ids_is_not_observed(self):
        hook = _hook()
        hook(user_message=TASK, session_id="s1")
        receipt = _history()[0]["receipt"]
        self.assertNotIn("model_skill_views", receipt)
        self.assertNotIn("skill_refetched", receipt)
        self.assertEqual(receipt_history.compute_stats(_history())["skill_refetch_rate"], None)

    def test_abstained_turn_counts_a_model_load_neutrally(self):
        hook = _hook()
        hook(user_message="Summarize the quarterly roadmap themes", session_id="s1", turn_id="t1")
        self._view(hook, SKILL)
        receipt = _history()[0]["receipt"]
        self.assertIsNone(receipt["selected"])
        self.assertEqual(receipt["model_skill_views"], [SKILL])
        self.assertNotIn("skill_refetched", receipt)
        stats = receipt_history.compute_stats(_history())
        self.assertEqual(stats["abstained_then_model_loaded"], 1)
        self.assertEqual(stats["abstained_then_model_loaded_rate"], 1.0)
        self.assertEqual(stats["skill_refetched"], 0)

    def test_local_150_char_turn_id_observes_refetch_and_abstention_load(self):
        local_session = "local-" + "a" * 64
        turn_load = f"{local_session}:{local_session}:01234567"
        turn_abstain = f"{local_session}:{local_session}:89abcdef"
        hook = _hook()
        hook(user_message=TASK, session_id=local_session, turn_id=turn_load, task_id=local_session, platform="tui")
        self._view(hook, SKILL, session=local_session, turn=turn_load)
        hook(
            user_message="Summarize the quarterly roadmap themes",
            session_id=local_session, turn_id=turn_abstain, task_id=local_session, platform="tui",
        )
        self._view(hook, SKILL, session=local_session, turn=turn_abstain)
        records = _history()
        self.assertEqual([record["turn_id"] for record in records], [turn_load, turn_abstain])
        self.assertEqual(records[0]["receipt"]["model_skill_views"], [SKILL])
        self.assertIs(records[0]["receipt"]["skill_refetched"], True)
        self.assertEqual(records[1]["receipt"]["model_skill_views"], [SKILL])
        stats = receipt_history.compute_stats(records)
        self.assertEqual(stats["skill_view_observed_turns"], 2)
        self.assertEqual(stats["skill_refetched"], 1)
        self.assertEqual(stats["abstained_then_model_loaded"], 1)

    def test_views_are_bounded(self):
        catalog = [{"name": f"skill-{index}", "description": "Synthetic"} for index in range(20)]
        hook = _hook(configured_candidates=CANDIDATES + catalog)
        hook(user_message=TASK, session_id="s1", turn_id="t1")
        for index in range(20):
            self._view(hook, f"skill-{index}")
        self.assertEqual(len(_history()[0]["receipt"]["model_skill_views"]), receipt_state.MAX_MODEL_SKILL_VIEWS)

    def test_observer_never_raises(self):
        hook = _hook()
        hook(user_message=TASK, session_id="s1", turn_id="t1")
        with mock.patch.object(receipt_history, "update_turn_receipt", side_effect=OSError("disk")):
            self.assertIsNone(hook.post_tool_call(
                tool_name="skill_view", args={"name": SKILL}, result=object(), session_id="s1", turn_id="t1",
            ))


class ReceiptSchemaTests(unittest.TestCase):
    def _receipt(self, **fields):
        from hermes_switchyard.automatic import build_routing_receipt

        receipt = build_routing_receipt({
            "status": "selected", "selected": SKILL, "source": "local",
            "hosted_attempted": False, "hosted_skipped": "local_confident",
            "cache_hit": False, "candidate_count": 2,
        })
        receipt.update({
            "consumer_status": "loaded", "loaded_skill": SKILL, "loaded_source": "local",
            "skill_load_verified": True, "advisory_only": False,
            "delivery_status": "delivered", "adoption_status": "adopted", "outcome_status": "unverified",
        })
        receipt.update(fields)
        return receipt

    def test_observation_must_agree_with_the_views(self):
        valid = self._receipt(model_skill_views=[SKILL], skill_refetched=True)
        self.assertIsNotNone(receipt_state.canonicalize_receipt(valid))
        for bad in (
            {"model_skill_views": [SKILL], "skill_refetched": False},
            {"model_skill_views": [SKILL]},
            {"skill_refetched": True},
            {"model_skill_views": [SKILL, SKILL], "skill_refetched": True},
            {"model_skill_views": ["not a name!"], "skill_refetched": False},
            {"model_skill_views": "docker-management", "skill_refetched": True},
            {"model_skill_views": [f"s{index}" for index in range(17)], "skill_refetched": False},
        ):
            with self.subTest(bad=bad):
                self.assertIsNone(receipt_state.canonicalize_receipt(self._receipt(**bad)))

    def test_new_statuses_cannot_claim_a_load(self):
        for status, adoption in (("load_deferred", "not_adopted"), ("already_loaded", "adopted")):
            base = {
                "consumer_status": status, "loaded_skill": None, "loaded_source": None,
                "skill_load_verified": False, "adoption_status": adoption,
            }
            self.assertIsNotNone(receipt_state.canonicalize_receipt(self._receipt(**base)))
            self.assertIsNone(receipt_state.canonicalize_receipt(self._receipt(**dict(base, loaded_skill=SKILL))))
            self.assertIsNone(receipt_state.canonicalize_receipt(self._receipt(**dict(base, skill_load_verified=True))))

    def test_deferred_load_is_unknown_not_a_failed_outcome_label(self):
        receipt = self._receipt(
            consumer_status="load_deferred", loaded_skill=None, loaded_source=None,
            skill_load_verified=False, adoption_status="not_adopted",
        )
        self.assertEqual(outcome_labels._skill_label(receipt), outcome_labels.UNKNOWN)

    def test_human_receipt_names_the_new_states(self):
        deferred = receipt_state.canonicalize_receipt(self._receipt(
            consumer_status="load_deferred", loaded_skill=None, loaded_source=None,
            skill_load_verified=False, adoption_status="not_adopted",
        ))
        self.assertIn("Skill load: Deferred", receipt_output.format_routing_receipt(deferred))
        observed = receipt_state.canonicalize_receipt(self._receipt(model_skill_views=[SKILL], skill_refetched=True))
        text = receipt_output.format_routing_receipt(observed)
        self.assertIn(f"Model skill_view loads this turn: {SKILL}", text)
        self.assertIn("Selected skill re-fetched: yes", text)


class UpdateTurnReceiptTests(HermesHomeTestCase):
    def test_update_needs_both_ids_and_an_existing_record(self):
        hook = _hook()
        hook(user_message=TASK, session_id="s1", turn_id="t1")
        receipt = _history()[0]["receipt"]
        self.assertFalse(receipt_history.update_turn_receipt(receipt, session_id="s1"))
        self.assertFalse(receipt_history.update_turn_receipt(receipt, session_id="s1", turn_id="missing"))
        self.assertFalse(receipt_history.update_turn_receipt({"bad": True}, session_id="s1", turn_id="t1"))
        self.assertTrue(receipt_history.update_turn_receipt(receipt, session_id="s1", turn_id="t1"))
        self.assertEqual(len(_history()), 1)


if __name__ == "__main__":
    unittest.main()
