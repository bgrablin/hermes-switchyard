"""Offline checks for the hermetic native whole-turn A/B benchmark harness."""
from __future__ import annotations

import io
import json
import os
import re
import stat
import sys
import tempfile
import threading
import types
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from evaluation.benchmark import native_ab
from scripts import check_portability

STOCK_60 = native_ab.Arm("stock", 60)
NAMES_256 = native_ab.skill_arms(["switchyard-names"], [256])[0]
DESCRIPTIONS_256 = native_ab.skill_arms(["switchyard-descriptions"], [256])[0]

OPERATOR_ENV = {
    "PATH": "/usr/bin",
    "LANG": "C.UTF-8",
    "HASS_TOKEN": "fixture-key-value",
    "HA_URL": "http://ha.invalid",
    "SLACK_BOT_TOKEN": "fixture-key-value",
    "TELEGRAM_BOT_TOKEN": "fixture-key-value",
    "DISCORD_TOKEN": "fixture-key-value",
    "GITHUB_TOKEN": "fixture-key-value",
    "HERMES_HOME": "operator-home",
    "OPENROUTER_API_KEY": "fixture-key-value",
    "TYPESAFE_API_KEY": "fixture-key-value",
    "ANTHROPIC_API_KEY": "fixture-key-value",
}
UNRELATED = ("HASS_TOKEN", "HA_URL", "SLACK_BOT_TOKEN", "TELEGRAM_BOT_TOKEN", "DISCORD_TOKEN", "GITHUB_TOKEN")


def _home(root: Path, arm: native_ab.Arm, *, provider: str = "openrouter", catalog: str = "small-12"):
    return native_ab.build_hermetic_home(
        root / native_ab.session_slug(arm.id), arm=arm, catalog_name=catalog,
        skills=native_ab.load_catalog(catalog), provider=provider,
        credential_source=OPERATOR_ENV, base_env=OPERATOR_ENV,
    )


def _event(event: str, task: str = "t1", **fields):
    return {"event": event, "task_id": task, "instance": "i1", **fields}


def _usage(input_tokens=100, output=20, read=0, write=0, reasoning=0):
    return {"input_tokens": input_tokens, "output_tokens": output, "cache_read_input_tokens": read,
            "cache_creation_input_tokens": write, "reasoning_tokens": reasoning}


class HermeticHomeTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)

    def tearDown(self):
        self._temp.cleanup()

    def test_config_disables_lazy_installs_and_sets_index_width(self):
        home = _home(self.root, STOCK_60)
        config = (home.home_dir / "config.yaml").read_text(encoding="utf-8")
        self.assertIn("security:\n  allow_lazy_installs: false\n", config)
        self.assertIn("skills:\n  index_desc_limit: 60\n", config)
        self.assertEqual(home.env["HERMES_DISABLE_LAZY_INSTALLS"], "1")
        self.assertEqual(home.env["HERMES_HOME"], str(home.home_dir))
        self.assertEqual(home.env["HERMES_BUNDLED_PLUGINS"], str(home.bundled_dir))
        self.assertEqual(list(home.bundled_dir.iterdir()), [])

    def test_stock_arm_enables_only_the_observer(self):
        home = _home(self.root, STOCK_60)
        config = (home.home_dir / "config.yaml").read_text(encoding="utf-8")
        enabled = config.split("  enabled:\n", 1)[1]
        self.assertEqual(enabled, "    - e2e-observer\n")
        self.assertFalse((home.home_dir / "plugins" / "hermes-switchyard").exists())

    def test_switchyard_arm_installs_plugin_with_arm_settings(self):
        home = _home(self.root, DESCRIPTIONS_256)
        config = (home.home_dir / "config.yaml").read_text(encoding="utf-8")
        self.assertIn("    - hermes-switchyard\n", config)
        self.assertIn("automatic_skill_hosted_detail: \"descriptions\"", config)
        self.assertIn("adaptive_reasoning_effort: false", config)
        self.assertIn("index_desc_limit: 256", config)
        plugin = home.home_dir / "plugins" / "hermes-switchyard"
        self.assertTrue((plugin / "plugin.yaml").is_file())
        self.assertTrue((plugin / "hermes_switchyard" / "automatic.py").is_file())
        self.assertFalse((plugin / "tests").exists())

    def test_unrelated_tokens_are_stripped(self):
        home = _home(self.root, STOCK_60)
        for name in UNRELATED:
            self.assertNotIn(name, home.env)
            self.assertNotIn(name, home.credentials)
        self.assertEqual(home.credentials, {"OPENROUTER_API_KEY": "fixture-key-value"})
        self.assertNotIn("TYPESAFE_API_KEY", home.env)
        self.assertNotIn("ANTHROPIC_API_KEY", home.env)
        self.assertEqual(home.env["PATH"], "/usr/bin")
        self.assertEqual(home.env["LANG"], "C.UTF-8")

    def test_switchyard_arm_adds_only_jev_credentials(self):
        home = _home(self.root, NAMES_256, provider="anthropic")
        self.assertEqual(sorted(home.credentials),
                         ["ANTHROPIC_API_KEY", "OPENROUTER_API_KEY", "TYPESAFE_API_KEY"])

    def test_env_file_is_private_and_scoped(self):
        from hermes_switchyard import _win_acl

        home = _home(self.root, STOCK_60)
        env_file = home.home_dir / ".env"
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(env_file.stat().st_mode) & 0o077, 0)
        self.assertEqual(env_file.read_text(encoding="utf-8"), "OPENROUTER_API_KEY=fixture-key-value\n")
        with (
            mock.patch.object(native_ab.os, "name", "nt"),
            mock.patch.object(_win_acl, "set_private_dacl") as set_dacl,
        ):
            win_home = _home(self.root / "win-home", STOCK_60)
        set_dacl.assert_called_once_with(win_home.home_dir / ".env")

    def test_oauth_provider_writes_no_credentials(self):
        home = _home(self.root, STOCK_60, provider="openai-codex")
        self.assertEqual(home.credentials, {})
        self.assertEqual((home.home_dir / ".env").read_text(encoding="utf-8"), "")

    def test_unknown_provider_is_refused(self):
        with self.assertRaises(native_ab.HarnessInvalid):
            native_ab.allowed_credential_names("unlisted", STOCK_60)


class WorkspaceModeTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)

    def tearDown(self):
        self._temp.cleanup()

    def test_code_and_general_workspaces(self):
        code_arm, general_arm = native_ab.skill_arms(["stock"], [256], ["code", "general"], "focus")
        self.assertEqual((code_arm.id, general_arm.id), ("stock@256/code", "stock@256/general"))
        code = _home(self.root, code_arm)
        general = _home(self.root, general_arm)
        self.assertEqual((code.workspace_kind, general.workspace_kind), ("code", "general"))
        self.assertTrue((code.cwd / "pyproject.toml").is_file())
        self.assertTrue(any(code.cwd.rglob("*.py")))
        self.assertFalse(any((general.cwd / marker).exists() for marker in native_ab.PROJECT_MARKERS))
        for home in (code, general):
            self.assertNotEqual(home.cwd, home.home_dir)
            self.assertNotIn(home.home_dir, home.cwd.parents)
            config = (home.home_dir / "config.yaml").read_text(encoding="utf-8")
            self.assertIn("  coding_context: focus\n", config)

    def test_general_workspace_inside_a_project_is_refused(self):
        (self.root / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
        with self.assertRaisesRegex(native_ab.HarnessInvalid, "general workspace is detected as code"):
            native_ab.make_workspace(self.root, "general")

    def test_general_workspace_inside_a_git_repository_is_refused(self):
        (self.root / ".git").mkdir()
        with self.assertRaisesRegex(native_ab.HarnessInvalid, "detected as code"):
            native_ab.make_workspace(self.root / "nested", "general")

    def test_demotion_needs_code_cwd_and_focus(self):
        skills = native_ab.load_catalog("scaled-247")
        cases = {("code", "focus"): True, ("code", "auto"): False, ("general", "focus"): False,
                 ("code", "on"): False}
        for (cwd_mode, context), demotes in cases.items():
            arm = native_ab.skill_arms(["stock"], [256], [cwd_mode], context)[0]
            with self.subTest(cwd_mode=cwd_mode, context=context):
                self.assertEqual(arm.demotes_non_coding, demotes)
                demoted = native_ab.demoted_categories(arm, skills)
                self.assertEqual(bool(demoted), demotes)
                self.assertLessEqual(set(demoted), native_ab.NON_CODING_CATEGORIES)

    def test_skills_land_in_coding_and_non_coding_categories(self):
        self.assertEqual(native_ab.skill_category("smart-home-local-apis"), "smart-home")
        self.assertEqual(native_ab.skill_category("local-place-recommendations"), "travel")
        self.assertEqual(native_ab.skill_category("git-change-preparation"), "github")
        self.assertEqual(native_ab.skill_category("python-testing"), "software-development")
        for name in native_ab.CATALOGS:
            categories = native_ab.catalog_categories(native_ab.load_catalog(name))
            with self.subTest(catalog=name):
                self.assertTrue(set(categories) & native_ab.NON_CODING_CATEGORIES)
                self.assertTrue(set(categories) - native_ab.NON_CODING_CATEGORIES)
                self.assertEqual(sum(categories.values()), native_ab.CATALOG_SIZES[name])

    def test_synthetic_focus_index_omits_demoted_descriptions(self):
        def tokens(context):
            arm = native_ab.skill_arms(["stock"], [256], ["code"], context)[0]
            with tempfile.TemporaryDirectory() as temp:
                result = native_ab.run_skills_suite(
                    native_ab.SyntheticRunner(), work_dir=Path(temp), catalogs=["scaled-247"], arms=[arm],
                    provider="openrouter", credential_source=OPERATOR_ENV, base_env=OPERATOR_ENV, task_limit=3)
            return result["results"][0]["summary"]["total_tokens_sum"]

        self.assertLess(tokens("focus"), tokens("auto"))

    def test_session_ids_survive_the_receipt_sanitizer(self):
        pattern = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:+/-]*$")
        for arm in native_ab.skill_arms(list(native_ab.SKILL_ARM_KINDS), [60, 256], ["code", "general"]):
            slug = native_ab.session_slug(f"scaled-247.{arm.id}") + ".multi_vlan_home_automation_001"
            self.assertRegex(slug, pattern)
            self.assertLessEqual(len(slug), 128)


class ObserverTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self._home = _home(Path(self._temp.name), NAMES_256)

    def tearDown(self):
        self._temp.cleanup()

    def test_events_survive_a_plugin_reload(self):
        first = native_ab.load_observer_module(self._home.home_dir)
        first.on_pre_llm_call(session_id="s", user_message="hello", is_first_turn=True, task_id="t1")
        first.on_pre_api_request(task_id="t1", api_call_count=1, message_count=2, tool_count=3,
                                 request_messages=[{"role": "user", "content": "hello"}],
                                 request={"reasoning": {"effort": "high"}})
        # A forced reload replaces the module; the first instance's memory is gone.
        del first
        second = native_ab.load_observer_module(self._home.home_dir)
        second.on_post_api_request(task_id="t1", api_call_count=1, api_duration=0.5,
                                   usage={"input_tokens": 10, "output_tokens": 5})
        second.on_post_tool_call(tool_name="skill_view", args={"name": "docker-management"}, task_id="t1")
        events = native_ab.read_observer_log(self._home.observer_log)
        self.assertEqual([e["event"] for e in events],
                         ["pre_llm_call", "pre_api_request", "post_api_request", "post_tool_call"])
        self.assertEqual(len({e["instance"] for e in events}), 2)
        metrics = native_ab.task_metrics(events, "t1")
        self.assertEqual(metrics["main_api_calls"], 1)
        self.assertEqual(metrics["skill_view_fresh"], ["docker-management"])
        self.assertEqual(metrics["wire_efforts"], ["high"])
        self.assertEqual(metrics["observer_instances"], 2)

    def test_observer_reads_preload_marker_from_request_messages(self):
        observer = native_ab.load_observer_module(self._home.home_dir)
        content = [{"type": "text", "text": 'Task\n\n[Switchyard pre-loaded skill: "docker-management"]\nbody'}]
        observer.on_pre_api_request(task_id="t1", request_messages=[
            {"role": "system", "content": '[Switchyard pre-loaded skill: "ignored"]'},
            {"role": "user", "content": content},
        ])
        event = native_ab.read_observer_log(self._home.observer_log)[0]
        self.assertEqual(event["preloaded_skills"], ["docker-management"])

    def test_observer_normalizes_usage_and_effort_shapes(self):
        observer = native_ab.load_observer_module(self._home.home_dir)
        self.assertEqual(observer.normalize_usage({"input_tokens": 1, "output_tokens": 2, "cache_read_tokens": 3,
                                                   "cache_write_tokens": 4, "reasoning_tokens": 5}),
                         _usage(1, 2, 3, 4, 5))
        self.assertEqual(observer.normalize_usage({"input_tokens": 1, "cache_read_input_tokens": 7,
                                                   "cache_creation_input_tokens": 8})["cache_creation_input_tokens"], 8)
        self.assertIsNone(observer.normalize_usage(None)["input_tokens"])
        self.assertEqual(observer.wire_effort({"reasoning_effort": "low"}), "low")
        self.assertEqual(observer.wire_effort({"extra_body": {"reasoning": {"effort": "medium"}}}), "medium")
        self.assertEqual(observer.wire_effort({"output_config": {"effort": "max"}}), "max")
        self.assertEqual(observer.wire_effort({"thinking": {"type": "disabled"}}), "none")
        self.assertEqual(observer.wire_effort({"method": "POST", "body": {"reasoning": {"effort": "high"}}}), "high")
        self.assertEqual(observer.wire_effort({"method": "POST", "body": {"thinking": {"type": "disabled"}}}), "none")
        self.assertIsNone(observer.wire_effort(None))

    def test_linked_file_view_is_not_a_refetch(self):
        observer = native_ab.load_observer_module(self._home.home_dir)
        content = [{"type": "text", "text": 'Task\n\n[Switchyard pre-loaded skill: "docker-management"]\nbody'}]
        observer.on_pre_api_request(task_id="t1", api_call_count=1,
                                    request_messages=[{"role": "user", "content": content}])
        observer.on_post_api_request(task_id="t1", api_call_count=1, usage=_usage())
        observer.on_post_tool_call(tool_name="skill_view", args={"name": "docker-management",
                                                                  "file_path": "references/a.md"}, task_id="t1")
        events = native_ab.read_observer_log(self._home.observer_log)
        self.assertTrue(events[-1]["linked_file"])
        metrics = native_ab.task_metrics(events, "t1")
        self.assertEqual(metrics["preloaded_skills"], ["docker-management"])
        self.assertEqual(metrics["skill_view_linked_file"], ["docker-management"])
        self.assertEqual(metrics["skill_view_calls"], 0)
        self.assertEqual(metrics["skill_view_refetch"], [])
        self.assertEqual(metrics["skill_view_fresh"], [])

    def test_malformed_log_fails_loudly(self):
        self._home.observer_log.write_text('{"event": "pre_api_request"}\nnot json\n', encoding="utf-8")
        with self.assertRaisesRegex(native_ab.ValidityError, "line 2"):
            native_ab.read_observer_log(self._home.observer_log)


class ValidityTests(unittest.TestCase):
    def test_refetch_and_fresh_views_are_distinguished(self):
        events = [
            _event("pre_api_request", api_call_count=1, preloaded_skills=["docker-management"]),
            _event("post_api_request", api_call_count=1, **_usage()),
            _event("post_tool_call", tool_name="skill_view", skill_name="benchmark/docker-management"),
            _event("post_tool_call", tool_name="skill_view", skill_name="postgres-patterns"),
            _event("post_tool_call", tool_name="skill_view", skill_name="docker-management", linked_file=True),
            _event("post_tool_call", tool_name="terminal"),
            _event("post_api_request", task="other", **_usage()),
        ]
        metrics = native_ab.task_metrics(events, "t1")
        self.assertEqual(metrics["skill_view_calls"], 2)
        self.assertEqual(metrics["skill_view_refetch"], ["benchmark/docker-management"])
        self.assertEqual(metrics["skill_view_fresh"], ["postgres-patterns"])
        self.assertEqual(metrics["skill_view_linked_file"], ["docker-management"])
        self.assertEqual(metrics["main_api_calls"], 1)

    def test_zero_main_api_calls_fails(self):
        metrics = native_ab.task_metrics([_event("pre_llm_call")], "t1")
        with self.assertRaisesRegex(native_ab.ValidityError, "main_api_calls == 0"):
            native_ab.assert_task_valid(metrics, arm=STOCK_60, switchyard=None)

    def test_missing_preload_telemetry_fails(self):
        metrics = native_ab.task_metrics([_event("pre_api_request"), _event("post_api_request", **_usage())], "t1")
        with self.assertRaisesRegex(native_ab.ValidityError, "preloaded_context_seen is False"):
            native_ab.assert_task_valid(metrics, arm=NAMES_256,
                                        switchyard={"selected": "docker-management", "consumer_status": "loaded"})

    def test_preload_of_a_different_skill_fails(self):
        metrics = native_ab.task_metrics([_event("pre_api_request", preloaded_skills=["postgres-patterns"]),
                                          _event("post_api_request", **_usage())], "t1")
        with self.assertRaisesRegex(native_ab.ValidityError, "does not match"):
            native_ab.assert_task_valid(metrics, arm=NAMES_256,
                                        switchyard={"selected": "docker-management", "consumer_status": "loaded"})

    def test_deferred_load_and_abstention_do_not_require_preload(self):
        metrics = native_ab.task_metrics([_event("pre_api_request"), _event("post_api_request", **_usage())], "t1")
        native_ab.assert_task_valid(metrics, arm=NAMES_256,
                                    switchyard={"selected": "docker-management", "consumer_status": "load_deferred"})
        native_ab.assert_task_valid(metrics, arm=NAMES_256, switchyard={"selected": None})

    def test_errored_turn_fails_even_after_a_completed_request(self):
        metrics = native_ab.task_metrics([_event("pre_api_request"), _event("post_api_request", **_usage())], "t1")
        self.assertEqual(metrics["main_api_calls"], 1)
        with self.assertRaisesRegex(native_ab.HarnessInvalid,
                                    r"turn failed with TimeoutError after 1 completed main API request"):
            native_ab.assert_task_valid(metrics, arm=STOCK_60, switchyard=None, error_type="TimeoutError")

    def test_errored_turn_without_requests_names_the_error_type(self):
        metrics = native_ab.task_metrics([_event("pre_llm_call")], "t1")
        with self.assertRaises(native_ab.HarnessInvalid) as caught:
            native_ab.assert_task_valid(metrics, arm=STOCK_60, switchyard=None,
                                        error_type="AuthenticationError: key sk-fixture is bad")
        message = str(caught.exception)
        self.assertIn("AuthenticationError", message)
        self.assertIn("after 0 completed", message)
        self.assertNotIn("sk-fixture", message)
        self.assertNotIn("bad", message)
        self.assertEqual(native_ab.safe_error_type("httpx.ReadTimeout: details"), "httpx.ReadTimeout")
        self.assertEqual(native_ab.safe_error_type(": no name"), "Exception")

    def test_missing_receipt_is_not_an_abstention(self):
        metrics = native_ab.task_metrics([_event("pre_api_request"), _event("post_api_request", **_usage())], "t1")
        for arm in (NAMES_256, DESCRIPTIONS_256):
            with self.subTest(arm=arm.id), self.assertRaisesRegex(native_ab.HarnessInvalid, "no Switchyard receipt"):
                native_ab.assert_task_valid(metrics, arm=arm, switchyard=None)
        native_ab.assert_task_valid(metrics, arm=STOCK_60, switchyard=None)
        native_ab.assert_task_valid(metrics, arm=native_ab.abba_arm("B"), switchyard=None)

    def test_suite_fails_on_errored_turns_and_missing_receipts(self):
        for fault, arm, message in (("turn_error", STOCK_60, "turn failed with TimeoutError"),
                                    ("no_receipt", DESCRIPTIONS_256, "no Switchyard receipt")):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temp:
                with self.assertRaisesRegex(native_ab.HarnessInvalid, message):
                    native_ab.run_skills_suite(native_ab.SyntheticRunner(faults=[fault]), work_dir=Path(temp),
                                               catalogs=["small-12"], arms=[arm], provider="openrouter",
                                               credential_source=OPERATOR_ENV, base_env=OPERATOR_ENV)
        with tempfile.TemporaryDirectory() as temp, self.assertRaisesRegex(native_ab.HarnessInvalid, "TimeoutError"):
            native_ab.run_effort_abba_suite(native_ab.SyntheticRunner(faults=["turn_error"]), work_dir=Path(temp),
                                            rounds=1, provider="openrouter", credential_source=OPERATOR_ENV,
                                            base_env=OPERATOR_ENV)

    def test_incomplete_usage_is_none_not_zero(self):
        self.assertIsNone(native_ab._sum([]))
        self.assertIsNone(native_ab._sum([10, None]))
        self.assertIsNone(native_ab._sum([10, True]))
        self.assertEqual(native_ab._sum([10, 5]), 15)
        partial = _usage()
        partial["output_tokens"] = None
        partial["cache_read_input_tokens"] = None
        metrics = native_ab.task_metrics([
            _event("pre_api_request", api_call_count=1), _event("post_api_request", api_call_count=1, **_usage()),
            _event("pre_api_request", api_call_count=2), _event("post_api_request", api_call_count=2, **partial),
        ], "t1")
        self.assertEqual(metrics["usage"]["input_tokens"], 200)
        self.assertIsNone(metrics["usage"]["output_tokens"])
        self.assertIsNone(metrics["usage"]["cache_read_input_tokens"])
        self.assertFalse(metrics["usage_complete"])
        self.assertIsNone(metrics["total_input_tokens"])
        self.assertIsNone(metrics["total_tokens"])
        self.assertIsNone(metrics["cache_read_ratio"])
        block = native_ab.block_metrics([{**metrics, "wall_ms": 10.0}])
        self.assertFalse(block["usage_complete"])
        self.assertIsNone(block["total_tokens"])
        self.assertIsNone(block["cache_read_input_tokens"])

    def test_stock_arm_with_preload_context_fails(self):
        metrics = native_ab.task_metrics([_event("pre_api_request", preloaded_skills=["docker-management"]),
                                          _event("post_api_request", **_usage())], "t1")
        with self.assertRaisesRegex(native_ab.ValidityError, "stock arm"):
            native_ab.assert_task_valid(metrics, arm=STOCK_60, switchyard=None)

    def test_suite_fails_loudly_on_injected_faults(self):
        for fault, message in (("zero_calls", "main_api_calls == 0"),
                               ("drop_preload", "preloaded_context_seen is False"),
                               ("stock_preload", "stock arm")):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temp:
                runner = native_ab.SyntheticRunner(faults=[fault])
                arms = [STOCK_60] if fault != "drop_preload" else [DESCRIPTIONS_256]
                with self.assertRaisesRegex(native_ab.ValidityError, message):
                    native_ab.run_skills_suite(runner, work_dir=Path(temp), catalogs=["small-12"], arms=arms,
                                               provider="openrouter", credential_source=OPERATOR_ENV,
                                               base_env=OPERATOR_ENV)

    def test_suite_survives_a_mid_turn_reload(self):
        with tempfile.TemporaryDirectory() as temp:
            runner = native_ab.SyntheticRunner(faults=["reload_midturn"])
            result = native_ab.run_skills_suite(
                runner, work_dir=Path(temp), catalogs=["small-12"], arms=[STOCK_60, DESCRIPTIONS_256],
                provider="openrouter", credential_source=OPERATOR_ENV, base_env=OPERATOR_ENV)
        self.assertGreater(runner.reloads, 0)
        for arm in result["results"]:
            self.assertGreater(arm["observer_instances"], 1)
            for row in arm["rows"]:
                self.assertGreaterEqual(row["main_api_calls"], 1)
                if row["skill_view_calls"]:
                    self.assertEqual(row["main_api_calls"], 2)


class CatalogTests(unittest.TestCase):
    def test_catalog_sizes_are_exact_and_nested(self):
        small = native_ab.load_catalog("small-12")
        large = native_ab.load_catalog("large-72")
        scaled = native_ab.load_catalog("scaled-247")
        self.assertEqual((len(small), len(large), len(scaled)), (12, 72, 247))
        names = {skill.name for skill in scaled}
        self.assertLessEqual({skill.name for skill in large}, names)
        self.assertLessEqual({skill.name for skill in small}, names)
        self.assertTrue(all(len(skill.description) > 60 for skill in scaled))

    def test_catalogs_are_deterministic(self):
        for name in native_ab.CATALOGS:
            self.assertEqual(native_ab.catalog_digest(native_ab.load_catalog(name)),
                             native_ab.catalog_digest(native_ab.load_catalog(name)))

    def test_skill_trees_are_valid_and_public(self):
        patterns = (check_portability.ABSOLUTE_PATH, check_portability.IPV4,
                    check_portability.PRIVATE_HOSTNAME, check_portability.TOKEN_SHAPE)
        for name, size in native_ab.CATALOG_SIZES.items():
            with self.subTest(catalog=name), tempfile.TemporaryDirectory() as temp:
                root = Path(temp) / "skills"
                self.assertEqual(native_ab.write_skill_tree(root, native_ab.load_catalog(name)), size)
                files = sorted(root.rglob("SKILL.md"))
                self.assertEqual(len(files), size)
                for path in files:
                    text = path.read_text(encoding="utf-8")
                    match = re.match(r"---\nname: ([a-z0-9-]+)\ndescription: (\".*\")\n---\n\n# ", text)
                    self.assertIsNotNone(match, path.name)
                    self.assertEqual(match.group(1), path.parent.name)
                    self.assertGreater(len(json.loads(match.group(2))), 60)
                    for pattern in patterns:
                        self.assertIsNone(pattern.search(text), (path.parent.name, pattern.pattern))

    def test_tasks_only_use_labels_present_in_the_catalog(self):
        for name in native_ab.CATALOGS:
            skills = native_ab.load_catalog(name)
            names = {skill.name for skill in skills}
            tasks = native_ab.skill_tasks(name, skills)
            self.assertTrue(tasks)
            self.assertEqual(len({task["id"] for task in tasks}), len(tasks))
            for task in tasks:
                self.assertLessEqual(set(task["expected"]), names)
                self.assertNotIn("skill", native_ab.neutral_prompt(task["task"]).split("\n\n", 1)[1].lower())
        small_ids = {task["id"] for task in native_ab.skill_tasks("small-12", native_ab.load_catalog("small-12"))}
        self.assertEqual(len(small_ids), 24)


def _row(**overrides):
    row = {
        "main_api_calls": 1, "total_tokens": 1000, "wall_ms": 100.0, "usage": _usage(read=0),
        "total_input_tokens": 900, "preloaded_context_seen": False, "skill_view_refetch": [],
        "skill_view_fresh": [], "skill_view_calls": 0, "skill_load_correct": False, "error_type": None,
    }
    row.update(overrides)
    return row


def _block(slot, ratio, tokens, wall, transition=None, *, efforts=None, usage_complete=True):
    if efforts is None:
        efforts = ["high", "low"] if slot == "B" else ["high"]
    return {"slot": slot, "metrics": {"cache_read_ratio": ratio, "total_tokens": tokens, "reasoning_tokens": 10,
                                      "wall_ms": wall, "transition_latency_ms_median": transition,
                                      "effort_transitions": 1 if transition else 0,
                                      "usage_complete": usage_complete, "wire_efforts": efforts}}


class SummaryTests(unittest.TestCase):
    def test_skill_arm_summary(self):
        rows = [
            _row(main_api_calls=1, total_tokens=1000, wall_ms=100.0, preloaded_context_seen=True,
                 skill_load_correct=True, usage=_usage(read=450), total_input_tokens=900),
            _row(main_api_calls=2, total_tokens=3000, wall_ms=300.0, preloaded_context_seen=True,
                 skill_view_refetch=["a"], skill_view_calls=1, usage=_usage(read=0), total_input_tokens=900),
            _row(main_api_calls=3, total_tokens=2000, wall_ms=200.0, skill_view_fresh=["b"], skill_view_calls=1,
                 usage=_usage(read=450), total_input_tokens=1800),
        ]
        summary = native_ab.summarize_skill_arm(rows)
        self.assertEqual(summary["main_api_calls_median"], 2.0)
        self.assertEqual(summary["total_tokens_median"], 2000.0)
        self.assertEqual(summary["wall_ms_median"], 200.0)
        self.assertEqual(summary["cache_read_ratio"], 0.25)
        self.assertEqual(summary["preload_rate"], 0.6667)
        self.assertEqual(summary["refetch_rate"], 0.5)
        self.assertEqual(summary["skill_view_fresh_total"], 1)
        self.assertEqual(summary["skill_view_refetch_total"], 1)
        self.assertEqual(summary["skill_load_correct_rate"], 0.3333)

    def test_no_preload_gives_null_refetch_rate(self):
        self.assertIsNone(native_ab.summarize_skill_arm([_row()])["refetch_rate"])

    def test_cache_ratio_is_null_without_input(self):
        self.assertIsNone(native_ab.cache_read_ratio(None, 100))
        self.assertIsNone(native_ab.cache_read_ratio(10, 0))
        self.assertEqual(native_ab.cache_read_ratio(25, 100), 0.25)

    def test_block_metrics_measure_transition_latency(self):
        rows = [
            {"main_api_calls": 2, "usage": _usage(input_tokens=100, read=0, write=400), "total_input_tokens": 500,
             "total_tokens": 600, "wall_ms": 10.0,
             "calls": [{"wire_effort": "high", "latency_ms": 50.0}, {"wire_effort": "low", "latency_ms": 70.0}]},
            {"main_api_calls": 1, "usage": _usage(input_tokens=100, read=400), "total_input_tokens": 500,
             "total_tokens": 600, "wall_ms": 10.0, "calls": [{"wire_effort": "high", "latency_ms": 90.0}]},
        ]
        metrics = native_ab.block_metrics(rows)
        self.assertEqual(metrics["cache_read_ratio"], 0.4)
        self.assertEqual(metrics["effort_transitions"], 2)
        self.assertEqual(metrics["transition_latency_ms_median"], 80.0)
        self.assertEqual(metrics["main_api_calls"], 3)
        self.assertEqual(metrics["total_tokens"], 1200)

    def test_abba_gate_passes_with_medians(self):
        blocks = [_block("A", 0.80, 1000, 100.0), _block("B", 0.78, 900, 105.0, 40.0),
                  _block("B", 0.82, 950, 95.0, 60.0), _block("A", 0.70, 1100, 110.0)]
        summary = native_ab.summarize_abba(blocks)
        self.assertEqual(summary["order"], ["A", "B", "B", "A"])
        self.assertEqual(summary["arms"]["off"]["cache_read_ratio_median"], 0.75)
        self.assertEqual(summary["arms"]["on"]["cache_read_ratio_median"], 0.8)
        self.assertEqual(summary["arms"]["off"]["total_tokens_median"], 1050.0)
        self.assertEqual(summary["arms"]["on"]["transition_latency_ms_median"], 50.0)
        self.assertIsNone(summary["arms"]["off"]["transition_latency_ms_median"])
        self.assertEqual(summary["gate"]["status"], "pass")
        self.assertTrue(all(check["passed"] for check in summary["gate"]["checks"]))

    def test_abba_gate_fails_on_cache_regression(self):
        blocks = [_block("A", 0.80, 1000, 100.0), _block("B", 0.40, 900, 100.0),
                  _block("B", 0.40, 900, 100.0), _block("A", 0.80, 1000, 100.0)]
        gate = native_ab.summarize_abba(blocks)["gate"]
        self.assertEqual(gate["status"], "fail")
        self.assertEqual([c["check"] for c in gate["checks"] if not c["passed"]], ["cache_read_ratio"])

    def test_abba_gate_fails_on_token_increase(self):
        blocks = [_block("A", 0.8, 1000, 100.0), _block("B", 0.8, 1200, 100.0),
                  _block("B", 0.8, 1200, 100.0), _block("A", 0.8, 1000, 100.0)]
        gate = native_ab.summarize_abba(blocks)["gate"]
        self.assertEqual(gate["status"], "fail")
        self.assertEqual([c["check"] for c in gate["checks"] if not c["passed"]], ["total_tokens"])

    def test_abba_gate_is_inconclusive_without_complete_data(self):
        unbalanced = [_block("A", 0.8, 1000, 100.0), _block("B", 0.8, 900, 100.0)]
        self.assertEqual(native_ab.summarize_abba(unbalanced)["gate"]["status"], "inconclusive")
        missing = [_block("A", None, 1000, 100.0), _block("B", 0.8, 900, 100.0),
                   _block("B", 0.8, 900, 100.0), _block("A", None, 1000, 100.0)]
        gate = native_ab.summarize_abba(missing)["gate"]
        self.assertEqual(gate["status"], "inconclusive")
        self.assertIn("cache_read_ratio_median unavailable", gate["reasons"])
        self.assertEqual(gate["checks"], [])

    def test_abba_gate_is_inconclusive_with_incomplete_usage(self):
        blocks = [_block("A", 0.8, 1000, 100.0), _block("B", 0.8, 900, 100.0, usage_complete=False),
                  _block("B", 0.8, 900, 100.0), _block("A", 0.8, 1000, 100.0)]
        gate = native_ab.summarize_abba(blocks)["gate"]
        self.assertEqual(gate["status"], "inconclusive")
        self.assertIn("on: 1 block(s) have incomplete token or cache usage", gate["reasons"])
        # One block without totals must not be dropped silently from the medians.
        blocks = [_block("A", 0.8, 1000, 100.0), _block("B", 0.8, None, 100.0),
                  _block("B", 0.8, 900, 100.0), _block("A", 0.8, 1000, 100.0)]
        self.assertEqual(native_ab.summarize_abba(blocks)["gate"]["status"], "inconclusive")

    def test_abba_gate_needs_observed_adaptation(self):
        def gate(b_efforts, a_efforts=("high",)):
            blocks = [_block("A", 0.8, 1000, 100.0, efforts=list(a_efforts)),
                      _block("B", 0.8, 900, 100.0, efforts=list(b_efforts)),
                      _block("B", 0.8, 900, 100.0, efforts=list(b_efforts)),
                      _block("A", 0.8, 1000, 100.0, efforts=list(a_efforts))]
            return native_ab.summarize_abba(blocks)

        unchanged = gate(["high", "high"])
        self.assertEqual(unchanged["gate"]["status"], "inconclusive")
        self.assertEqual(unchanged["arms"]["on"]["adapted_requests"], 0)
        self.assertTrue(any("adaptive effort was not observed" in r for r in unchanged["gate"]["reasons"]))
        self.assertEqual(gate([None, None])["gate"]["status"], "inconclusive")
        no_baseline = gate(["low"], a_efforts=(None,))["gate"]
        self.assertEqual(no_baseline["status"], "inconclusive")
        self.assertIn("off arm has no observed wire effort to compare against", no_baseline["reasons"])
        adapted = gate(["high", "medium"])
        self.assertEqual(adapted["gate"]["status"], "pass")
        self.assertEqual(adapted["arms"]["on"]["adapted_requests"], 2)

    def test_effort_abba_suite_with_missing_usage_is_inconclusive(self):
        with tempfile.TemporaryDirectory() as temp:
            result = native_ab.run_effort_abba_suite(
                native_ab.SyntheticRunner(faults=["no_usage"]), work_dir=Path(temp), rounds=1,
                provider="openrouter", credential_source=OPERATOR_ENV, base_env=OPERATOR_ENV)
        for run in result["runs"]:
            self.assertEqual(run["summary"]["gate"]["status"], "inconclusive")
            for block in run["blocks"]:
                self.assertFalse(block["metrics"]["usage_complete"])
                self.assertIsNone(block["metrics"]["total_tokens"])


class CliTests(unittest.TestCase):
    def _run(self, *argv):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "report.json"
            self.assertEqual(native_ab.main([*argv, "--output", str(output)]), 0)
            return json.loads(output.read_text(encoding="utf-8")), output.read_bytes()

    def test_skills_dry_run_report_schema(self):
        report, raw = self._run("--dry-run", "--suite", "skills", "--catalogs", "small-12,scaled-247",
                                "--task-limit", "6")
        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(report["mode"], "synthetic")
        self.assertTrue(report["synthetic"])
        self.assertEqual(report["evidence"], "synthetic_pipeline_check")
        self.assertEqual(report["catalogs"]["scaled-247"]["skills"], 247)
        arms = {(item["catalog"], item["arm"]) for item in report["results"]}
        self.assertEqual(len(arms), 24)
        self.assertIn(("small-12", "stock@60/general"), arms)
        self.assertIn(("scaled-247", "switchyard-descriptions@256/code"), arms)
        for item in report["results"]:
            self.assertEqual(item["summary"]["cwd_mode"], item["cwd_mode"])
            self.assertEqual(item["workspace_kind"], item["cwd_mode"])
            self.assertEqual(item["coding_context"], "auto")
            self.assertEqual(item["demoted_categories"], [])
            self.assertEqual(item["summary"]["tasks"], 6)
            self.assertEqual(item["skill_count"], native_ab.CATALOG_SIZES[item["catalog"]])
            for row in item["rows"]:
                self.assertGreaterEqual(row["main_api_calls"], 1)
                self.assertIsNotNone(row["usage"]["cache_creation_input_tokens"])
        self.assertNotIn(b"fixture-key-value", raw)
        self.assertNotIn(b"offline-only-placeholder", raw)
        _, again = self._run("--dry-run", "--suite", "skills", "--catalogs", "small-12,scaled-247",
                             "--task-limit", "6")
        self.assertEqual(raw, again)

    def test_effort_abba_dry_run(self):
        report, _ = self._run("--synthetic", "--suite", "effort-abba", "--abba-rounds", "2")
        self.assertEqual([run["cwd_mode"] for run in report["runs"]], ["code", "general"])
        for run in report["runs"]:
            self.assertEqual(run["workspace_kind"], run["cwd_mode"])
            self.assertEqual([block["slot"] for block in run["blocks"]], list("ABBAABBA"))
            self.assertTrue(all(block["arm"].endswith("/" + run["cwd_mode"]) for block in run["blocks"]))
            summary = run["summary"]
            self.assertEqual(summary["cwd_mode"], run["cwd_mode"])
            self.assertEqual(summary["arms"]["off"]["blocks"], 4)
            self.assertEqual(summary["arms"]["off"]["effort_transitions_total"], 0)
            self.assertGreater(summary["arms"]["on"]["effort_transitions_total"], 0)
            self.assertIn(summary["gate"]["status"], {"pass", "fail"})
            for block in run["blocks"]:
                self.assertEqual(block["metrics"]["turns"], len(native_ab.EFFORT_TURNS))
                self.assertIsNotNone(block["metrics"]["cache_read_ratio"])

    def test_single_cwd_mode_and_focus_demotion(self):
        report, _ = self._run("--dry-run", "--catalogs", "scaled-247", "--arms", "stock", "--desc-limits", "256",
                              "--cwd-mode", "code", "--coding-context", "focus", "--task-limit", "4")
        self.assertEqual([item["arm"] for item in report["results"]], ["stock@256/code"])
        item = report["results"][0]
        self.assertEqual(item["coding_context"], "focus")
        self.assertIn("smart-home", item["demoted_categories"])
        self.assertNotIn("software-development", item["demoted_categories"])
        self.assertGreater(report["catalogs"]["scaled-247"]["non_coding_skills"], 0)

    def test_live_budget_counts_cwd_modes(self):
        base = ["--live", "--public-synthetic-ack", "--model", "m", "--catalogs", "small-12",
                "--arms", "stock", "--desc-limits", "60"]
        self.assertEqual(native_ab.planned_turns(native_ab.parse_args([*base, "--max-turns", "48"])), 48)
        self.assertEqual(native_ab.planned_turns(
            native_ab.parse_args([*base, "--cwd-mode", "general", "--max-turns", "24"])), 24)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            native_ab.parse_args([*base, "--max-turns", "24"])

    def test_live_mode_requires_ack_model_and_budget(self):
        for argv in (["--live"], ["--live", "--public-synthetic-ack"],
                     ["--live", "--public-synthetic-ack", "--model", "m", "--max-turns", "1"],
                     ["--suite", "skills"]):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                native_ab.parse_args(argv)

    def test_empty_plans_are_refused(self):
        for argv in (["--catalogs", ""], ["--catalogs", ","], ["--arms", ""], ["--desc-limits", " , "],
                     ["--task-limit", "0"], ["--task-limit", "-1"], ["--abba-rounds", "0"],
                     ["--max-iterations", "0"]):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                native_ab.parse_args(["--dry-run", *argv])

    def test_suites_refuse_to_run_nothing(self):
        common = dict(provider="openrouter", credential_source=OPERATOR_ENV, base_env=OPERATOR_ENV)
        for kwargs in ({"catalogs": [], "arms": [STOCK_60]}, {"catalogs": ["small-12"], "arms": []},
                       {"catalogs": ["small-12"], "arms": [STOCK_60], "task_limit": 0}):
            with self.subTest(kwargs=kwargs), tempfile.TemporaryDirectory() as temp:
                with self.assertRaises(native_ab.HarnessInvalid):
                    native_ab.run_skills_suite(native_ab.SyntheticRunner(), work_dir=Path(temp), **kwargs, **common)
        with tempfile.TemporaryDirectory() as temp, self.assertRaises(native_ab.HarnessInvalid):
            native_ab.run_effort_abba_suite(native_ab.SyntheticRunner(), work_dir=Path(temp), rounds=1,
                                            turns=(), **common)

    def test_live_budget_flags(self):
        base = ["--live", "--public-synthetic-ack", "--model", "m", "--catalogs", "small-12",
                "--arms", "stock", "--desc-limits", "60", "--max-turns", "48"]
        self.assertEqual(native_ab.parse_args(base).max_iterations, 8)
        self.assertEqual(native_ab.parse_args([*base, "--max-iterations", "3"]).max_iterations, 3)

    def test_errored_turn_exits_nonzero_with_error_type(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "report.json"
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                code = native_ab.main(["--dry-run", "--catalogs", "small-12", "--arms", "stock",
                                       "--desc-limits", "60", "--output", str(output)],
                                      runner=native_ab.SyntheticRunner(faults=["turn_error"]))
            self.assertEqual(code, 1)
            self.assertFalse(output.exists())
            self.assertIn("HarnessInvalid", stderr.getvalue())
            self.assertIn("TimeoutError", stderr.getvalue())

    def test_report_write_is_atomic(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "report.json"
            native_ab.write_report_atomic(output, '{"old": true}\n')
            self.assertEqual(output.read_text(encoding="utf-8"), '{"old": true}\n')
            with mock.patch.object(native_ab.os, "replace", side_effect=OSError("disk full")), \
                    self.assertRaises(OSError):
                native_ab.write_report_atomic(output, '{"new": true}\n')
            self.assertEqual(output.read_text(encoding="utf-8"), '{"old": true}\n')
            self.assertEqual(sorted(p.name for p in Path(temp).iterdir()), ["report.json"])
            native_ab.write_report_atomic(output, '{"new": true}\n')
            self.assertEqual(output.read_text(encoding="utf-8"), '{"new": true}\n')
            self.assertEqual(sorted(p.name for p in Path(temp).iterdir()), ["report.json"])

    def test_validity_failure_exits_nonzero_without_report(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "report.json"
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                code = native_ab.main(["--dry-run", "--catalogs", "small-12", "--arms", "stock",
                                       "--desc-limits", "60", "--output", str(output)],
                                      runner=native_ab.SyntheticRunner(faults=["zero_calls"]))
            self.assertEqual(code, 1)
            self.assertFalse(output.exists())
            self.assertIn("main_api_calls == 0", stderr.getvalue())


class _FakeAgent:
    """Stands in for Hermes' AIAgent; writes observer events like a real turn."""

    calls_per_turn: int | None = None
    error: Exception | None = None

    def __init__(self, **kwargs):
        self.max_iterations = kwargs["max_iterations"]
        self.observer = native_ab.load_observer_module(Path(os.environ["HERMES_HOME"]))

    def run_conversation(self, prompt, task_id=None, conversation_history=None):
        for call in range(1, (self.calls_per_turn or self.max_iterations) + 1):
            self.observer.on_pre_api_request(task_id=task_id, api_call_count=call,
                                             request={"reasoning": {"effort": "high"}})
            self.observer.on_post_api_request(task_id=task_id, api_call_count=call, usage=_usage())
        if self.error is not None:
            raise self.error
        return {"messages": []}

    def close(self):
        pass


def _fake_hermes(agent_cls):
    """Patch in the Hermes modules NativeRunner imports, with no network or real agent."""
    def hook(module):
        def callback():
            return None
        callback.__module__ = module
        return callback

    class Manager:
        def discover_and_load(self, force=False):
            pass

        def unload(self):
            pass

        def iter_hook_callbacks(self, name):
            return [hook("e2e_observer"), hook("hermes_switchyard")]

    class SessionDB:
        def __init__(self, path):
            pass

        def close(self):
            pass

    manager = Manager()
    modules = {}
    for name, attrs in (
        ("agent", {}),
        ("agent.secret_scope", {"set_secret_scope": lambda scope: None, "reset_secret_scope": lambda token: None}),
        ("hermes_cli", {}),
        ("hermes_cli.plugins", {"get_plugin_manager": lambda: manager}),
        ("hermes_constants", {"set_hermes_home_override": lambda path: None,
                              "reset_hermes_home_override": lambda token: None}),
        ("hermes_state", {"SessionDB": SessionDB}),
        ("run_agent", {"AIAgent": agent_cls}),
    ):
        module = types.ModuleType(name)
        module.__dict__.update(attrs)
        modules[name] = module
    return mock.patch.dict(sys.modules, modules)


def _lock_free_in_other_thread() -> bool:
    result = []

    def probe():
        got = native_ab.LIVE_RUN_LOCK.acquire(timeout=0.05)
        if got:
            native_ab.LIVE_RUN_LOCK.release()
        result.append(got)

    thread = threading.Thread(target=probe)
    thread.start()
    thread.join()
    return result[0]


class LiveRunnerTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)

    def tearDown(self):
        self._temp.cleanup()

    def _runner(self, agent_cls, *, max_api_calls, max_iterations):
        return native_ab.NativeRunner(model="m", provider="openrouter", runtime={"api_key": "fixture"},
                                      max_api_calls=max_api_calls, max_iterations=max_iterations)

    def test_swapped_environ_serializes_overlapping_runs(self):
        key = "NATIVE_AB_LOCK_PROBE"
        seen = []

        def other():
            with native_ab._swapped_environ({**os.environ, key: "b"}):
                seen.append(os.environ.get(key))

        with native_ab._swapped_environ({**os.environ, key: "a"}):
            thread = threading.Thread(target=other)
            thread.start()
            thread.join(0.1)
            self.assertTrue(thread.is_alive())
            self.assertEqual(seen, [])
            self.assertEqual(os.environ[key], "a")
        thread.join(5)
        self.assertEqual(seen, ["b"])
        self.assertNotIn(key, os.environ)

    def test_live_arm_holds_the_lock_from_open_to_close(self):
        home = _home(self.root, STOCK_60)
        before = os.environ.get("HERMES_HOME")
        with _fake_hermes(_FakeAgent):
            runner = self._runner(_FakeAgent, max_api_calls=8, max_iterations=2)
            runner.open_arm(home, [])
            try:
                self.assertEqual(os.environ["HERMES_HOME"], str(home.home_dir))
                self.assertFalse(_lock_free_in_other_thread())
            finally:
                runner.close_arm()
        self.assertTrue(_lock_free_in_other_thread())
        self.assertEqual(os.environ.get("HERMES_HOME"), before)

    def test_budget_caps_iterations_and_refuses_extra_turns(self):
        home = _home(self.root, STOCK_60)
        with _fake_hermes(_FakeAgent):
            runner = self._runner(_FakeAgent, max_api_calls=3, max_iterations=2)
            runner.open_arm(home, [])
            try:
                with self.assertRaisesRegex(native_ab.HarnessInvalid, r"budget exhausted \(3/3\)"):
                    runner.run_session("s", [("t1", "p"), ("t2", "p"), ("t3", "p")])
            finally:
                runner.close_arm()
        self.assertEqual(runner.budget.used, 3)
        events = native_ab.read_observer_log(home.observer_log)
        self.assertEqual(native_ab.count_api_requests(events, "t1"), 2)
        self.assertEqual(native_ab.count_api_requests(events, "t2"), 1)
        self.assertEqual(native_ab.count_api_requests(events, "t3"), 0)

    def test_requests_over_budget_fail_loudly(self):
        class Overrun(_FakeAgent):
            calls_per_turn = 3

        home = _home(self.root, STOCK_60)
        with _fake_hermes(Overrun):
            runner = self._runner(Overrun, max_api_calls=2, max_iterations=2)
            runner.open_arm(home, [])
            try:
                with self.assertRaisesRegex(native_ab.HarnessInvalid, "3 API requests, over its budget of 2"):
                    runner.run_session("s", [("t1", "p")])
            finally:
                runner.close_arm()

    def test_provider_error_keeps_only_the_type(self):
        class Failing(_FakeAgent):
            calls_per_turn = 1
            error = RuntimeError("provider said fixture-key-value")

        home = _home(self.root, STOCK_60)
        with _fake_hermes(Failing):
            runner = self._runner(Failing, max_api_calls=4, max_iterations=2)
            runner.open_arm(home, [])
            try:
                outcome, = runner.run_session("s", [("t1", "p")])
            finally:
                runner.close_arm()
        self.assertEqual(outcome.error_type, "RuntimeError")
        metrics = native_ab.task_metrics(native_ab.read_observer_log(home.observer_log), "t1")
        with self.assertRaises(native_ab.HarnessInvalid) as caught:
            native_ab.assert_task_valid(metrics, arm=STOCK_60, switchyard=None, error_type=outcome.error_type)
        self.assertIn("RuntimeError", str(caught.exception))
        self.assertNotIn("fixture-key-value", str(caught.exception))

    def test_budget_rejects_non_positive_limits(self):
        for total, per_turn in ((0, 1), (1, 0)):
            with self.subTest(total=total, per_turn=per_turn), self.assertRaises(native_ab.HarnessInvalid):
                native_ab.ApiRequestBudget(total, per_turn)


if __name__ == "__main__":
    unittest.main()
