"""Offline accuracy checks keeping the bundled operations guide aligned with runtime contracts."""

from __future__ import annotations

import json
import re
import time
import unittest
from pathlib import Path

import hermes_switchyard
from hermes_switchyard import (
    activity_notice,
    browser_use,
    computer_use,
    predictive_projection,
    reasoning_effort_adapter,
)

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "hermes_switchyard/skills/hermes-switchyard-operations/SKILL.md"
MANIFEST = ROOT / "plugin.yaml"


class _RegisterContext:
    """Minimal plugin registration context for offline consent-gate checks."""

    def __init__(self, config: dict[str, object]) -> None:
        self.config = dict(config)
        self.hooks: list[tuple[str, object]] = []
        self.middleware: list[str] = []
        self.tools: dict[str, dict[str, object]] = {}
        self.context_engines: list[object] = []
        self.delegation_providers: list[object] = []
        self.unload_callbacks: list[object] = []

    def get_config(self, key: str, default: object = None) -> object:
        return self.config.get(key, default)

    def register_hook(self, name: str, callback: object) -> None:
        self.hooks.append((name, callback))

    def register_middleware(self, name: str, _callback: object, **_kwargs: object) -> None:
        self.middleware.append(name)

    def register_tool(self, *, name: str, handler: object, **_kwargs: object) -> None:
        self.tools[name] = {"handler": handler}

    def register_context_engine(self, engine: object) -> bool:
        self.context_engines.append(engine)
        return True

    def register_delegation_provider(self, provider: object) -> None:
        self.delegation_providers.append(provider)

    def register_system_prompt_section(self, *_args: object, **_kwargs: object) -> None:
        pass

    def register_skill(self, *_args: object, **_kwargs: object) -> None:
        pass

    def register_auxiliary_task(self, *_args: object, **_kwargs: object) -> None:
        pass

    def on_unload(self, callback: object) -> None:
        self.unload_callbacks.append(callback)


class _FakeBrowserSession:
    """Minimal synthetic DOM session for offline completion-candidate checks."""

    def __init__(self, pages: dict[str, dict[str, object]]) -> None:
        self.pages = pages
        self.url = next(iter(pages))

    def observe(self) -> dict[str, object]:
        page = dict(self.pages[self.url])
        page["url"] = self.url
        return page

    def click(self, element_id: str, label: str = "", href: str = "") -> None:
        del label, href
        target = next(item for item in self.pages[self.url]["elements"] if item["id"] == element_id)
        dest = target["href"]
        if dest in self.pages:
            self.url = dest

    def scroll(self, direction: str) -> None:
        del direction

    def wait(self, seconds: float = 0.2) -> None:
        del seconds

    def close(self) -> None:
        pass


class _ScriptedClient:
    """Minimal scripted Jev client returning fixed Choice answers offline."""

    def __init__(self, responses: list[dict[str, object]]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, object]] = []

    def decide(self, state: object, questions: object, **_kwargs: object) -> dict[str, object]:
        self.calls.append({"state": state, "questions": questions})
        return {"answers": self.responses.pop(0), "latency_ms": 1.0}


def _choice(value: str, keys: tuple[str, ...]) -> dict[str, object]:
    other = (1.0 - 0.99) / max(1, len(keys) - 1)
    probs = {key: (0.99 if key == value else other) for key in keys}
    return {"choice": value, "confidence": 0.99, "probabilities": probs}


def _normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _section(text: str, heading: str) -> str:
    pattern = rf"^## {re.escape(heading)}\n(.*?)(?=^## |\Z)"
    match = re.search(pattern, text, re.MULTILINE | re.DOTALL)
    if match is None:
        raise AssertionError(f"missing section: ## {heading}")
    return match.group(1)


class OperationsSkillAccuracyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.skill = SKILL.read_text(encoding="utf-8")
        self.manifest = MANIFEST.read_text(encoding="utf-8")

    def test_standing_consent_switch_reconciles_runtime_manifest_and_guide(self) -> None:
        ctx = _RegisterContext(
            {
                "public_or_sanitized_data_ack": False,
                "automatic_skill_public_or_sanitized_data_ack": True,
                "predictive_field_projection": True,
                "predictive_skill_staging": True,
                "cache_locked_compaction": True,
                "speculative_verification": True,
                "cohort_delegation_routing": True,
                "adaptive_reasoning_effort": True,
                "smart_approval_provider": True,
                "cross_tool_stuck_detection": True,
                "evidence_finder_enabled": True,
                "evidence_finder_root": str(ROOT),
            }
        )
        hermes_switchyard.register(ctx)
        try:
            status = hermes_switchyard._RUNTIME_STATUS
            self.assertFalse(status["predictive_field_projection"]["enabled"])
            self.assertFalse(status["predictive_skill_staging"]["enabled"])
            self.assertEqual(
                status["predictive_skill_staging"]["reason"],
                "automatic_routing_and_data_ack_required",
            )
            self.assertFalse(status["cache_locked_compaction"]["enabled"])
            self.assertEqual(status["cache_locked_compaction"]["reason"], "data_ack_required")
            self.assertEqual(ctx.context_engines, [])
            self.assertFalse(status["speculative_verification"]["enabled"])
            self.assertEqual(status["speculative_verification"]["reason"], "data_ack_required")
            self.assertFalse(status["cohort_delegation_routing"]["enabled"])
            self.assertEqual(ctx.delegation_providers, [])
            # Automatic skill routing uses its separate automatic_skill_public_or_sanitized_data_ack switch.
            self.assertTrue(status["public_or_sanitized_data_ack"])
            hook_names = [name for name, _cb in ctx.hooks]
            self.assertNotIn("transform_tool_result", hook_names)
            self.assertNotIn("on_tool_start", hook_names)

            effort = reasoning_effort_adapter.choose_reasoning_effort(
                task="Fix a small typo",
                recent_tool_outcomes=None,
                client=None,
                requested_effort="high",
                public_or_sanitized_data_ack=False,
            )
            self.assertEqual(effort["reason_code"], "kept_requested_ack_required")
            self.assertFalse(effort["applied"])

            refused = json.loads(
                ctx.tools["jev_assess"]["handler"](
                    {
                        "state": {"x": 1},
                        "questions": {"q": {"type": "noul", "instructions": "check"}},
                        "public_or_sanitized_data_ack": True,
                    }
                )
            )
            self.assertEqual(refused["status"], "error")
            self.assertEqual(refused["error"]["code"], "ack_required")
            self.assertEqual(refused["error"]["reason"], "public_or_sanitized_data_ack is false")
        finally:
            for callback in ctx.unload_callbacks:
                callback()

        ack_line = next(
            line for line in self.manifest.splitlines() if line.startswith("  public_or_sanitized_data_ack:")
        )
        for token in (
            "predictive field projection",
            "predictive skill staging",
            "cache-locked compaction",
            "speculative verification",
            "cohort routing",
            "adaptive effort",
            "automatic_skill_public_or_sanitized_data_ack",
        ):
            self.assertIn(token, ack_line)

        privacy = _section(self.skill, "Privacy, providers, and failure handling")
        privacy_flat = _normalize_ws(privacy)
        self.assertNotIn(
            "`public_or_sanitized_data_ack` defaults true for explicit tools and effort.",
            privacy_flat,
        )
        self.assertNotIn(
            "`public_or_sanitized_data_ack: false` stops explicit Jev tools and adaptive effort",
            privacy_flat,
        )
        for required_setting in (
            "predictive_field_projection",
            "predictive_skill_staging",
            "cache_locked_compaction",
            "adaptive_reasoning_effort",
            "speculative_verification",
            "cohort_delegation_routing",
            "smart_approval_provider",
            "cross_tool_stuck_detection",
            "evidence_finder_enabled",
            "automatic_skill_public_or_sanitized_data_ack",
        ):
            self.assertIn(required_setting, privacy_flat)
        auto_table = _normalize_ws(_section(self.skill, "Automatic versus explicit behavior"))
        self.assertIn("predictive_skill_staging", auto_table)
        self.assertRegex(
            auto_table,
            r"predictive_skill_staging.*public_or_sanitized_data_ack.*automatic_skill_public_or_sanitized_data_ack",
        )

    def test_dom_and_desktop_completion_candidates_stay_unverified_in_normal_runs(self) -> None:
        start = "https://example.org/start"
        target = "https://example.org/done"
        predicate_session = _FakeBrowserSession(
            {
                start: {
                    "title": "Start",
                    "text": "Start page",
                    "elements": [{"id": "1", "role": "link", "label": "Done", "href": target}],
                },
                target: {"title": "Done", "text": "Finished", "elements": []},
            }
        )
        predicate_client = _ScriptedClient(
            [
                {
                    "operation": _choice("CLICK", ("CLICK", "SCROLL_DOWN", "SCROLL_UP", "WAIT", "DONE", "BLOCKED")),
                    "click_target": _choice("1", ("1",)),
                }
            ]
        )
        predicate_receipt = browser_use.run_browser_goal(
            goal="Open the Done page",
            session=predicate_session,
            client=predicate_client,
            max_steps=3,
            completion_condition={"title_contains": "Done"},
        )
        self.assertEqual(predicate_receipt["status"], "completion_candidate")
        self.assertEqual(predicate_receipt["completion_source"], "local_predicate")
        self.assertFalse(predicate_receipt["verified"])
        self.assertFalse(predicate_receipt["goal_verified"])
        self.assertTrue(all(action["goal_verified"] is False for action in predicate_receipt["actions"]))

        done_session = _FakeBrowserSession({start: {"title": "Start", "text": "Ready", "elements": []}})
        done_client = _ScriptedClient(
            [{"operation": _choice("DONE", ("SCROLL_DOWN", "SCROLL_UP", "WAIT", "DONE", "BLOCKED"))}]
        )
        done_receipt = browser_use.run_browser_goal(
            goal="Confirm page is open",
            session=done_session,
            client=done_client,
            max_steps=2,
        )
        self.assertEqual(done_receipt["status"], "completion_candidate")
        self.assertEqual(done_receipt["completion_source"], "provider_decision")
        self.assertFalse(done_receipt["verified"])
        self.assertFalse(done_receipt["goal_verified"])

        dual_gate = browser_use._browser_receipt(
            operation_id="op-dual",
            goal="Open target",
            page={"url": target, "title": "Done"},
            actions=[],
            decisions=[],
            started=time.perf_counter(),
            status="completion_candidate",
            failure_phase=None,
            completion={"satisfied": True},
            completion_source="provider_decision",
        )
        self.assertTrue(dual_gate["verified"])
        self.assertEqual(dual_gate["verification_owner"], "hermes_and_url")

        desktop_receipt = computer_use._operation_receipt(
            operation_id="op-desktop",
            goal="Inspect app",
            app="DemoApp",
            actions=[],
            decisions=[],
            text_calls=[],
            started=time.perf_counter(),
            status="completion_candidate",
            capture={"app": "DemoApp"},
        )
        self.assertFalse(desktop_receipt["verified"])
        self.assertEqual(desktop_receipt["verification_owner"], "coordinator")

        floor_session = _FakeBrowserSession(
            {
                target: {
                    "title": "Done",
                    "text": "Already matches title",
                    "elements": [{"id": "1", "role": "link", "label": "Refresh", "href": target}],
                }
            }
        )
        floor_client = _ScriptedClient(
            [
                {
                    "operation": _choice("CLICK", ("CLICK", "SCROLL_DOWN", "SCROLL_UP", "WAIT", "BLOCKED")),
                    "click_target": _choice("1", ("1",)),
                }
            ]
        )
        floor_receipt = browser_use.run_browser_goal(
            goal="Verify action floor",
            session=floor_session,
            client=floor_client,
            max_steps=2,
            min_actions_before_done=1,
            completion_condition={"title_contains": "Done"},
        )
        self.assertEqual(floor_receipt["status"], "completion_candidate")
        self.assertEqual(floor_receipt["completion_source"], "local_predicate")
        self.assertEqual(floor_receipt["attempted_action_count"], 1)
        self.assertFalse(floor_receipt["verified"])

        explicit_tools = _normalize_ws(_section(self.skill, "Explicit tools"))
        self.assertIn("local_predicate", explicit_tools)
        self.assertIn("provider_decision", explicit_tools)
        self.assertIn("min_actions_before_done", explicit_tools)
        self.assertIn("goal_verified: false", explicit_tools)
        self.assertRegex(explicit_tools, r"normal runs.*both DOM and desktop.*`verified: false`")
        self.assertRegex(explicit_tools, r"dual-gate.*not reached")

    def test_predictive_field_projection_scope_includes_web_extract_and_mcp_doc_tools(self) -> None:
        self.assertEqual(predictive_projection.schema_for_tool("mcp__github__list_issues"), "github_items_v1")
        self.assertEqual(predictive_projection.schema_for_tool("web_search"), "search_results_v1")
        self.assertEqual(predictive_projection.schema_for_tool("mcp__docs__search_pages"), "search_results_v1")
        for tool_name in (
            "web_extract",
            "fetch_url",
            "mcp__fetch__fetch",
            "mcp__context7__get_library_docs",
            "mcp__firecrawl__scrape",
        ):
            with self.subTest(tool=tool_name):
                self.assertEqual(predictive_projection.schema_for_tool(tool_name), "web_extract_v1")

        projection_manifest = next(
            line for line in self.manifest.splitlines() if line.startswith("  predictive_field_projection:")
        )
        self.assertIn("web extract", projection_manifest)
        self.assertIn("extract/doc", projection_manifest)

        auto_table = _section(self.skill, "Automatic versus explicit behavior")
        projection_row = next(
            line for line in auto_table.splitlines() if line.startswith("| Predictive field projection |")
        )
        self.assertIn("web_extract", projection_row)
        self.assertIn("fetch_url", projection_row)
        self.assertIn("extract/doc", projection_row)

    def test_out_of_band_activity_notices_match_manifest_and_runtime(self) -> None:
        self.assertEqual(activity_notice.ACTIVITY_NOTICE_STYLES, ("inline", "toast"))
        self.assertEqual(activity_notice.DEFAULT_ACTIVITY_NOTICE_STYLE, "inline")
        self.assertEqual(activity_notice.DESKTOP_NOTICE_EVENT, "notice")

        notice_enabled_line = next(
            line for line in self.manifest.splitlines() if line.startswith("  activity_notice_enabled:")
        )
        self.assertIn("default: true", notice_enabled_line)
        self.assertIn("ctx.emit_to_session", notice_enabled_line)
        self.assertIn("ctx.post_message", notice_enabled_line)
        self.assertNotIn("ctx.post_card", notice_enabled_line)

        notices = _normalize_ws(_section(self.skill, "Local activity notices"))
        self.assertIn("`activity_notice_enabled` defaults to `true`", notices)
        self.assertIn("Set it to `false`", notices)
        self.assertIn("`activity_notice_style`", notices)
        self.assertIn("ctx.emit_to_session", notices)
        self.assertIn("ctx.post_message", notices)
        self.assertIn("plugin.hermes-switchyard.notice", notices)
        self.assertRegex(notices, r"no session-FIFO.*transcript rows.*`ctx\.post_card`")


if __name__ == "__main__":
    unittest.main()
