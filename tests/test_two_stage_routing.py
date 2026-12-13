"""Two-stage routing planner tests (issue #94).

All hosted calls use a synthetic ``DecisionClient`` transport. No network,
no credentials, no private text.
"""
from __future__ import annotations

import json
import sys
import threading
import time
import unittest
from pathlib import Path

from hermes_switchyard import egress_redaction, receipt_state
from hermes_switchyard.automatic import AutomaticSkillRecommender, _copy_redacted_jev_metadata, build_routing_receipt
from hermes_switchyard.client import (
    EXPECTED_MODEL,
    DeadlineExceeded,
    DecisionClient,
    HostCancelled,
    LateResultDiscarded,
    PartialAccountingError,
    host_cancel_scope,
)
from hermes_switchyard.routing import select_skill
from hermes_switchyard.two_stage_routing import (
    DEFAULT_HOSTED_DETAIL,
    DEFAULT_RECHECK_TOP_K,
    HOSTED_DETAIL_COMPACT_DESCRIPTIONS,
    HOSTED_DETAIL_DESCRIPTIONS,
    HOSTED_DETAIL_EXCERPT,
    HOSTED_DETAIL_NAMES,
    MAX_COMPACT_DESCRIPTION_CHARS,
    MAX_DETAIL_DESCRIPTION_CHARS,
    MAX_DETAIL_EXCERPT_CHARS,
    NONINTERACTIVE_PLATFORMS,
    PLATFORM_REASON_KANBAN_WORKER,
    PLATFORM_REASON_NONINTERACTIVE,
    PLATFORM_REASON_NOT_LISTED,
    SHORTLIST_POLICY_TWO_STAGE,
    SHORTLIST_POLICY_TWO_STAGE_EARLY_STOP,
    SHORTLIST_POLICY_TWO_STAGE_SINGLE,
    TwoStageConfig,
    build_stage2_skills,
    compact_snippets,
    detect_kanban_worker,
    local_nominee_guards_early_stop,
    plan_two_stage,
    platform_decision,
    rank_stage1,
    run_two_stage,
    select_stage2_finalists,
    skill_excerpt,
)

ROOT = Path(__file__).resolve().parents[1]
NONE = "__jev_none_of_these__"
DESCRIPTION_MARKER = "SYNTHETIC_CANDIDATE_DESCRIPTION_MARKER"
TASK = "Render a mel spectrogram for this public wav file"


def catalog(size: int = 403, *, target: str = "songsee", at: int = 350) -> list[dict[str, str]]:
    rows = [
        {"name": f"filler-skill-{index:03d}", "description": f"{DESCRIPTION_MARKER} filler {index}"}
        for index in range(size)
    ]
    rows[at] = {"name": target, "description": f"{DESCRIPTION_MARKER} audio spectrogram features"}
    return rows


class Responder:
    """Synthetic transport that favors ``target`` wherever it is offered."""

    def __init__(self, *, target: str = "songsee", needs: float = 0.95, stage2_choice: str | None = None,
                 delay: float = 0.0, barrier: threading.Barrier | None = None) -> None:
        self.target = target
        self.needs = needs
        self.stage2_choice = stage2_choice
        self.delay = delay
        self.barrier = barrier
        self.payloads: list[dict] = []
        self._lock = threading.Lock()

    def __call__(self, payload: dict) -> dict:
        with self._lock:
            self.payloads.append(json.loads(json.dumps(payload)))
        if self.barrier is not None and payload["state"].get("partition", 0) > 0:
            self.barrier.wait(timeout=2.0)
        if self.delay:
            time.sleep(self.delay)
        answers = {}
        for name, question in payload["questions"].items():
            if question["type"] == "noul":
                answers[name] = {"noul": self.needs}
                continue
            keys = list(question["criteria"])
            wanted = self.stage2_choice if name == "skill" and self.stage2_choice is not None else self.target
            pick = wanted if wanted in keys else NONE
            rest = [key for key in keys if key != pick]
            probabilities = {key: 0.02 / len(rest) for key in rest} if rest else {}
            probabilities[pick] = 0.98 if rest else 1.0
            answers[name] = {"choice": pick, "probabilities": probabilities, "confidence": 0.98}
        return {"model": EXPECTED_MODEL, "answers": answers, "usage": {"cost": 0.0001}, "latency_ms": 10.0}


def responder(**kwargs) -> Responder:
    return Responder(**kwargs)


def client_for(transport) -> DecisionClient:
    return DecisionClient(api_key="test-key", transport=transport)


class PlatformGateTests(unittest.TestCase):
    def test_default_skips_noninteractive_and_routes_interactive(self):
        config = TwoStageConfig()
        for platform in NONINTERACTIVE_PLATFORMS:
            self.assertEqual(platform_decision(platform, config), (False, PLATFORM_REASON_NONINTERACTIVE))
        for platform in ("cli", "telegram", "discord", "tui", "", None, "API_SERVER "[:0]):
            self.assertTrue(platform_decision(platform, config)[0], platform)
        self.assertEqual(platform_decision(" Cron ", config), (False, PLATFORM_REASON_NONINTERACTIVE))

    def test_kanban_worker_skipped_by_default_and_detected_from_env(self):
        self.assertTrue(detect_kanban_worker({"HERMES_KANBAN_TASK": "t_1"}))
        self.assertFalse(detect_kanban_worker({"HERMES_KANBAN_TASK": "  "}))
        self.assertFalse(detect_kanban_worker({}))
        self.assertEqual(
            platform_decision("cli", TwoStageConfig(), kanban_worker=True),
            (False, PLATFORM_REASON_KANBAN_WORKER),
        )

    def test_override_all_and_allowlist(self):
        every = TwoStageConfig.from_mapping({"automatic_skill_platforms": "all"})
        self.assertTrue(platform_decision("api_server", every)[0])
        self.assertTrue(platform_decision("cli", every, kanban_worker=True)[0])
        schema_all = TwoStageConfig.from_mapping({"automatic_skill_platforms": ["all"]})
        self.assertTrue(platform_decision("api_server", schema_all)[0])
        self.assertTrue(platform_decision("cli", schema_all, kanban_worker=True)[0])
        listed = TwoStageConfig.from_mapping({"automatic_skill_platforms": ["cli", "cron"]})
        self.assertTrue(platform_decision("cron", listed)[0])
        self.assertEqual(platform_decision("telegram", listed), (False, PLATFORM_REASON_NOT_LISTED))
        self.assertFalse(platform_decision("cli", listed, kanban_worker=True)[0])
        with_kanban = TwoStageConfig.from_mapping({"automatic_skill_platforms": ["cli", "kanban"]})
        self.assertTrue(platform_decision("cli", with_kanban, kanban_worker=True)[0])

    def test_empty_platform_default_remains_interactive(self):
        config = TwoStageConfig.from_mapping({"automatic_skill_platforms": []})
        self.assertTrue(platform_decision("cli", config)[0])
        self.assertFalse(platform_decision("cron", config)[0])

    def test_explicit_invalid_platforms_do_not_enable_interactive_routing(self):
        for raw in ([1], "sometimes", {"cli": True}, [""], ["all", "cli"]):
            config = TwoStageConfig.from_mapping({"automatic_skill_platforms": raw})
            self.assertEqual(config.platform_policy, "allowlist", raw)
            self.assertFalse(platform_decision("cli", config)[0], raw)
            self.assertFalse(platform_decision("cron", config)[0], raw)


class ConfigTests(unittest.TestCase):
    def test_defaults_send_bounded_descriptions(self):
        self.assertEqual(DEFAULT_HOSTED_DETAIL, HOSTED_DETAIL_DESCRIPTIONS)
        self.assertEqual(TwoStageConfig.from_mapping(None).hosted_detail, HOSTED_DETAIL_DESCRIPTIONS)
        self.assertEqual(TwoStageConfig().hosted_detail, HOSTED_DETAIL_DESCRIPTIONS)
        names = TwoStageConfig.from_mapping({"automatic_skill_hosted_detail": "names"})
        self.assertEqual(names.hosted_detail, HOSTED_DETAIL_NAMES)
        self.assertEqual(TwoStageConfig.from_mapping({}).recheck_top_k, DEFAULT_RECHECK_TOP_K)

    def test_invalid_values_use_defaults_and_bounds(self):
        config = TwoStageConfig.from_mapping(
            {
                "automatic_skill_hosted_detail": "full_body",
                "automatic_skill_recheck_top_k": 999,
                "automatic_skill_early_stop": "yes",
                "automatic_skill_early_stop_threshold": float("nan"),
                "automatic_skill_parallel_requests": True,
            }
        )
        self.assertEqual(config.hosted_detail, DEFAULT_HOSTED_DETAIL)
        self.assertLessEqual(config.recheck_top_k, 8)
        self.assertTrue(config.early_stop)
        self.assertEqual(config.early_stop_threshold, TwoStageConfig().early_stop_threshold)
        self.assertEqual(config.parallel_requests, TwoStageConfig().parallel_requests)


class PlanTests(unittest.TestCase):
    def test_large_catalog_plans_partitions_plus_one_recheck(self):
        plan = plan_two_stage(TASK, catalog(), TwoStageConfig())
        self.assertGreater(plan.stage1_requests, 1)
        self.assertEqual(sum(len(part) for part in plan.partitions), 403)
        self.assertTrue(plan.stage2_enabled)
        self.assertEqual(plan.max_requests, plan.stage1_requests + 1)

    def test_single_partition_names_only_needs_no_stage2(self):
        plan = plan_two_stage(TASK, catalog(20, at=5), TwoStageConfig(hosted_detail=HOSTED_DETAIL_NAMES))
        self.assertEqual((plan.stage1_requests, plan.stage2_enabled, plan.max_requests), (1, False, 1))
        detailed = plan_two_stage(
            TASK, catalog(20, at=5), TwoStageConfig(hosted_detail=HOSTED_DETAIL_DESCRIPTIONS)
        )
        self.assertTrue(detailed.stage2_enabled)

    def test_rejects_duplicates_and_reserved_names(self):
        with self.assertRaises(ValueError):
            plan_two_stage(TASK, [{"name": "a"}, {"name": "a"}], TwoStageConfig())
        with self.assertRaises(ValueError):
            run_two_stage(task=TASK, candidates=[{"name": NONE}, {"name": "b"}],
                          client=client_for(responder()), config=TwoStageConfig())

    def test_rank_stage1_is_global_and_excludes_none(self):
        ranked = rank_stage1(
            [
                (("a", "b"), {"a": 0.2, "b": 0.1, NONE: 0.7}),
                (("c", "d"), {"c": 0.9, "d": 0.04, NONE: 0.06}),
            ],
            top_k=3,
            min_probability=0.05,
        )
        self.assertEqual(ranked, ["c", "a", "b"])

    def test_select_stage2_finalists_respects_detail_boundary_and_top_k(self):
        candidates = {
            "opaque-mail": {"name": "opaque-mail", "description": "Read and reply to email over IMAP and SMTP."},
            "alpha": {"name": "alpha", "description": "alpha"},
            "beta": {"name": "beta", "description": "Generic beta workflow."},
            "gamma": {"name": "gamma", "description": "Generic gamma workflow."},
        }
        empty_stage1 = [(("opaque-mail", "alpha", "beta", "gamma"), {NONE: 0.99, "opaque-mail": 0.005, "alpha": 0.005})]
        # Names-only never adds local description nominees.
        names_only, added = select_stage2_finalists(
            empty_stage1,
            task="Read email over IMAP and reply via SMTP",
            candidates_by_name=candidates,
            hosted_detail=HOSTED_DETAIL_NAMES,
            top_k=3,
            min_probability=0.05,
        )
        self.assertEqual((names_only, added), ([], 0))

        # Descriptions mode backfills empty stage-1 results from local descriptions.
        backfilled, added = select_stage2_finalists(
            empty_stage1,
            task="Read email over IMAP and reply via SMTP",
            candidates_by_name=candidates,
            hosted_detail=HOSTED_DETAIL_DESCRIPTIONS,
            top_k=3,
            min_probability=0.05,
        )
        self.assertEqual(backfilled, ["opaque-mail"])
        self.assertEqual(added, 1)

        # When stage 1 fills top_k, a strong local description match claims the last slot without displacing rank 1.
        full_stage1 = [(("opaque-mail", "alpha", "beta", "gamma"), {"alpha": 0.5, "beta": 0.3, "gamma": 0.19, "opaque-mail": 0.01})]
        promoted, added = select_stage2_finalists(
            full_stage1,
            task="Read email over IMAP and reply via SMTP",
            candidates_by_name=candidates,
            hosted_detail=HOSTED_DETAIL_DESCRIPTIONS,
            top_k=3,
            min_probability=0.05,
        )
        self.assertEqual(promoted, ["alpha", "beta", "opaque-mail"])
        self.assertEqual(added, 1)

        # Name-only overlap without description match is ignored.
        name_trap, added = select_stage2_finalists(
            empty_stage1,
            task="Explain what opaque mail means",
            candidates_by_name={"opaque-mail": {"name": "opaque-mail", "description": "Unrelated astronomy guide."}},
            hosted_detail=HOSTED_DETAIL_DESCRIPTIONS,
            top_k=3,
            min_probability=0.05,
        )
        self.assertEqual((name_trap, added), ([], 0))

    def test_plural_and_build_file_words_still_nominate_a_local_finalist(self):
        # Synthetic copy of a live miss: "Dockerfile"/"container" against
        # "Docker"/"containers" shared no raw token, so no local rescue ran.
        task = (
            "I need a clean, reproducible multi-stage Dockerfile for a small Python 3.14 CLI tool "
            "and a checklist to diagnose why a container exits with code 137."
        )
        candidates = {
            "agent-architecture-audit": {"name": "agent-architecture-audit", "description": "Audit agent design."},
            "docker-management": {
                "name": "docker-management",
                "description": "Manage Docker containers, images, volumes, and Compose.",
            },
        }
        stage1 = [(tuple(candidates), {"agent-architecture-audit": 0.6, NONE: 0.4})]
        finalists, added = select_stage2_finalists(
            stage1,
            task=task,
            candidates_by_name=candidates,
            hosted_detail=HOSTED_DETAIL_DESCRIPTIONS,
            top_k=2,
            min_probability=0.05,
        )
        self.assertEqual((finalists, added), (["agent-architecture-audit", "docker-management"], 1))
        self.assertTrue(local_nominee_guards_early_stop(task, candidates, HOSTED_DETAIL_DESCRIPTIONS))


class DataBoundaryTests(unittest.TestCase):
    def test_names_sends_no_description_anywhere(self):
        transport = responder()
        result = run_two_stage(task=TASK, candidates=catalog(), client=client_for(transport),
                               config=TwoStageConfig(hosted_detail=HOSTED_DETAIL_NAMES))
        self.assertEqual(result["selected"], "songsee")
        self.assertEqual(result["hosted_detail"], HOSTED_DETAIL_NAMES)
        self.assertEqual(result["detail_sent_count"], 0)
        blob = json.dumps(transport.payloads)
        self.assertNotIn(DESCRIPTION_MARKER, blob)
        for payload in transport.payloads:
            for row in payload["state"]["skills"]:
                self.assertEqual(set(row), {"name"})

    def test_descriptions_opt_in_reach_only_top_k_in_stage2(self):
        transport = responder()
        loader_calls: list[str] = []
        result = run_two_stage(
            task=TASK,
            candidates=catalog(),
            client=client_for(transport),
            config=TwoStageConfig(hosted_detail=HOSTED_DETAIL_DESCRIPTIONS),
            excerpt_loader=lambda name: loader_calls.append(name) or "unused",
        )
        self.assertEqual(result["selected"], "songsee")
        stage1 = [p for p in transport.payloads if p["state"].get("stage") != 2]
        stage2 = [p for p in transport.payloads if p["state"].get("stage") == 2]
        self.assertNotIn(DESCRIPTION_MARKER, json.dumps(stage1))
        self.assertEqual(len(stage2), 1)
        rows = stage2[0]["state"]["skills"]
        self.assertLessEqual(len(rows), DEFAULT_RECHECK_TOP_K)
        self.assertTrue(all("description" in row for row in rows))
        self.assertEqual(loader_calls, [], "descriptions level must not load excerpts")

    def test_excerpt_is_bounded_and_loaded_only_for_finalists(self):
        transport = responder()
        loader_calls: list[str] = []

        def loader(name: str) -> str:
            loader_calls.append(name)
            return "step " * 5000

        run_two_stage(
            task=TASK,
            candidates=catalog(),
            client=client_for(transport),
            config=TwoStageConfig(hosted_detail=HOSTED_DETAIL_EXCERPT, recheck_top_k=2),
            excerpt_loader=loader,
        )
        self.assertLessEqual(len(loader_calls), 2)
        stage2 = [p for p in transport.payloads if p["state"].get("stage") == 2][0]
        for row in stage2["state"]["skills"]:
            self.assertLessEqual(len(row.get("excerpt", "")), MAX_DETAIL_EXCERPT_CHARS)

    def test_restricted_or_failing_detail_is_withheld(self):
        rows, withheld = build_stage2_skills(
            ["a", "b", "c"],
            {
                "a": {"name": "a", "description": "Rotate the admin password on a host"},
                "b": {"name": "b", "description": "Plain public description"},
                "c": {"name": "c", "description": "c"},
            },
            HOSTED_DETAIL_EXCERPT,
            excerpt_loader=lambda name: (_ for _ in ()).throw(OSError("no file")) if name == "b" else "contact me at x@example.com",
        )
        self.assertEqual(rows[0], {"name": "a"})
        self.assertEqual(rows[1], {"name": "b", "description": "Plain public description"})
        self.assertEqual(rows[2], {"name": "c"})
        self.assertEqual(withheld, 3)

    def test_value_straddling_the_detail_cut_is_never_sent_in_part(self):
        # Inert synthetic values, built at run time. Only the first few value
        # characters fall inside the cut, below what the scan can classify.
        marker = "STRADDLE" + "q7Zx" * 6
        # (text before the value, value). The cut keeps ``kept`` value chars.
        shapes = {
            "known token prefix": ("gh" + "p_", marker),
            "url userinfo": ("postgres://app:", marker + "@db.example.test/x"),
            "authorization value": ("Author" + "ization: Bea" + "rer ", marker),
        }

        def straddling(limit: int, lead_in: str, value: str, kept: int) -> str:
            n = limit - kept - len(lead_in)
            lead = ("public words " * limit)[: n - 1].rstrip()
            lead += "w" * (n - 1 - len(lead)) + " "
            return lead + lead_in + value + " trailing public words"

        excerpt_limit = MAX_DETAIL_EXCERPT_CHARS
        description_limit = MAX_DETAIL_DESCRIPTION_CHARS
        for shape, (lead_in, value) in shapes.items():
            fragment = lead_in + marker[0]  # any value character after its lead-in
            for kept in (1, 3, 6, 10):
                label = {"shape": shape, "kept": kept}
                with self.subTest(path="production skill_excerpt loader", **label):
                    body = "---\nname: songsee\n---\n" + straddling(excerpt_limit, lead_in, value, kept)
                    transport = responder()
                    run_two_stage(
                        task=TASK,
                        candidates=catalog(),
                        client=client_for(transport),
                        config=TwoStageConfig(hosted_detail=HOSTED_DETAIL_EXCERPT, recheck_top_k=2),
                        excerpt_loader=lambda name, body=body: skill_excerpt(body),
                    )
                    self.assertFalse(fragment in json.dumps(transport.payloads), "partial value sent")
                with self.subTest(path="raw excerpt loader", **label):
                    text = straddling(excerpt_limit, lead_in, value, kept)
                    rows, _ = build_stage2_skills(
                        ["a"], {"a": {"name": "a"}}, HOSTED_DETAIL_EXCERPT, excerpt_loader=lambda name: text
                    )
                    self.assertFalse(fragment in json.dumps(rows), "partial value sent")
                with self.subTest(path="description", **label):
                    text = straddling(description_limit, lead_in, value, kept)
                    rows, _ = build_stage2_skills(
                        ["a"], {"a": {"name": "a", "description": text}}, HOSTED_DETAIL_DESCRIPTIONS
                    )
                    self.assertFalse(fragment in json.dumps(rows), "partial value sent")

    def test_detail_without_a_safe_token_boundary_is_withheld(self):
        one_token = "x" * (MAX_DETAIL_DESCRIPTION_CHARS + 5)
        rows, _ = build_stage2_skills(
            ["a"], {"a": {"name": "a", "description": one_token}}, HOSTED_DETAIL_DESCRIPTIONS
        )
        self.assertEqual(rows, [{"name": "a"}])
        self.assertIsNone(skill_excerpt("y" * (MAX_DETAIL_EXCERPT_CHARS + 1)))

    def test_public_detail_is_still_sent_when_restricted_text_lies_past_the_cut(self):
        # Content that is never sent must not withhold the part that is sent.
        public = ("Render spectrograms from public audio files. " * 60)
        tail = " contact " + "ops" + "@" + "example.com for help"
        rows, withheld = build_stage2_skills(
            ["a"],
            {"a": {"name": "a", "description": public + tail}},
            HOSTED_DETAIL_EXCERPT,
            excerpt_loader=lambda name: public + tail,
        )
        self.assertEqual(withheld, 0)
        self.assertTrue(rows[0]["description"].startswith("Render spectrograms"))
        self.assertTrue(rows[0]["excerpt"].startswith("Render spectrograms"))
        self.assertLessEqual(len(rows[0]["description"]), MAX_DETAIL_DESCRIPTION_CHARS)
        self.assertLessEqual(len(rows[0]["excerpt"]), MAX_DETAIL_EXCERPT_CHARS)
        self.assertTrue((skill_excerpt("# Title\n\n" + public) or "").startswith("# Title"))

    def test_skill_excerpt_strips_frontmatter_and_bounds(self):
        content = "---\nname: x\ndescription: secret frontmatter\n---\n# Title\n\n" + "body " * 1000
        excerpt = skill_excerpt(content) or ""
        self.assertNotIn("frontmatter", excerpt)
        self.assertTrue(excerpt.startswith("# Title body"))
        self.assertLessEqual(len(excerpt), MAX_DETAIL_EXCERPT_CHARS)
        self.assertIsNone(skill_excerpt(None))
        self.assertIsNone(skill_excerpt("---\nunterminated"))

    def test_ack_false_refuses_before_any_request(self):
        transport = responder()
        with self.assertRaises(PermissionError):
            run_two_stage(task=TASK, candidates=catalog(), client=client_for(transport),
                          public_or_sanitized_data_ack=False)
        self.assertEqual(transport.payloads, [])


class EarlyStopTests(unittest.TestCase):
    def test_low_needs_skill_stops_after_one_request(self):
        # Sequential probe mode: partition 0 goes first and can stop fan-out.
        transport = responder(needs=0.05)
        result = run_two_stage(task=TASK, candidates=catalog(), client=client_for(transport),
                               config=TwoStageConfig(stage1_single_round=False, hosted_detail=HOSTED_DETAIL_NAMES))
        self.assertEqual(len(transport.payloads), 1)
        self.assertIsNone(result["selected"])
        self.assertTrue(result["early_stop"])
        self.assertEqual(result["shortlist_policy"], SHORTLIST_POLICY_TWO_STAGE_EARLY_STOP)
        self.assertIn("needs_skill_early_stop", result["abstention_reason"])
        self.assertEqual(result["request_count"], 1)

    def test_single_round_sends_all_partitions_in_one_round_and_skips_stage2(self):
        # Default mode: no sequential probe round. A low needs-skill answer
        # still skips the stage-2 recheck.
        transport = responder(needs=0.05)
        config = TwoStageConfig(hosted_detail=HOSTED_DETAIL_NAMES)
        self.assertTrue(config.stage1_single_round)
        plan = plan_two_stage(TASK, catalog(), config)
        result = run_two_stage(task=TASK, candidates=catalog(), client=client_for(transport), config=config)
        self.assertEqual(len(transport.payloads), plan.stage1_requests)
        self.assertEqual(result["request_rounds"], 1)
        self.assertIsNone(result["selected"])
        self.assertTrue(result["early_stop"])
        self.assertEqual(result["shortlist_policy"], SHORTLIST_POLICY_TWO_STAGE_EARLY_STOP)

    def test_single_round_fit_turn_uses_two_rounds_not_three(self):
        transport = responder()
        config = TwoStageConfig()
        plan = plan_two_stage(TASK, catalog(), config)
        self.assertGreater(plan.stage1_requests, 1)
        result = run_two_stage(task=TASK, candidates=catalog(), client=client_for(transport), config=config)
        self.assertEqual(result["request_rounds"], 2)
        sequential = run_two_stage(task=TASK, candidates=catalog(), client=client_for(responder()),
                                   config=TwoStageConfig(stage1_single_round=False))
        self.assertEqual(sequential["request_rounds"], 3)

    def test_early_stop_question_asks_about_the_whole_catalog(self):
        transport = responder(needs=0.05)
        run_two_stage(task=TASK, candidates=catalog(), client=client_for(transport))
        question = transport.payloads[0]["questions"]["needs_skill"]
        self.assertIn("full catalog", question["instructions"])
        self.assertEqual(transport.payloads[0]["state"]["candidate_count"], 403)

    def test_disabled_early_stop_runs_every_partition(self):
        transport = responder(needs=0.05)
        config = TwoStageConfig(early_stop=False)
        plan = plan_two_stage(TASK, catalog(), config)
        result = run_two_stage(task=TASK, candidates=catalog(), client=client_for(transport), config=config)
        self.assertGreaterEqual(len(transport.payloads), plan.stage1_requests)
        self.assertIsNone(result["selected"])  # final needs gate still applies
        self.assertIn("needs_skill_below_threshold", result["abstention_reason"])


class ExecutionTests(unittest.TestCase):
    def assert_loaded_context(self, payload, loaded):
        self.assertEqual(payload["state"]["already_loaded_skills"], list(loaded))
        for question in payload["questions"].values():
            if question["type"] == "choice":
                self.assertTrue(set(loaded).isdisjoint(question["criteria"]))
                self.assertIn("state.already_loaded_skills", question["criteria"][NONE])
        if "needs_skill" in payload["questions"]:
            self.assertIn("state.already_loaded_skills", payload["questions"]["needs_skill"]["instructions"])

    def test_already_loaded_context_reaches_stage1_and_stage2(self):
        transport = responder()
        loaded = ("audio-workflow", "wav-inspection")
        result = run_two_stage(
            task=TASK, candidates=catalog(255, at=12), client=client_for(transport),
            config=TwoStageConfig(hosted_detail=HOSTED_DETAIL_DESCRIPTIONS), already_loaded=loaded,
        )
        self.assertEqual(result["selected"], "songsee")
        self.assertEqual(result["request_count"], 3)
        self.assertTrue(any(payload["state"].get("stage") == 2 for payload in transport.payloads))
        for payload in transport.payloads:
            self.assert_loaded_context(payload, loaded)

    def test_already_loaded_context_allows_direct_selection_to_choose_none(self):
        loaded = ("audio-workflow",)
        for use_two_stage in (False, True):
            with self.subTest(use_two_stage=use_two_stage):
                transport = responder(target=NONE)
                kwargs = {
                    "task": TASK, "candidates": catalog(2, at=1),
                    "client": client_for(transport), "already_loaded": loaded,
                }
                result = (
                    run_two_stage(config=TwoStageConfig(hosted_detail=HOSTED_DETAIL_NAMES), **kwargs)
                    if use_two_stage else select_skill(**kwargs)
                )
                self.assertIsNone(result["selected"])
                self.assertIn("hosted_none_option", result["abstention_reason"])
                self.assertEqual(len(transport.payloads), 1)
                self.assert_loaded_context(transport.payloads[0], loaded)

    def test_already_loaded_context_is_bounded_and_still_rejects_tail_overlap(self):
        from hermes_switchyard.client import MAX_REQUEST_BYTES
        from hermes_switchyard.routing import MAX_ALREADY_LOADED_BYTES, MAX_ALREADY_LOADED_CONTEXT

        many_loaded = tuple(f"loaded-skill-{idx:03d}" for idx in range(MAX_ALREADY_LOADED_CONTEXT + 120))
        for use_two_stage in (False, True):
            with self.subTest(use_two_stage=use_two_stage):
                transport = responder(target=NONE)
                kwargs = {
                    "task": TASK, "candidates": catalog(2, at=1),
                    "client": client_for(transport), "already_loaded": many_loaded,
                }
                result = (
                    run_two_stage(config=TwoStageConfig(hosted_detail=HOSTED_DETAIL_NAMES), **kwargs)
                    if use_two_stage else select_skill(**kwargs)
                )
                self.assertIsNone(result["selected"])
                self.assertEqual(len(transport.payloads), 1)
                sent = transport.payloads[0]["state"]["already_loaded_skills"]
                self.assertEqual(sent, list(many_loaded[:MAX_ALREADY_LOADED_CONTEXT]))
                self.assertLessEqual(len(json.dumps(sent).encode("utf-8")), MAX_ALREADY_LOADED_BYTES)
                self.assertLess(len(json.dumps(transport.payloads[0]).encode("utf-8")), MAX_REQUEST_BYTES)

        # Even when already_loaded exceeds the context cap, overlap past the cap must still raise.
        with self.assertRaisesRegex(ValueError, "excluded from offered skills"):
            select_skill(
                task=TASK,
                candidates=catalog(2, at=1),
                client=client_for(responder(target=NONE)),
                already_loaded=many_loaded + ("songsee",),
            )

        # Byte budget bounds long loaded names well under the 96 KB request cap.
        long_loaded = tuple(f"loaded-{idx:02d}-{'x' * 600}" for idx in range(20))
        transport = responder(target=NONE)
        select_skill(
            task=TASK, candidates=catalog(2, at=1),
            client=client_for(transport), already_loaded=long_loaded,
        )
        sent_long = transport.payloads[0]["state"]["already_loaded_skills"]
        self.assertGreater(len(sent_long), 0)
        self.assertLess(len(sent_long), len(long_loaded))
        self.assertLessEqual(len(json.dumps(sent_long).encode("utf-8")), MAX_ALREADY_LOADED_BYTES)

    def test_request_count_never_exceeds_plan(self):
        for detail in (HOSTED_DETAIL_NAMES, HOSTED_DETAIL_DESCRIPTIONS):
            transport = responder()
            config = TwoStageConfig(hosted_detail=detail)
            plan = plan_two_stage(TASK, catalog(), config)
            result = run_two_stage(task=TASK, candidates=catalog(), client=client_for(transport), config=config)
            self.assertEqual(len(transport.payloads), plan.max_requests)
            self.assertEqual(result["request_count"], len(transport.payloads))
            self.assertEqual(result["shortlist_policy"], SHORTLIST_POLICY_TWO_STAGE)

    def test_partitions_run_concurrently_with_client_pool(self):
        rows = catalog(800, at=700)
        plan = plan_two_stage(TASK, rows, TwoStageConfig())
        parties = plan.stage1_requests - 1  # partition 0 runs first for early stop
        self.assertGreaterEqual(parties, 2)
        barrier = threading.Barrier(parties)
        transports = [responder(barrier=barrier) for _ in range(parties + 1)]
        clients = [client_for(item) for item in transports]
        result = run_two_stage(
            task=TASK, candidates=rows, client=clients[0], client_pool=clients[1:],
            deadline_seconds=5.0,
        )
        # A broken barrier would raise inside the transport and fail the run.
        self.assertEqual(result["selected"], "songsee")
        self.assertFalse(barrier.broken)
        self.assertEqual(result["parallel_clients"], parties + 1)

    def test_parallel_wall_time_beats_sequential_sum(self):
        delay = 0.25
        intervals = []
        # Use 4 concurrent stage-1 partitions so parallel speedup has wide margin
        # even under heavy Windows CI scheduler jitter (sequential ~1.25s vs parallel ~0.5s).
        rows = catalog(900, at=800)
        plan = plan_two_stage(TASK, rows, TwoStageConfig())
        self.assertGreaterEqual(plan.stage1_requests, 4)
        respond = responder(delay=delay)

        def timed_transport(payload):
            started = time.monotonic()
            response = respond(payload)
            intervals.append((started, time.monotonic()))
            return response

        clients = [client_for(timed_transport) for _ in range(plan.stage1_requests)]
        result = run_two_stage(task=TASK, candidates=rows, client=clients[0],
                               client_pool=clients[1:], deadline_seconds=10.0)
        self.assertEqual(len(intervals), result["request_count"])
        # Compare actual transport time. Planning and host scheduling before
        # the first request are outside the region that can run in parallel.
        elapsed = max(end for _, end in intervals) - min(start for start, _ in intervals)
        sequential = sum(end - start for start, end in intervals)
        self.assertLess(elapsed, sequential - delay)

    def test_deadline_bounds_wall_time_and_reports_partial_accounting(self):
        transport = responder(delay=0.4)
        started = time.monotonic()
        with self.assertRaises((DeadlineExceeded, LateResultDiscarded, PartialAccountingError)) as caught:
            run_two_stage(task=TASK, candidates=catalog(), client=client_for(transport),
                          deadline_seconds=0.6)
        self.assertLess(time.monotonic() - started, 1.5)
        if isinstance(caught.exception, PartialAccountingError):
            self.assertGreaterEqual(len(caught.exception.partial), 1)

    def test_host_cancel_propagates_into_workers(self):
        transports = [responder(delay=0.2) for _ in range(3)]
        clients = [client_for(item) for item in transports]
        state = {"calls": 0}

        def cancel() -> bool:
            state["calls"] += 1
            return state["calls"] > 3

        with self.assertRaises((HostCancelled, PartialAccountingError)):
            with host_cancel_scope(cancel):
                run_two_stage(task=TASK, candidates=catalog(), client=clients[0],
                              client_pool=clients[1:], deadline_seconds=5.0)

    def test_stage2_failure_keeps_stage1_accounting(self):
        base = responder()

        def failing(payload: dict) -> dict:
            if payload["state"].get("stage") == 2:
                raise OSError("synthetic stage-2 failure")
            return base(payload)

        with self.assertRaises(PartialAccountingError) as caught:
            run_two_stage(task=TASK, candidates=catalog(), client=client_for(failing))
        plan = plan_two_stage(TASK, catalog(), TwoStageConfig())
        self.assertEqual(len(caught.exception.partial), plan.stage1_requests)

    def test_stage2_none_choice_abstains(self):
        transport = responder(stage2_choice=NONE)
        result = run_two_stage(task=TASK, candidates=catalog(), client=client_for(transport))
        self.assertIsNone(result["selected"])
        self.assertIn("hosted_none_option", result["abstention_reason"])

    def test_single_partition_uses_one_request(self):
        transport = responder()
        result = run_two_stage(task=TASK, candidates=catalog(40, at=7), client=client_for(transport),
                               config=TwoStageConfig(hosted_detail=HOSTED_DETAIL_NAMES))
        self.assertEqual(len(transport.payloads), 1)
        self.assertEqual(result["selected"], "songsee")
        self.assertEqual(result["shortlist_policy"], SHORTLIST_POLICY_TWO_STAGE_SINGLE)
        # Names-only direct requests omit redundant description == name entries in state.
        for row in transport.payloads[0]["state"]["skills"]:
            self.assertEqual(set(row), {"name"})

    def test_stage2_local_description_nomination_rescues_opaque_skill(self):
        rows = catalog(40, at=7)
        rows[7] = {
            "name": "himalaya",
            "description": "Read, search, and send email over IMAP and SMTP from the terminal.",
        }

        def opaque_transport(payload: dict) -> dict:
            answers = {}
            for name, question in payload["questions"].items():
                if question["type"] == "noul":
                    answers[name] = {"noul": 0.92}
                    continue
                keys = list(question["criteria"])
                if payload["state"].get("stage") == 2 and "himalaya" in keys:
                    pick = "himalaya"
                else:
                    pick = NONE
                rest = [key for key in keys if key != pick]
                probabilities = {key: 0.01 / len(rest) for key in rest} if rest else {}
                probabilities[pick] = 0.99 if rest else 1.0
                answers[name] = {"choice": pick, "probabilities": probabilities, "confidence": 0.99}
            return {"model": EXPECTED_MODEL, "answers": answers, "usage": {"cost": 0.0001}, "latency_ms": 10.0}

        captured: list[dict] = []

        def recording(payload: dict) -> dict:
            captured.append(json.loads(json.dumps(payload)))
            return opaque_transport(payload)

        result = run_two_stage(
            task="Check my inbox over IMAP and reply to the latest email from the terminal.",
            candidates=rows,
            client=client_for(recording),
            config=TwoStageConfig(hosted_detail=HOSTED_DETAIL_DESCRIPTIONS),
        )
        self.assertEqual(result["selected"], "himalaya")
        self.assertEqual(result["stage2_local_nominee_count"], 1)
        self.assertEqual(len(captured), 2)
        self.assertIn("without descriptions", captured[0]["questions"]["needs_skill"]["instructions"])
        self.assertIn("himalaya", captured[1]["questions"]["skill"]["criteria"])

    def test_result_feeds_a_valid_privacy_safe_receipt(self):
        transport = responder()
        hosted = run_two_stage(task=TASK, candidates=catalog(), client=client_for(transport),
                               config=TwoStageConfig(hosted_detail=HOSTED_DETAIL_DESCRIPTIONS))
        result = {
            "status": "selected", "selected": hosted["selected"], "source": "jev",
            "hosted_attempted": True, "candidate_count": 403, "cache_hit": False,
            "routing_mode": "hosted_sanitized",
        }
        _copy_redacted_jev_metadata(result, hosted)
        receipt = build_routing_receipt(result)
        self.assertTrue(receipt_state.validate_receipt(receipt))
        self.assertEqual(receipt["terminal_state"], "hosted_selection")
        self.assertEqual(receipt["request_count"], hosted["request_count"])
        self.assertEqual(receipt["shortlist_policy"], SHORTLIST_POLICY_TWO_STAGE)
        self.assertNotIn(DESCRIPTION_MARKER, json.dumps(receipt))
        self.assertNotIn(TASK, json.dumps(receipt))


def _scripted(stage1: dict[str, float], *, needs1: float = 0.95, needs2: float = 0.95,
              stage2_pick: str | None = None, fit: dict[str, float] | None = None, sink=None):
    """Transport with fixed stage-1 probabilities and scripted stage-2 answers."""

    def transport(payload: dict) -> dict:
        if sink is not None:
            sink.append(json.loads(json.dumps(payload)))
        stage2 = payload["state"].get("stage") == 2
        rows = payload["state"].get("skills", [])
        answers = {}
        for key, question in payload["questions"].items():
            if key.startswith("fit_"):
                answers[key] = {"noul": (fit or {}).get(rows[int(key[4:])]["name"], 0.1)}
            elif question["type"] == "noul":
                answers[key] = {"noul": needs2 if stage2 else needs1}
            else:
                keys = list(question["criteria"])
                weights = {name: stage1.get(name, 0.0) for name in keys if name != NONE}
                if stage2:
                    weights = {stage2_pick: 0.97} if stage2_pick in keys else {}
                weights[NONE] = max(0.0, 1.0 - sum(weights.values()))
                pick = max(weights, key=weights.get)
                answers[key] = {"choice": pick, "probabilities": {k: weights.get(k, 0.0) for k in keys},
                                "confidence": 0.97}
        return {"model": EXPECTED_MODEL, "answers": answers, "usage": {"cost": 0.0001}, "latency_ms": 5.0}

    return transport


class CompactDescriptionsTests(unittest.TestCase):
    def setUp(self):
        egress_redaction.use_host_redactor(lambda text: text.replace("hunter2", "[REDACTED]"))
        self.addCleanup(egress_redaction._reset_for_tests)
        self.config = TwoStageConfig(hosted_detail=HOSTED_DETAIL_COMPACT_DESCRIPTIONS)

    def test_config_accepts_compact_and_clamps_max_preloaded_skills(self):
        parsed = TwoStageConfig.from_mapping({
            "automatic_skill_hosted_detail": HOSTED_DETAIL_COMPACT_DESCRIPTIONS,
            "automatic_skill_max_preloaded_skills": 9,
        })
        self.assertEqual(parsed.hosted_detail, HOSTED_DETAIL_COMPACT_DESCRIPTIONS)
        self.assertEqual(parsed.max_preloaded_skills, 2)
        self.assertEqual(TwoStageConfig.from_mapping({"automatic_skill_max_preloaded_skills": 0}).max_preloaded_skills, 1)
        self.assertEqual(TwoStageConfig().max_preloaded_skills, 1)

    def test_up_to_254_skills_use_one_deduplicated_request(self):
        rows = catalog(254, at=200)
        rows[3] = {"name": "long-one", "description": "word " * 100}
        transport = responder()
        result = run_two_stage(task=TASK, candidates=rows, client=client_for(transport), config=self.config)
        self.assertEqual((len(transport.payloads), result["request_count"]), (1, 1))
        self.assertEqual(result["selected"], "songsee")
        payload = transport.payloads[0]
        self.assertNotIn("skills", payload["state"])
        criteria = payload["questions"]["skill_chunk_0"]["criteria"]
        self.assertEqual(len(criteria), 255)
        self.assertIn("needs_skill", payload["questions"])
        self.assertTrue(all(len(text) <= MAX_COMPACT_DESCRIPTION_CHARS for text in criteria.values()))
        self.assertEqual(json.dumps(payload).count("audio spectrogram features"), 1)
        self.assertEqual(result["detail_sent_count"], 254)

    def test_restricted_snippet_degrades_only_that_skill_and_is_redacted(self):
        rows = catalog(40, at=7)
        rows[1] = {"name": "private-ops", "description": "Email ops" + "@" + "example.com for access"}
        rows[2] = {"name": "masked", "description": "Rotate the hunter2 fixture value"}
        snippets, withheld = compact_snippets(rows)
        self.assertNotIn("private-ops", snippets)
        self.assertEqual(withheld, 1)
        self.assertEqual(snippets["masked"], "Rotate the [REDACTED] fixture value")
        self.assertEqual(len(snippets), 39)

    def test_missing_redactor_sends_no_snippet(self):
        egress_redaction._reset_for_tests(None, loaded=True)
        transport = responder()
        run_two_stage(task=TASK, candidates=catalog(40, at=7), client=client_for(transport), config=self.config)
        self.assertNotIn(DESCRIPTION_MARKER, json.dumps(transport.payloads))

    def test_larger_catalog_partitions_with_snippets_then_rechecks(self):
        transport = responder()
        result = run_two_stage(task=TASK, candidates=catalog(), client=client_for(transport), config=self.config)
        plan = plan_two_stage(TASK, catalog(), self.config)
        self.assertEqual(plan.stage1_requests, 2)
        self.assertEqual(len(transport.payloads), plan.max_requests)
        self.assertEqual(result["selected"], "songsee")


class SinglePassTests(unittest.TestCase):
    def test_specialist_shortlist_and_confidence_gate_are_distinct(self):
        egress_redaction._reset_for_tests(lambda text: text, loaded=True)
        self.addCleanup(egress_redaction._reset_for_tests)
        target = "switchyard-effectiveness-audit"
        rows = [
            {"name": "hermes-switchyard-operations",
             "description": "Check Switchyard plugin status and troubleshoot its setup."},
            *({"name": f"hermes-plugin-{i}", "description": "Review Hermes agent plugin capability and activity reports."}
              for i in range(23)),
            *({"name": f"generic-{i}", "description": "Generic public utility"} for i in range(227)),
            {"name": target, "description": "Audit Jev decisions, compaction gains, routing accuracy, latency, "
             "and intervention outcomes across profiles, configuration, workflows, and settings."},
        ]
        broad = "Check whether Hermes Switchyard works. Review the plugin activity report and what needs fixing."
        specific = "Audit Switchyard routing and compaction failures in the Hermes plugin activity report."
        unrelated = "Review the Hermes desktop plugin activity report."
        for task, single, needs, reason in (
            (broad, True, 0.95, "hosted_none_option"),
            (broad, False, 0.95, None),
            (specific, True, 0.79, "needs_skill_below_threshold"),
            (specific, True, 0.80, None),
            (unrelated, True, 0.95, "hosted_none_option"),
            (unrelated, False, 0.95, "hosted_none_option"),
        ):
            with self.subTest(task=task, single=single, needs=needs):
                transport = Responder(target="absent" if task == unrelated else target, needs=needs)
                with AutomaticSkillRecommender(
                    configured_candidates=rows, routing_mode="hosted_sanitized", hosted_mode="always",
                    adoption_capable=True, client_factory=lambda: client_for(transport),
                    two_stage=TwoStageConfig(single_pass=single), cache_seconds=0,
                ) as router:
                    receipt = build_routing_receipt(router.recommend(task))
                self.assertEqual(receipt["selected"], None if reason else target)
                self.assertEqual(receipt["hosted_gate"]["reasons"], [reason] if reason else [])
                if task == broad:
                    self.assertEqual(receipt["offered_count"], 24 if single else 252)
                    offered = any(target in q.get("criteria", {}) for p in transport.payloads
                                  for q in p["questions"].values())
                    self.assertEqual(offered, not single)

    def test_small_descriptions_pool_sends_only_scanned_redacted_snippets_in_one_request(self):
        egress_redaction._reset_for_tests(lambda text: text.replace("hunter2", "[REDACTED]"), loaded=True)
        self.addCleanup(egress_redaction._reset_for_tests)
        rows = catalog(12, at=7)
        rows[1] = {"name": "private-ops", "description": "Email ops" + "@" + "example.com for access"}
        rows[2] = {"name": "masked", "description": "Rotate the hunter2 fixture value"}
        config = TwoStageConfig.from_mapping({"automatic_skill_single_pass": True})
        transport = responder()
        result = run_two_stage(task=TASK, candidates=rows, client=client_for(transport), config=config)
        self.assertEqual((result["selected"], len(transport.payloads)), ("songsee", 1))
        self.assertEqual(result["hosted_detail"], HOSTED_DETAIL_COMPACT_DESCRIPTIONS)
        criteria = transport.payloads[0]["questions"]["skill_chunk_0"]["criteria"]
        self.assertEqual(criteria["private-ops"], "private-ops")
        self.assertEqual(criteria["masked"], "Rotate the [REDACTED] fixture value")
        blob = json.dumps(transport.payloads)
        self.assertNotIn("example.com", blob)
        self.assertNotIn("hunter2", blob)
        self.assertEqual((result["detail_sent_count"], result["detail_withheld_count"]), (11, 1))

        # Without a Hermes redactor no snippet is sent: the usual two-stage plan runs.
        egress_redaction._reset_for_tests(None, loaded=True)
        transport = responder()
        result = run_two_stage(task=TASK, candidates=rows, client=client_for(transport), config=config)
        self.assertEqual((result["selected"], len(transport.payloads)), ("songsee", 2))
        self.assertNotIn(DESCRIPTION_MARKER, json.dumps(transport.payloads[0]))


class EarlyStopLocalGuardTests(unittest.TestCase):
    ROWS = [{"name": f"filler-{i:02d}", "description": f"Generic filler workflow {i}"} for i in range(39)] + [
        {"name": "himalaya", "description": "Read, search, and send email over IMAP and SMTP from the terminal."}
    ]

    def _run(self, task: str, detail: str):
        sink: list[dict] = []
        transport = _scripted({}, needs1=0.05, stage2_pick="himalaya", sink=sink)
        result = run_two_stage(task=task, candidates=self.ROWS, client=client_for(transport),
                               config=TwoStageConfig(hosted_detail=detail))
        return result, sink

    def test_local_nominee_overrides_early_stop_in_detail_modes(self):
        task = "Check my inbox over IMAP and reply to the latest email from the terminal."
        for detail in (HOSTED_DETAIL_DESCRIPTIONS, HOSTED_DETAIL_EXCERPT):
            with self.subTest(detail=detail):
                result, sink = self._run(task, detail)
                self.assertEqual(result["selected"], "himalaya")
                self.assertFalse(result["early_stop"])
                self.assertTrue(result["early_stop_local_guard"])
                self.assertEqual(len(sink), 2)

    def test_local_guard_promotes_nominee_even_when_top_k_is_full_or_one(self):
        # Exact overlap score = 0.1667 (passes >=0.15 guard, strictly below 0.20 ordinary promote).
        rows = [
            {"name": "alpha-a", "description": "unrelated helper one"},
            {"name": "alpha-b", "description": "unrelated helper two"},
            {"name": "himalaya", "description": "oslo prague lisbon dublin athens tokyo"},
        ]
        for top_k in (1, 2):
            with self.subTest(top_k=top_k):
                sink: list[dict] = []
                transport = _scripted({"alpha-a": 0.4, "alpha-b": 0.3}, needs1=0.05, stage2_pick="himalaya", sink=sink)
                result = run_two_stage(
                    task="tokyo paris berlin madrid rome vienna", candidates=rows, client=client_for(transport),
                    config=TwoStageConfig(hosted_detail=HOSTED_DETAIL_DESCRIPTIONS, recheck_top_k=top_k),
                )
                self.assertTrue(result["early_stop_local_guard"])
                self.assertEqual(result["selected"], "himalaya")
                self.assertIn("himalaya", sink[-1]["questions"]["skill"]["criteria"])

    def test_no_local_nominee_still_stops_early(self):
        result, sink = self._run("Tell me a joke about penguins", HOSTED_DETAIL_DESCRIPTIONS)
        self.assertTrue(result["early_stop"])
        self.assertIsNone(result["selected"])
        self.assertEqual(len(sink), 1)


class MultiSkillTests(unittest.TestCase):
    STAGE1 = {"filler-skill-010": 0.6, "filler-skill-300": 0.3}

    def _run(self, *, max_skills: int, fit: dict[str, float]):
        sink: list[dict] = []
        transport = _scripted(self.STAGE1, stage2_pick="filler-skill-010", fit=fit, sink=sink)
        result = run_two_stage(task=TASK, candidates=catalog(), client=client_for(transport),
                               config=TwoStageConfig(max_preloaded_skills=max_skills,
                                                     hosted_detail=HOSTED_DETAIL_NAMES))
        return result, sink

    def test_opt_in_selects_one_extra_finalist_that_passes_its_fit_question(self):
        result, sink = self._run(max_skills=2, fit={"filler-skill-010": 0.95, "filler-skill-300": 0.9})
        self.assertEqual(result["selected"], "filler-skill-010")
        self.assertEqual(result["also_selected"], ["filler-skill-300"])
        stage2 = sink[-1]["questions"]
        self.assertEqual(sorted(key for key in stage2 if key.startswith("fit_")), ["fit_0", "fit_1"])

    def test_extra_below_threshold_is_dropped(self):
        result, _ = self._run(max_skills=2, fit={"filler-skill-300": 0.5})
        self.assertEqual(result["also_selected"], [])

    def test_default_sends_no_fit_questions(self):
        result, sink = self._run(max_skills=1, fit={"filler-skill-300": 0.99})
        self.assertEqual(result["also_selected"], [])
        self.assertFalse(any(key.startswith("fit_") for key in sink[-1]["questions"]))

    def test_single_partition_compact_supports_two_skills_and_stays_one_call_for_one_contender(self):
        egress_redaction._reset_for_tests(lambda text: text, loaded=True)
        self.addCleanup(egress_redaction._reset_for_tests)
        small = catalog(10, at=5)
        # 2 contenders -> runs stage 2 with fit_* and selects both
        sink2: list[dict] = []
        t2 = _scripted({"filler-skill-001": 0.6, "filler-skill-002": 0.3}, stage2_pick="filler-skill-001",
                       fit={"filler-skill-001": 0.95, "filler-skill-002": 0.9}, sink=sink2)
        r2 = run_two_stage(task=TASK, candidates=small, client=client_for(t2),
                           config=TwoStageConfig(hosted_detail=HOSTED_DETAIL_COMPACT_DESCRIPTIONS, max_preloaded_skills=2))
        self.assertEqual((r2["selected"], r2["also_selected"], len(sink2)), ("filler-skill-001", ["filler-skill-002"], 2))
        # 1 clear contender -> skips stage 2 and stays at 1 request
        sink1: list[dict] = []
        t1 = _scripted({"filler-skill-001": 0.96}, sink=sink1)
        r1 = run_two_stage(task=TASK, candidates=small, client=client_for(t1),
                           config=TwoStageConfig(hosted_detail=HOSTED_DETAIL_COMPACT_DESCRIPTIONS, max_preloaded_skills=2))
        self.assertEqual((r1["selected"], r1["also_selected"], len(sink1)), ("filler-skill-001", [], 1))
        # Direct names-only path also includes also_selected: []
        rd = run_two_stage(task=TASK, candidates=small, client=client_for(responder()), config=TwoStageConfig())
        self.assertEqual(rd["also_selected"], [])


class OfflineBenchmarkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(ROOT / "evaluation" / "two_stage"))
        try:
            import benchmark as two_stage_benchmark  # type: ignore[import-not-found]
        finally:
            sys.path.pop(0)
        cls.module = two_stage_benchmark
        cls.report = two_stage_benchmark.run(two_stage_benchmark.load_fixtures())

    def test_report_is_marked_simulation_and_not_claimable(self):
        self.assertTrue(self.report["simulation"])
        self.assertFalse(self.report["claimable"])
        self.assertEqual(set(self.report["metrics"]), set(self.module.ARMS))

    def test_names_only_arms_send_no_detail_and_detailed_arms_do(self):
        metrics = self.report["metrics"]
        self.assertEqual(metrics["names_full_fan_out"]["description_bytes_sent"], 0)
        self.assertEqual(metrics["two_stage_names"]["description_bytes_sent"], 0)
        self.assertGreater(metrics["two_stage_descriptions"]["description_bytes_sent"], 0)

    def test_two_stage_uses_fewer_sequential_requests_than_full_fan_out(self):
        metrics = self.report["metrics"]
        for arm in ("two_stage_names", "two_stage_descriptions"):
            self.assertLess(
                metrics[arm]["critical_path_requests_mean"],
                metrics["names_full_fan_out"]["critical_path_requests_mean"],
            )
            self.assertLessEqual(metrics[arm]["requests_max"], metrics["names_full_fan_out"]["requests_max"])

    def test_every_case_has_one_record_per_arm(self):
        cases = {case["id"] for case in self.module.load_fixtures()["cases"]}
        for rows in self.report["records"].values():
            self.assertEqual([row["case_id"] for row in rows].__len__(), len(cases))
            self.assertEqual({row["case_id"] for row in rows}, cases)

    def test_fixtures_are_public_synthetic_and_labels_resolve(self):
        fixtures = self.module.load_fixtures()
        self.assertTrue(fixtures["public_synthetic"])
        names = {item["name"] for item in self.module.build_catalog(fixtures)}
        self.assertEqual(len(names), fixtures["catalog_size"])
        for case in fixtures["cases"]:
            if case["kind"] == "positive":
                self.assertIn(case["expected"], names)


if __name__ == "__main__":
    unittest.main()
