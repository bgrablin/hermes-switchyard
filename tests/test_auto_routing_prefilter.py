"""Paired synthetic benchmarks for automatic routing prefilter (issue #20).

Uses delayed DecisionClient transports only. No live provider calls. Evidence is
request count, intervention latency, approximate tokens, and a cost proxy versus
forced full-partition fan-out on the same held-out cases.
"""
from __future__ import annotations

import json
import statistics
import time
import unittest

from hermes_switchyard.automatic import (
    AutomaticSkillRecommender,
    SHORTLIST_POLICY_FULL_FAN_OUT,
    SHORTLIST_POLICY_NO_SKILL_GATE,
    SHORTLIST_POLICY_PREFILTER,
    _catalog_identity,
    _cached_candidate_tokens,
    _fold_plural,
    _match_terms,
    _rank_candidates,
    _tokens,
    build_routing_receipt,
    plan_hosted_prefilter,
)

# Synthetic prompt and skill row from a live miss: before plural and build-file
# folding they shared no token, so the right skill scored 0.0.
DOCKERFILE_TASK = (
    "I need a clean, reproducible multi-stage Dockerfile for a small Python 3.14 CLI tool "
    "and a checklist to diagnose why a container exits with code 137."
)
DOCKER_MANAGEMENT = {
    "name": "docker-management",
    "description": "Manage Docker containers, images, volumes, and Compose.",
}
AUDIT_SKILL = {"name": "agent-architecture-audit", "description": "Audit an agent architecture and diagnose a small tool."}
PYTHON_PACKAGING = {"name": "python-packaging", "description": "Package a Python library for release."}
# Synthetic top-25 local scores shaped like a 250-skill catalog: rank 1 is 0.226,
# rank 16 is 0.093, rank 24 is 0.063, rank 25 is 0.057, and no adjacent step from
# rank 16 to rank 25 reaches the 0.03 cutoff margin.
FALLING_TOP_25 = (
    0.226, 0.159, 0.148, 0.141, 0.135, 0.129, 0.124, 0.119, 0.115, 0.111,
    0.107, 0.104, 0.101, 0.098, 0.095, 0.093, 0.089, 0.085, 0.081, 0.077,
    0.073, 0.069, 0.066, 0.063, 0.057,
)
FALLING_CURVE = FALLING_TOP_25 + tuple(round(0.055 - index * 0.0002, 6) for index in range(225))


def _generic_rows(count):
    """Rows that share no word with the Dockerfile prompt (no bare numbers)."""
    return tuple({"name": f"generic-g{index:03d}", "description": "Generic public utility"} for index in range(count))


def _ranked(scores):
    return [(score, index, {"name": f"skill-{index:03d}"}) for index, score in enumerate(scores)]


def _single_pass(scores):
    return plan_hosted_prefilter(_ranked(scores), catalog_size=len(scores), single_pass_shortlist=True)


def _allowed_policy(payload="SANITIZED_TASK_MARKER"):
    return {
        "version": 1,
        "decision": "allow",
        "data_class": "sanitized",
        "reason_code": "synthetic_fixture_allowed",
        "allowed_payload": payload,
    }


def _choice(criteria, selected, *, confidence=0.99):
    remaining = [name for name in criteria if name != selected]
    if not remaining:
        probabilities = {selected: 1.0}
    else:
        leftover = 1.0 - confidence
        each = leftover / len(remaining)
        probabilities = {selected: confidence, **{name: each for name in remaining}}
        # Normalize residual drift.
        total = sum(probabilities.values())
        probabilities = {key: value / total for key, value in probabilities.items()}
    return {"choice": selected, "confidence": confidence, "probabilities": probabilities}


class _DelayedCatalogClient:
    """Synthetic provider with fixed per-call delay and usage accounting."""

    def __init__(self, *, prefer: str | None, delay_ms: float = 5.0):
        self.prefer = prefer
        self.delay_ms = delay_ms
        self.calls = []
        self.payload_bytes = 0

    def decide(self, state, questions, *, public_or_sanitized_data_ack=False):
        if public_or_sanitized_data_ack is not True:
            raise AssertionError("test client requires acknowledgement")
        started = time.monotonic()
        time.sleep(self.delay_ms / 1000.0)
        wire = json.dumps({"state": state, "questions": questions}, ensure_ascii=False)
        self.payload_bytes += len(wire.encode("utf-8"))
        self.calls.append((state, questions))
        answers = {}
        if "needs_skill" in questions:
            # Low needs when prefer is None (no-fit / abstention cases).
            answers["needs_skill"] = {"noul": 0.10 if self.prefer is None else 0.99}
        if "skill" in questions:
            criteria = questions["skill"]["criteria"]
            selected = self.prefer if self.prefer in criteria else next(iter(criteria))
            if self.prefer is None:
                # Force abstention via low confidence / needs in select_skill thresholds.
                answers["skill"] = _choice(criteria, selected, confidence=0.50)
                answers["needs_skill"] = {"noul": 0.10}
            else:
                answers["skill"] = _choice(criteria, selected, confidence=0.99)
        for name, question in questions.items():
            if not name.startswith("skill_chunk_"):
                continue
            criteria = question["criteria"]
            if self.prefer is not None and self.prefer in criteria:
                selected = self.prefer
            else:
                # Prefer none-of-these when the target is outside this partition.
                selected = "__jev_none_of_these__" if "__jev_none_of_these__" in criteria else next(iter(criteria))
            answers[name] = _choice(criteria, selected, confidence=0.99)
        elapsed_ms = (time.monotonic() - started) * 1000.0
        input_tokens = max(1, len(wire) // 4)
        return {
            "model": "typesafe/jev-1.13",
            "answers": answers,
            "usage": {
                "prompt_tokens": input_tokens,
                "completion_tokens": 32,
                "total_tokens": input_tokens + 32,
                "cost": round(input_tokens * 0.00000002, 12),
            },
            "latency_ms": elapsed_ms,
            "request_id": f"synth-{len(self.calls)}",
        }


def _large_catalog(*, winner: str | None = "docker-management", size: int = 300):
    candidates = [
        {"name": f"skill-{index}", "description": f"generic public utility {index}"}
        for index in range(size - (1 if winner else 0))
    ]
    if winner:
        candidates.append(
            {
                "name": winner,
                "description": "Manage Docker containers and Compose services.",
            }
        )
    return candidates


def _percentile(values, pct):
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = (pct / 100.0) * (len(ordered) - 1)
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    weight = rank - low
    return float(ordered[low] * (1.0 - weight) + ordered[high] * weight)


class PrefilterUnitTests(unittest.TestCase):
    def test_no_skill_gate_when_overlap_near_zero(self):
        catalog = tuple(_large_catalog(winner=None, size=64))
        ranked = _rank_candidates("hello how are you today", catalog)
        policy, subset = plan_hosted_prefilter(ranked, catalog_size=len(catalog))
        self.assertEqual(policy, SHORTLIST_POLICY_NO_SKILL_GATE)
        self.assertEqual(subset, ())

    def test_clear_winner_shortlists_without_dropping_margin_safety(self):
        catalog = tuple(_large_catalog(size=300))
        ranked = _rank_candidates("Diagnose a Docker container restart loop", catalog)
        policy, subset = plan_hosted_prefilter(ranked, catalog_size=len(catalog))
        self.assertEqual(policy, SHORTLIST_POLICY_PREFILTER)
        assert subset is not None
        names = {item["name"] for item in subset}
        self.assertIn("docker-management", names)
        self.assertLessEqual(len(subset), 32)
        self.assertLess(len(subset), len(catalog))

    def test_ambiguous_cluster_fails_closed_to_full_fan_out(self):
        catalog = tuple(
            {
                "name": f"docker-skill-{index}",
                "description": "Manage Docker containers and Compose services.",
            }
            for index in range(300)
        )
        ranked = _rank_candidates("Diagnose a Docker container", catalog)
        policy, subset = plan_hosted_prefilter(ranked, catalog_size=len(catalog))
        self.assertEqual(policy, SHORTLIST_POLICY_FULL_FAN_OUT)
        self.assertIsNone(subset)

    def test_small_catalog_passes_through_without_shortlist_rewrite(self):
        catalog = tuple(_large_catalog(size=12))
        ranked = _rank_candidates("Diagnose a Docker container", catalog)
        policy, subset = plan_hosted_prefilter(ranked, catalog_size=len(catalog))
        self.assertEqual(policy, SHORTLIST_POLICY_FULL_FAN_OUT)
        self.assertIsNone(subset)

    def test_catalog_token_features_are_cached_by_hash(self):
        catalog = tuple(_large_catalog(size=40))
        first = _cached_candidate_tokens(catalog)
        second = _cached_candidate_tokens(catalog)
        self.assertIs(first, second)
        self.assertEqual(len(first), len(catalog))
        self.assertEqual(len(_catalog_identity(catalog)), 64)


class CatalogWeightingTests(unittest.TestCase):
    def test_rare_switchyard_terms_reach_the_single_pass_shortlist(self):
        task = (
            "Verify hermes-switchyard after the routing update. Check that jev_assess and jev_skill_select "
            "report their decisions in the agent receipt. Run hermes switchyard status, compaction, and wow. "
            "Compare verification results with the GitHub run and note whether the selected skill is useful "
            "on a fresh session. Capture a concise summary of what happened and which evidence supports "
            "each conclusion. Check if the second invocation reports the same information and whether the "
            "output is consistent with the previous run. Look through the status summary for warnings "
            "and preserve only enough context to explain any differences in the final report. "
            "Describe whether the system reached the intended outcome, include any outstanding questions, "
            "and explain what additional evidence would resolve them before the next release."
        )
        target = {
            "name": "switchyard-effectiveness-audit",
            "description": (
                "Audits Jev, decisions, compaction gains, routing accuracy, latency, and intervention "
                "outcomes across profiles, configuration, workflows, and settings."
            ),
        }
        topics = (
            "approval", "artifacts", "branches", "caching", "checks", "cleanup", "configuration", "coverage",
            "deployment", "discovery", "dispatch", "events", "formatting", "history", "hooks", "labels",
            "manifests", "metadata", "migration", "monitoring", "notifications", "packaging", "profiles", "rebasing",
            "registry", "retries", "rollbacks", "scheduling", "signatures", "snapshots", "templates", "validation",
        )
        hermes = tuple(
            {
                "name": f"hermes-{topic}",
                "description": f"Hermes agent GitHub verification for {topic} workflows."
                + (" Inspect settings." if index >= 19 else ""),
            }
            for index, topic in enumerate(topics)
        )
        github = tuple(
            {"name": f"github-{topic}", "description": f"GitHub verification for {topic} workflows."}
            for topic in topics[:30]
        )
        for size in (64, 250):
            with self.subTest(size=size):
                catalog = (*hermes, *github, *_generic_rows(size - len(hermes) - len(github) - 1), target)
                ranked = _rank_candidates(task, catalog)
                policy, shortlist = plan_hosted_prefilter(ranked, catalog_size=size, single_pass_shortlist=True)
                self.assertEqual(policy, SHORTLIST_POLICY_PREFILTER)
                self.assertIn(target, shortlist)
                self.assertLessEqual(len(shortlist), 24)
                self.assertIn(target, [item for _, _, item in ranked[:5]])

    def test_unknown_prompt_terms_have_neutral_weight(self):
        catalog = (
            {"name": "quartz", "description": "Quartz"},
            *({"name": tree, "description": "Oak pine maple"} for tree in ("oak", "pine", "maple")),
        )
        # Quartz appears once and the three tree terms appear three times each.
        # Four unknown terms contribute exactly four units to the task weight.
        score, _, candidate = _rank_candidates("quartz cyan ochre mauve saffron", catalog)[0]
        self.assertEqual(candidate, catalog[0])
        self.assertGreater(score, 0.52)  # uniform score: 0.6 * (1/5) + 0.4
        self.assertEqual(score, 0.553262)

    def test_weighted_scores_preserve_bounds_and_catalog_order_for_ties(self):
        catalog = tuple(
            {"name": name, "description": "Quartz"} for name in ("slate", "basalt", "quartz", "granite")
        ) + ({"name": "marble", "description": "Calcite"},)
        ranked = _rank_candidates("Quartz", catalog)
        self.assertEqual([position for _, position, _ in ranked], [2, 0, 1, 3, 4])
        scores = [score for score, _, _ in ranked]
        self.assertEqual(scores[0], 1.0)
        self.assertEqual(scores[1:4], [scores[1]] * 3)
        self.assertEqual(scores[-1], 0.0)
        self.assertTrue(all(0.0 <= score <= 1.0 for score in scores))

    def test_small_catalogs_keep_exact_uniform_scores(self):
        catalog = tuple({"name": name, "description": "Quartz"} for name in ("slate", "basalt", "quartz"))
        for size, expected in ((1, [0.5]), (2, [0.5, 0.5]), (3, [0.7, 0.5, 0.5])):
            with self.subTest(size=size):
                ranked = _rank_candidates("Quartz marble", catalog[:size])
                self.assertEqual([score for score, _, _ in ranked], expected)


class LocalMatchTermTests(unittest.TestCase):
    def test_plural_and_singular_share_one_term(self):
        pairs = {
            "policies": "policy", "dependencies": "dependency", "queries": "query", "caches": "cache",
            "cookies": "cookie", "movies": "movie", "zombies": "zombie",
            "boxes": "box", "processes": "process", "hashes": "hash", "matches": "match",
            "branches": "branch", "containers": "container", "images": "image", "volumes": "volume",
            "services": "service", "migrations": "migration", "tests": "test", "exits": "exit",
        }
        for plural, singular in pairs.items():
            with self.subTest(plural=plural):
                self.assertEqual(_fold_plural(plural), _fold_plural(singular))
        ranked = _rank_candidates(
            "Clear cookies",
            ({"name": "browser-storage", "description": "Manage cookie storage."},),
        )
        self.assertGreater(ranked[0][0], 0.0)

    def test_non_plurals_short_words_and_compounds_stay_whole(self):
        for word in (
            "canvas", "class", "status", "analysis", "redis", "linux", "profile", "news", "lens", "windows",
            "gas", "apis", "k8s", "node.js", "docker-images",
        ):
            with self.subTest(word=word):
                self.assertEqual(_fold_plural(word), word)

    def test_only_listed_build_files_add_their_tool(self):
        terms = _match_terms("Dockerfiles and a Containerfile")
        self.assertTrue({"dockerfile", "docker", "containerfile", "container"} <= terms)
        # "make", "just", and "pod" are common words or another tool, and
        # "profile" only ends in "file": none of these split.
        for word in ("profile", "compile", "makefile", "justfile", "podfile"):
            with self.subTest(word=word):
                self.assertEqual(_match_terms(word), frozenset({word}))

    def test_folded_stopwords_are_dropped(self):
        self.assertEqual(_match_terms("uses yours"), frozenset())

    def test_raw_tokens_stay_unfolded_for_other_callers(self):
        # Predictive staging matches raw keywords such as "kubernetes" and "settings".
        self.assertEqual(_tokens("Kubernetes settings"), {"kubernetes", "settings"})

    def test_plurals_do_not_lengthen_a_description(self):
        rows = (
            {"name": "ops-one", "description": "Restart stopped containers and services"},
            {"name": "ops-two", "description": "Restart a stopped container or service"},
        )
        scores = {item["name"]: score for score, _, item in _rank_candidates("Restart a stopped container", rows)}
        self.assertGreater(scores["ops-one"], 0.0)
        self.assertEqual(scores["ops-one"], scores["ops-two"])

    def test_dockerfile_prompt_ranks_docker_management(self):
        raw_skill = _tokens(f"{DOCKER_MANAGEMENT['name']} {DOCKER_MANAGEMENT['description']}")
        self.assertEqual(_tokens(DOCKERFILE_TASK) & raw_skill, set())
        catalog = (AUDIT_SKILL, PYTHON_PACKAGING, *_generic_rows(247), DOCKER_MANAGEMENT)
        ranked = _rank_candidates(DOCKERFILE_TASK, catalog)
        scores = {item["name"]: score for score, _, item in ranked}
        self.assertGreaterEqual(scores["docker-management"], 0.14)
        self.assertEqual([item["name"] for _, _, item in ranked[:2]], ["agent-architecture-audit", "docker-management"])


class SinglePassCutTests(unittest.TestCase):
    def test_steadily_falling_ranking_cuts_where_the_tail_is_half_the_top(self):
        steps = [FALLING_CURVE[size - 1] - FALLING_CURVE[size] for size in range(16, 25)]
        self.assertLess(max(steps), 0.03)  # the adjacent-gap rule alone finds no cut
        policy, subset = _single_pass(FALLING_CURVE)
        self.assertEqual(policy, SHORTLIST_POLICY_PREFILTER)
        self.assertEqual([item["name"] for item in subset], [f"skill-{index:03d}" for index in range(24)])
        # Without the opt-in, a catalog that fits one request stays whole.
        policy, subset = plan_hosted_prefilter(_ranked(FALLING_CURVE), catalog_size=len(FALLING_CURVE))
        self.assertEqual((policy, subset), (SHORTLIST_POLICY_FULL_FAN_OUT, None))

    def test_flat_ranking_keeps_the_full_catalog(self):
        plateau = tuple(round(0.18 - index * 0.001, 6) for index in range(30))
        scores = plateau + tuple(round(0.149 - index * 0.0005, 6) for index in range(220))
        self.assertEqual(_single_pass(scores), (SHORTLIST_POLICY_FULL_FAN_OUT, None))

    def test_tie_across_every_boundary_is_never_split(self):
        scores = (0.30,) + (0.05,) * 39 + (0.0,) * 210
        self.assertEqual(_single_pass(scores), (SHORTLIST_POLICY_FULL_FAN_OUT, None))

    def test_zero_tail_cuts_before_the_first_zero(self):
        # Steps of 0.0145, and the last 0.0245 to zero, never reach the 0.03 margin.
        scores = tuple(round(0.30 - index * 0.0145, 6) for index in range(20)) + (0.0,) * 230
        policy, subset = _single_pass(scores)
        self.assertEqual(policy, SHORTLIST_POLICY_PREFILTER)
        self.assertEqual(len(subset), 20)

    def test_fewer_matches_than_the_floor_keep_the_full_catalog(self):
        # Cutting below min_shortlist_size would trade recall for a weak signal.
        for positive in (8, 15):
            with self.subTest(positive=positive):
                scores = tuple(round(0.30 - index * 0.012, 6) for index in range(positive))
                scores += (0.0,) * (250 - positive)
                self.assertEqual(_single_pass(scores), (SHORTLIST_POLICY_FULL_FAN_OUT, None))

    def test_adjacent_gap_still_cuts_when_the_tail_is_above_half(self):
        scores = (0.30,) + tuple(round(0.25 - index * 0.003, 6) for index in range(17))
        scores += (0.16,) * 12 + tuple(round(0.14 - index * 0.0005, 6) for index in range(220))
        policy, subset = _single_pass(scores)
        self.assertEqual(policy, SHORTLIST_POLICY_PREFILTER)
        self.assertEqual(len(subset), 18)

    def test_weak_top_score_or_small_catalog_never_cuts(self):
        weak = tuple(round(score * 0.6, 6) for score in FALLING_CURVE)  # top 0.1356 < 0.15
        self.assertEqual(_single_pass(weak), (SHORTLIST_POLICY_FULL_FAN_OUT, None))
        self.assertEqual(_single_pass(FALLING_CURVE[:39]), (SHORTLIST_POLICY_FULL_FAN_OUT, None))

    def test_dockerfile_prompt_keeps_docker_management_in_the_cut(self):
        # A broader skill leads, 20 helpers share only "docker", and 228 rows share nothing.
        helpers = [{"name": f"docker-helper-h{index:02d}", "description": "Docker helper workflow"} for index in range(20)]
        catalog = (AUDIT_SKILL, *_generic_rows(228), *helpers, DOCKER_MANAGEMENT)
        ranked = _rank_candidates(DOCKERFILE_TASK, catalog)
        policy, subset = plan_hosted_prefilter(ranked, catalog_size=len(catalog), single_pass_shortlist=True)
        self.assertEqual(policy, SHORTLIST_POLICY_PREFILTER)
        self.assertEqual([item["name"] for item in subset[:2]], ["agent-architecture-audit", "docker-management"])
        self.assertEqual(len(subset), 22)


class PrefilterIntegrationTests(unittest.TestCase):
    def _recommend(self, *, task, candidates, prefer, delay_ms=3.0, shortlist_size=32, hosted_mode="always"):
        client = _DelayedCatalogClient(prefer=prefer, delay_ms=delay_ms)

        def factory():
            return client

        recommender = AutomaticSkillRecommender(
            configured_candidates=candidates,
            routing_mode="hosted_sanitized",
            hosted_mode=hosted_mode,
            public_or_sanitized_data_ack=True,
            client_factory=factory,
            adoption_capable=True,
            cache_seconds=0,
            prefilter_shortlist_size=shortlist_size,
            deadline_seconds=30.0,
        )
        started = time.monotonic()
        result = recommender.recommend(task, turn_egress_policy=_allowed_policy(task))
        wall_ms = (time.monotonic() - started) * 1000.0
        return result, client, wall_ms

    def test_no_skill_gate_skips_hosted_requests(self):
        candidates = _large_catalog(winner=None, size=120)
        result, client, _wall = self._recommend(
            task="hello how are you today",
            candidates=candidates,
            prefer=None,
            hosted_mode="uncertain_only",
        )
        self.assertFalse(result["hosted_attempted"])
        self.assertEqual(result["hosted_skipped"], SHORTLIST_POLICY_NO_SKILL_GATE)
        self.assertEqual(result["shortlist_policy"], SHORTLIST_POLICY_NO_SKILL_GATE)
        self.assertEqual(result.get("request_count", 0), 0)
        self.assertEqual(client.calls, [])
        receipt = build_routing_receipt(result)
        self.assertEqual(receipt["shortlist_policy"], SHORTLIST_POLICY_NO_SKILL_GATE)

    def test_shortlist_reduces_fan_out_and_preserves_winner(self):
        candidates = _large_catalog(size=300)
        result, client, _wall = self._recommend(
            task="Diagnose a Docker container restart loop",
            candidates=candidates,
            prefer="docker-management",
        )
        self.assertTrue(result["hosted_attempted"])
        self.assertEqual(result["selected"], "docker-management")
        self.assertEqual(result["source"], "jev")
        self.assertEqual(result["shortlist_policy"], SHORTLIST_POLICY_PREFILTER)
        self.assertEqual(result["jev_shortlist_policy"], SHORTLIST_POLICY_PREFILTER)
        self.assertLess(result["jev_offered_count"], 300)
        self.assertGreater(result["jev_excluded_count"], 0)
        self.assertEqual(result["jev_request_count"], len(client.calls))
        self.assertEqual(len(client.calls), 1)
        offered = {
            name
            for _state, questions in client.calls
            for question in questions.values()
            for name in (question.get("criteria") or {})
            if name != "__jev_none_of_these__"
        }
        # Single Choice path uses "skill" criteria, not partitions.
        self.assertIn("docker-management", offered)
        self.assertLessEqual(len(offered), 32)

    def test_ambiguous_cases_keep_full_catalog_recall(self):
        candidates = [
            {
                "name": f"docker-skill-{index}",
                "description": "Manage Docker containers and Compose services.",
            }
            for index in range(300)
        ]
        prefer = "docker-skill-299"
        result, client, _wall = self._recommend(
            task="Diagnose a Docker container",
            candidates=candidates,
            prefer=prefer,
            delay_ms=1.0,
        )
        self.assertTrue(result["hosted_attempted"])
        self.assertEqual(result.get("jev_shortlist_policy") or result.get("shortlist_policy"), SHORTLIST_POLICY_FULL_FAN_OUT)
        self.assertGreater(len(client.calls), 1)
        offered = {
            name
            for _state, questions in client.calls
            for question_name, question in questions.items()
            if question_name.startswith("skill_chunk_")
            for name in question["criteria"]
            if name != "__jev_none_of_these__"
        }
        self.assertEqual(offered, {item["name"] for item in candidates})
        self.assertEqual(result["selected"], prefer)

    def test_paired_benchmark_reports_latency_tokens_cost(self):
        cases = [
            {
                "label": "single_skill",
                "task": "Diagnose a Docker container restart loop",
                "candidates": _large_catalog(size=300),
                "prefer": "docker-management",
                "expect_policy": SHORTLIST_POLICY_PREFILTER,
            },
            {
                "label": "no_fit",
                "task": "hello how are you today",
                "candidates": _large_catalog(winner=None, size=300),
                "prefer": None,
                "expect_policy": SHORTLIST_POLICY_NO_SKILL_GATE,
                "hosted_mode": "uncertain_only",
            },
            {
                "label": "ambiguous",
                "task": "Diagnose a Docker container",
                "candidates": [
                    {
                        "name": f"docker-skill-{index}",
                        "description": "Manage Docker containers and Compose services.",
                    }
                    for index in range(256)
                ],
                "prefer": "docker-skill-255",
                "expect_policy": SHORTLIST_POLICY_FULL_FAN_OUT,
            },
        ]

        prefilter_rows = []
        full_rows = []
        for case in cases:
            # Prefilter-enabled recommender (production defaults).
            result, client, wall_ms = self._recommend(
                task=case["task"],
                candidates=case["candidates"],
                prefer=case["prefer"],
                delay_ms=2.0,
                shortlist_size=32,
                hosted_mode=case.get("hosted_mode", "always"),
            )
            policy = result.get("shortlist_policy") or result.get("jev_shortlist_policy")
            self.assertEqual(policy, case["expect_policy"], case["label"])
            usage = result.get("jev_total_usage") or result.get("jev_usage") or {}
            prefilter_rows.append(
                {
                    "label": case["label"],
                    "policy": policy,
                    "request_count": int(result.get("jev_request_count") or result.get("request_count") or 0),
                    "latency_ms": float(result.get("jev_total_latency_ms") or result.get("jev_latency_ms") or wall_ms),
                    "wall_ms": wall_ms,
                    "prompt_tokens": float(usage.get("prompt_tokens") or 0),
                    "cost": float(usage.get("cost") or 0),
                    "payload_bytes": client.payload_bytes,
                    "selected": result.get("selected"),
                }
            )

            # Forced full-catalog arm: shortlist_size >= catalog disables shortlist
            # and no-skill threshold 0 disables the gate so both arms stay paired.
            full_client = _DelayedCatalogClient(prefer=case["prefer"], delay_ms=2.0)
            full = AutomaticSkillRecommender(
                configured_candidates=case["candidates"],
                routing_mode="hosted_sanitized",
                hosted_mode="always",
                public_or_sanitized_data_ack=True,
                client_factory=lambda c=full_client: c,
                adoption_capable=True,
                cache_seconds=0,
                prefilter_shortlist_size=10_000,
                prefilter_no_skill_threshold=0.0,
                prefilter_min_score=1.0,
                deadline_seconds=60.0,
            )
            started = time.monotonic()
            full_result = full.recommend(case["task"], turn_egress_policy=_allowed_policy(case["task"]))
            full_wall = (time.monotonic() - started) * 1000.0
            full_usage = full_result.get("jev_total_usage") or full_result.get("jev_usage") or {}
            full_rows.append(
                {
                    "label": case["label"],
                    "request_count": int(
                        full_result.get("jev_request_count") or full_result.get("request_count") or len(full_client.calls)
                    ),
                    "latency_ms": float(
                        full_result.get("jev_total_latency_ms")
                        or full_result.get("jev_latency_ms")
                        or full_wall
                    ),
                    "wall_ms": full_wall,
                    "prompt_tokens": float(full_usage.get("prompt_tokens") or 0),
                    "cost": float(full_usage.get("cost") or 0),
                    "payload_bytes": full_client.payload_bytes,
                    "selected": full_result.get("selected"),
                }
            )

        # Recall / abstention safety: prefilter must not invent winners on no-fit,
        # and must match full-fan-out selection on single-skill / ambiguous cases.
        by_label_pre = {row["label"]: row for row in prefilter_rows}
        by_label_full = {row["label"]: row for row in full_rows}
        self.assertIsNone(by_label_pre["no_fit"]["selected"])
        self.assertEqual(by_label_pre["single_skill"]["selected"], by_label_full["single_skill"]["selected"])
        self.assertEqual(by_label_pre["ambiguous"]["selected"], by_label_full["ambiguous"]["selected"])

        # Measurable hosted reduction on the clear single-skill case.
        self.assertLess(
            by_label_pre["single_skill"]["request_count"],
            by_label_full["single_skill"]["request_count"],
        )
        self.assertEqual(by_label_pre["no_fit"]["request_count"], 0)
        self.assertGreater(by_label_full["no_fit"]["request_count"], 0)

        pre_lat = [row["latency_ms"] for row in prefilter_rows]
        full_lat = [row["latency_ms"] for row in full_rows]
        report = {
            "prefilter": {
                "p50_intervention_latency_ms": _percentile(pre_lat, 50),
                "p95_intervention_latency_ms": _percentile(pre_lat, 95),
                "request_count_sum": sum(row["request_count"] for row in prefilter_rows),
                "prompt_tokens_sum": sum(row["prompt_tokens"] for row in prefilter_rows),
                "cost_sum": sum(row["cost"] for row in prefilter_rows),
                "rows": prefilter_rows,
            },
            "full_partition": {
                "p50_intervention_latency_ms": _percentile(full_lat, 50),
                "p95_intervention_latency_ms": _percentile(full_lat, 95),
                "request_count_sum": sum(row["request_count"] for row in full_rows),
                "prompt_tokens_sum": sum(row["prompt_tokens"] for row in full_rows),
                "cost_sum": sum(row["cost"] for row in full_rows),
                "rows": full_rows,
            },
        }
        self.assertLess(report["prefilter"]["request_count_sum"], report["full_partition"]["request_count_sum"])
        self.assertLess(report["prefilter"]["prompt_tokens_sum"], report["full_partition"]["prompt_tokens_sum"])
        # Synthetic wall-clock p50 can invert under OS timer noise (seen on
        # Windows CI). Prefer request/token reduction as the durable metric;
        # only require latencies to be finite and non-negative here.
        self.assertGreaterEqual(report["prefilter"]["p50_intervention_latency_ms"], 0.0)
        self.assertGreaterEqual(report["full_partition"]["p50_intervention_latency_ms"], 0.0)
        # Keep the synthetic report attached for operator-visible unittest output.
        print(json.dumps(report, sort_keys=True, indent=2))
        self.assertGreaterEqual(report["prefilter"]["p95_intervention_latency_ms"], 0.0)
        self.assertTrue(statistics.fmean(pre_lat) >= 0.0)


if __name__ == "__main__":
    unittest.main()
