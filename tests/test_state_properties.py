"""Deterministic properties of cache-locked compaction and predictive skill staging.

Seeded operation sequences check decisions, receipts, transcripts, and synthetic
client calls. A manual clock and a held job queue make the interleavings repeatable.
"""

from __future__ import annotations

import copy
import random
import re
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

from hermes_switchyard import cache_locked_compaction as clc
from hermes_switchyard import egress_redaction
from hermes_switchyard import predictive_skill_stager as pss

from test_cache_locked_compaction import Clock, InlineService
from test_predictive_skill_stager import DeferredService
from test_support import HermesHomeTestCase

CONTEXT = 100_000
THRESHOLD = 75_000
COLD_FLOOR = 65_000
CEILING = 88_000
DROP = ("superseded_diagnostic", 0)
KEEP = ("hard_user_constraint", 3)


class ScoringClient:
    """Labels each metadata-only block with ``verdict(block)`` and records batch sizes."""

    def __init__(self, verdict) -> None:
        self.verdict = verdict
        self.batches: list[int] = []

    def decide(self, state, questions, **_kwargs):
        self.batches.append(len(state["blocks"]))
        answers = {}
        for block in state["blocks"]:
            kind, retention = self.verdict(block)
            answers[f"b{block['block']}_kind"] = {"choice": kind}
            answers[f"b{block['block']}_retention"] = {"score": retention}
        return {"answers": answers}

    def close(self) -> None:
        pass


def _mixed_verdict(length: int) -> tuple[str, int]:
    return DROP if length % 3 else KEEP


def _synthetic_transcript(rng: random.Random, n_middle: int) -> tuple[list[dict], set[int]]:
    """Generate protected head and tail messages and return the eligible middle indices."""
    messages: list[dict] = [
        {"role": "system", "content": "Synthetic system prompt."},
        {"role": "user", "content": "Head request."},
        {"role": "assistant", "content": "Protected head reply. " * 25},
        {"role": "user", "content": "Head follow-up."},
    ]
    eligible: set[int] = set()
    for step in range(n_middle):
        body = f"synthetic step {step} output\n" + "diagnostic line " * rng.randint(20, 80)
        shape = rng.choice(("tool_pair", "assistant_text", "user", "reasoning_sidecar", "multimodal"))
        if shape == "tool_pair":
            call_id = f"call_{step}"
            messages.append({"role": "assistant", "content": "", "tool_calls": [
                {"id": call_id, "type": "function", "function": {"name": "terminal", "arguments": "{}"}}]})
            eligible.add(len(messages))
            messages.append({"role": "tool", "tool_call_id": call_id, "content": body})
        elif shape == "assistant_text":
            eligible.add(len(messages))
            messages.append({"role": "assistant", "content": body})
        elif shape == "user":
            messages.append({"role": "user", "content": f"user note {step}: " + body})
        elif shape == "reasoning_sidecar":
            messages.append({"role": "assistant", "content": body, "reasoning_content": "synthetic reasoning"})
        else:
            messages.append({"role": "assistant", "content": [
                {"type": "text", "text": body}, {"type": "image_url", "image_url": {"url": "data:,"}}]})
    messages += [{"role": "user" if i % 2 == 0 else "assistant", "content": f"Protected tail {i}. " * 25}
                 for i in range(6)]
    return messages, eligible


class CompactionStateProperties(HermesHomeTestCase):
    def setUp(self) -> None:
        super().setUp()
        scratch = tempfile.TemporaryDirectory(prefix="switchyard-props-compaction-")
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name)
        self.engines = 0

    def make_engine(self, client, clock: Clock):
        self.engines += 1
        history = self.scratch / f"h{self.engines}" / clc.COMPACTION_HISTORY_FILENAME
        engine = clc.CacheLockedContextEngine(
            lambda: client, service=InlineService(), clock=clock,
            history_path=history, history_service=InlineService(),
        )
        self.addCleanup(engine.close)
        engine.context_length, engine.threshold_tokens = CONTEXT, THRESHOLD
        return engine, history

    def test_warm_deferral_never_overrides_the_hard_ceiling_over_seeded_sequences(self) -> None:
        grid = (0, COLD_FLOOR - 1, COLD_FLOOR, THRESHOLD - 1, THRESHOLD, CEILING - 1, CEILING, CEILING + 1, CONTEXT)
        first_trigger = {"cold": COLD_FLOOR, "unknown": THRESHOLD, "lukewarm": THRESHOLD, "warm": CEILING}
        seen_phases = set()
        deferral_records = 0
        for seed in range(48):
            rng = random.Random(seed)
            clock = Clock()
            engine, history = self.make_engine(ScoringClient(lambda _block: KEEP), clock)
            self.assertEqual(engine.hard_ceiling(), CEILING)
            last: tuple[float, int] | None = None  # (response time, cached tokens) of the last usage reading
            for step in range(24):
                action = rng.random()
                if action < 0.4:
                    if rng.random() < 0.15:
                        engine.update_from_response({})  # an empty reading says nothing about the cache
                    else:
                        read = rng.choice((0, clc.WARM_CACHE_TOKENS - 1, clc.WARM_CACHE_TOKENS, 40_000))
                        write = rng.choice((0, 0, clc.WARM_CACHE_TOKENS - 1, clc.WARM_CACHE_TOKENS))
                        engine.update_from_response(
                            {"prompt_tokens": rng.choice(grid), "cache_read_tokens": read, "cache_write_tokens": write})
                        last = (clock.now, max(read, write))
                elif action < 0.7:
                    clock.now += rng.choice((0.0, 1.0, 299.999, 300.0, 300.001, 900.0))
                if last is None:
                    expected_phase = "unknown"
                elif last[1] == 0 or clock.now - last[0] >= clc.WARM_CACHE_TTL_SECONDS:
                    expected_phase = "cold"
                else:
                    expected_phase = "warm" if last[1] >= clc.WARM_CACHE_TOKENS else "lukewarm"
                with self.subTest(seed=seed, step=step):
                    seen_phases.add(expected_phase)
                    self.assertEqual(engine.cache_phase(), expected_phase)
                    trigger = first_trigger[expected_phase]
                    self.assertEqual(
                        [engine.should_compress_info(tokens)[0] for tokens in grid],
                        [tokens >= trigger for tokens in grid],
                    )
                    tokens = rng.choice(grid)
                    deferral = expected_phase == "warm" and THRESHOLD <= tokens < CEILING
                    before = engine.status()["warm_deferrals"]
                    recorded = sum(r["event"] == "warm_deferral" for r in clc.read_compaction_history(history))
                    self.assertEqual(engine.should_compress(tokens), tokens >= trigger)
                    first = sum(r["event"] == "warm_deferral" for r in clc.read_compaction_history(history))
                    engine.should_compress(tokens)  # Hermes re-checks the same prompt in one turn
                    self.assertEqual(engine.status()["warm_deferrals"] - before, 2 if deferral else 0)
                    after = sum(r["event"] == "warm_deferral" for r in clc.read_compaction_history(history))
                    self.assertIn(first - recorded, (0, 1) if deferral else (0,))
                    self.assertEqual(after, first, "a same-turn re-check records no second deferral")
                    deferral_records += first - recorded
        self.assertEqual(seen_phases, set(first_trigger))
        self.assertGreater(deferral_records, 0)

    def test_compress_keeps_pairing_and_protected_messages_and_tombstones_only_scored_middle_text(self) -> None:
        tombstoned = untouched_cold = 0
        for seed in range(40):
            rng = random.Random(1_000 + seed)
            messages, eligible = _synthetic_transcript(rng, rng.randint(0, 24))
            mode = ("drop_all", "keep_all", "mixed")[seed % 3]
            verdict = {"drop_all": lambda _b: DROP, "keep_all": lambda _b: KEEP,
                       "mixed": lambda b: _mixed_verdict(b["char_count"])}[mode]
            client = ScoringClient(verdict)
            clock = Clock()
            engine, _ = self.make_engine(client, clock)
            for _ in range(3):  # 24 middle messages need at most two capped batches
                engine.on_turn_complete(messages)
            with self.subTest(seed=seed, mode=mode):
                self.assertTrue(all(size <= clc.MAX_BLOCKS_PER_BATCH for size in client.batches))
                self.assertEqual(sum(client.batches), len(eligible), "every eligible block scored exactly once")
                self.assertEqual(engine.status()["jev_calls"], len(client.batches))

                warm = (seed // 4) % 2 == 0
                engine.update_from_response({"prompt_tokens": 60_000, "cache_read_tokens": 40_000 if warm else 0})
                tokens = (66_000, THRESHOLD, CEILING, CONTEXT)[seed % 4]
                snapshot = copy.deepcopy(messages)
                with patch.object(engine, "_summarize", return_value=None) as summarize:
                    out = engine.compress(messages, current_tokens=tokens)
                    if tokens < THRESHOLD:
                        summarize.assert_not_called()
                self.assertEqual(messages, snapshot, "the input transcript is never mutated")

                if mode == "drop_all":
                    expected = set(eligible)
                elif mode == "keep_all":
                    expected = set()
                else:
                    expected = {i for i in eligible if _mixed_verdict(len(messages[i]["content"])) == DROP}
                changed = {i for i, (a, b) in enumerate(zip(messages, out)) if a != b}
                self.assertEqual(len(out), len(messages))
                self.assertEqual(changed, expected)
                for before, after in zip(messages, out):
                    self.assertEqual(before["role"], after["role"])
                    self.assertEqual(before.get("tool_call_id"), after.get("tool_call_id"))
                    self.assertEqual(before.get("tool_calls"), after.get("tool_calls"))
                for index in changed:
                    self.assertTrue(out[index]["content"].startswith(clc.TOMBSTONE_PREFIX))
                    self.assertLess(len(out[index]["content"]), len(messages[index]["content"]))
                pending: set[str] = set()
                for item in out:
                    for call in item.get("tool_calls") or ():
                        pending.add(call["id"])
                    if item["role"] == "tool":
                        self.assertIn(item["tool_call_id"], pending, "a tool result follows its call")
                tombstoned += len(changed)

                if not changed and tokens < THRESHOLD and not warm:
                    self.assertIs(out, messages, "a cold pass with nothing to reclaim is a no-op")
                    untouched_cold += 1
                again = engine.compress(copy.deepcopy(out), current_tokens=tokens)
                self.assertEqual(again, out, "a second pass adds no tombstones")
                batches = len(client.batches)
                engine.on_turn_complete(out)
                self.assertEqual(len(client.batches), batches, "tombstones are never rescored")
        self.assertGreater(tombstoned, 0)
        self.assertGreater(untouched_cold, 0)


def _catalog(prefix: str, named: tuple[tuple[str, str], ...]) -> tuple[dict[str, str], ...]:
    return tuple({"name": n, "description": d} for n, d in named) + tuple(
        {"name": f"{prefix}-helper-{i:02d}", "description": f"Synthetic {prefix} fixture {i}"} for i in range(30))


CATALOG_A = _catalog("alpha", (
    ("docker-management", "Manage Docker containers, images, and compose stacks"),
    ("docker-networking", "Inspect Docker bridge networks and container ports"),
    ("docker-logs", "Stream Docker container logs"),
))
CATALOG_B = _catalog("beta", (
    ("postgres-queries", "Write and tune PostgreSQL SQL queries"),
    ("postgres-backup", "Back up PostgreSQL databases with pg_dump"),
    ("sql-reporting", "Build SQL reporting tables"),
))
SESSIONS = {
    "sa": (CATALOG_A, "rebuild the docker compose stack and inspect docker containers"),
    "sb": (CATALOG_B, "tune the postgresql sql queries for the reporting tables"),
    "sc": (CATALOG_A, "restart docker containers and check the compose stack"),
}
_TAG_RE = re.compile(r"\bztag\d+\b")
RETIRE_BOUNDARIES = ("disabled_resolve", "disabled_post", "drop_stage", "egress_denied")


class StagingHarness:
    """Real stager plus a synthetic Jev client that reports what reached it, and when."""

    def __init__(self) -> None:
        self.enabled = True
        self.clock = Clock()
        self.queue = DeferredService()
        self.disabled_dispatches = 0
        self.stage_calls: dict[str, list[float]] = {}  # tag -> clock times of stage decisions
        self.offered: dict[str, set[str]] = {}  # tag -> skills offered in its stage decision
        self.before_client: Callable[[], None] | None = None
        self.before_reply: Callable[[], None] | None = None
        self.stager = pss.PredictiveSkillStager(
            self.factory, enabled=lambda: self.enabled, service=self.queue,
            cache=pss.SkillFacetCache(lambda: None), clock=self.clock,
        )

    def factory(self):
        if not self.enabled:
            self.disabled_dispatches += 1
        if self.before_client is not None:
            callback, self.before_client = self.before_client, None
            callback()
        return self

    def decide(self, state, questions, **_kwargs):
        if not self.enabled:
            self.disabled_dispatches += 1
        if "next_skill" not in questions:
            return {"answers": {qid: {"noul": 0.0} for qid in questions}}
        tag = _TAG_RE.search(state["turn_summary"]).group(0)
        self.stage_calls.setdefault(tag, []).append(self.clock.now)
        self.offered[tag] = {row["name"] for row in state["skills"]}
        picked = next(name for name in questions["next_skill"]["criteria"] if name != pss.NONE_CHOICE)
        answers = dict.fromkeys(questions, {"noul": 0.92})
        answers["next_skill"] = {"choice": picked, "confidence": 0.9}
        if self.before_reply is not None:
            callback, self.before_reply = self.before_reply, None
            callback()
        return {"answers": answers}

    def close(self) -> None:
        pass

    def resolve(self, session, tag, *, allowed=True, identified=True, catalog_from=None):
        catalog, text = SESSIONS[catalog_from or session]
        turn_id = tag if identified else None
        result = self.stager.resolve_for_turn(
            session, f"{text} {tag}", catalog, turn_id=turn_id, egress_allowed=allowed,
        )
        return result, self.stager.last_resolution(session, turn_id=turn_id)["reason"]

    def post(self, session, tag, *, identified=True, catalog_from=None):
        _, text = SESSIONS[catalog_from or session]
        self.stager.post_llm_call(
            session_id=session, user_message=f"{text} {tag}", turn_id=tag if identified else None,
        )


class StagingStateProperties(HermesHomeTestCase):
    def setUp(self) -> None:
        super().setUp()
        egress_redaction._reset_for_tests(lambda text: text, loaded=True)
        self.addCleanup(egress_redaction._reset_for_tests)

    def make_harness(self) -> StagingHarness:
        harness = StagingHarness()
        self.addCleanup(harness.stager.close)
        return harness

    def test_stage_availability_isolation_and_consent_over_seeded_interleavings(self) -> None:
        seen = dict.fromkeys(("consumed", "preloaded", "stale", "no_stage", "late_job", "disabled", "denied",
                              "job_while_off"), 0)
        for seed in range(60):
            rng = random.Random(5_000 + seed)
            h = self.make_harness()
            latest: dict[str, str] = {}  # newest eligible tag per session
            submitted: dict[Callable[[], None], tuple[str, str]] = {}
            for step in range(40):
                session = rng.choice(tuple(SESSIONS))
                catalog, text = SESSIONS[session]
                action = rng.random()
                with self.subTest(seed=seed, step=step):
                    if action < 0.3:  # turn T+1 starts
                        tag = f"ztag{step}"
                        egress = rng.random() < 0.85
                        (mode, skill, pool), reason = h.resolve(session, tag, allowed=egress)
                        previous = latest.pop(session, None)
                        if not h.enabled:
                            self.assertEqual((mode, reason), ("fallback", "disabled"))
                            seen["disabled"] += 1
                            continue
                        if not egress:
                            self.assertEqual((mode, reason), ("fallback", "egress_denied"))
                            seen["denied"] += 1
                            continue
                        latest[session] = tag
                        calls = h.stage_calls.get(previous, [])
                        if not calls:
                            self.assertEqual(reason, "no_stage")
                            seen["no_stage"] += 1
                        elif h.clock.now - calls[-1] > pss.STAGE_TTL_SECONDS:
                            self.assertEqual(reason, "stale_stage")
                            seen["stale"] += 1
                        else:
                            self.assertNotIn(reason, {"no_stage", "stale_stage", "disabled", "egress_denied"})
                            seen["consumed"] += 1
                            seen["preloaded"] += mode != "fallback"
                        names = {item["name"] for item in catalog}
                        if skill is not None:
                            self.assertIn(skill, names)
                        for item in pool or ():
                            self.assertIn(item["name"], names, "a narrowed pool stays in its own session")
                    elif action < 0.55:  # turn T ends
                        tag = latest.get(session)
                        if tag is None:
                            continue
                        turn_id = tag if rng.random() < 0.85 else f"{tag}x"
                        before = len(h.queue.jobs)
                        h.stager.post_llm_call(session_id=session, user_message=f"{text} {tag}", turn_id=turn_id)
                        if not h.enabled:
                            latest.pop(session)
                        for _, job in h.queue.jobs[before:]:
                            self.assertTrue(h.enabled and turn_id == tag)
                            submitted[job] = (session, tag)
                    elif action < 0.8:  # held background jobs start in a random order
                        for _ in range(rng.randint(0, len(h.queue.jobs))):
                            _, job = h.queue.jobs.pop(rng.randrange(len(h.queue.jobs)))
                            source = submitted.pop(job, None)
                            if source is None:
                                job()
                                continue
                            origin, tag = source
                            late = latest.get(origin) != tag
                            seen["late_job"] += late
                            seen["job_while_off"] += not h.enabled
                            before = len(h.stage_calls.get(tag, ()))
                            job()
                            after = len(h.stage_calls.get(tag, ()))
                            self.assertEqual(after - before, int(h.enabled and not late))
                            if after:
                                names = {item["name"] for item in SESSIONS[origin][0]}
                                self.assertTrue(h.offered[tag])
                                self.assertLessEqual(h.offered[tag], names)
                    elif action < 0.9:
                        h.clock.now += rng.choice((0.0, 5.0, 300.0, 599.999, 600.0, 600.001))
                    else:
                        h.enabled = not h.enabled
                    self.assertEqual(h.disabled_dispatches, 0, "no client or decision while consent is off")
                    self.assertTrue(all(len(times) == 1 for times in h.stage_calls.values()),
                                    "one stage decision per turn at most")
        for branch, count in seen.items():
            self.assertGreater(count, 0, f"branch {branch} never exercised")

    @staticmethod
    def retire(h: StagingHarness, boundary: str) -> None:
        if boundary in {"disabled_resolve", "egress_denied"}:
            h.enabled = boundary == "egress_denied"
            h.resolve("sa", "ztag90", allowed=not h.enabled, identified=False)
        elif boundary == "disabled_post":
            h.enabled = False
            h.post("sa", "ztag90", identified=False)
        else:
            h.stager.clear_turn("sa", drop_stage=True)
        h.enabled = True

    def test_revocation_discards_published_stages_only_in_the_affected_session(self) -> None:
        for boundary in (*RETIRE_BOUNDARIES, "keep_stage"):
            with self.subTest(boundary=boundary):
                h = self.make_harness()
                for session, tag in (("sa", "ztag1"), ("sb", "ztag2")):
                    h.resolve(session, tag)
                    h.post(session, tag)
                h.queue.run_all()
                if boundary == "keep_stage":
                    h.stager.clear_turn("sa")  # enabled light-turn or explicit override
                    self.assertIn(h.resolve("sa", "ztag3")[0][0], {"zero_rtt", "shortlist"})
                else:
                    self.retire(h, boundary)
                    self.assertEqual(h.resolve("sa", "ztag3"), (("fallback", None, None), "no_stage"))
                self.assertIn(h.resolve("sb", "ztag4")[0][0], {"zero_rtt", "shortlist"})

    def test_revocation_discards_an_unused_permit_even_without_turn_ids(self) -> None:
        for boundary in RETIRE_BOUNDARIES:
            with self.subTest(boundary=boundary):
                h = self.make_harness()
                h.resolve("sa", "ztag1", identified=False)
                self.retire(h, boundary)
                h.post("sa", "ztag2", identified=False)
                h.queue.run_all()
                self.assertEqual(h.stager.status()["stage_jobs"], 0)
                self.assertEqual(h.stage_calls, {})

    def test_queued_work_cannot_dispatch_after_revocation_or_session_eviction(self) -> None:
        for boundary in (*RETIRE_BOUNDARIES, "eviction"):
            for newer_turn in (False, True):
                with self.subTest(boundary=boundary, newer_turn=newer_turn):
                    h = self.make_harness()
                    h.resolve("sa", "ztag1")
                    h.post("sa", "ztag1")
                    self.assertEqual(h.stager.status()["stage_jobs"], 1)
                    if boundary == "eviction":
                        for index in range(pss.MAX_SESSIONS):
                            h.stager.resolve_for_turn(f"extra{index}", "", (), egress_allowed=True)
                    else:
                        self.retire(h, boundary)
                    if newer_turn:
                        h.resolve("sa", "ztag2")
                    h.queue.run_all()
                    self.assertEqual(h.stage_calls, {})
                    self.assertEqual(h.resolve("sa", "ztag3")[1], "no_stage")

    def test_deletion_during_ranking_cannot_return_a_staged_hit(self) -> None:
        h = self.make_harness()
        h.resolve("sa", "ztag1")
        h.post("sa", "ztag1")
        h.queue.run_all()
        catalog, text = SESSIONS["sa"]
        rank = pss._rank_candidates

        def retire(*args):
            h.stager._retired_sessions.update(frozenset({"sa"}))
            return rank(*args)

        with patch.object(pss, "_rank_candidates", side_effect=retire) as ranking:
            hit = h.stager.resolve_for_turn("sa", text, catalog, turn_id="ztag2", egress_allowed=True)
        ranking.assert_called_once()
        self.assertEqual(hit, ("fallback", None, None))
        self.assertIsNone(h.stager.last_resolution("sa", turn_id="ztag2"))

    def test_deletion_marked_during_client_setup_prevents_dispatch_before_disposal(self) -> None:
        h = self.make_harness()
        h.resolve("sa", "ztag1")
        h.resolve("sb", "ztag2")
        h.queue.run_all()
        h.post("sa", "ztag1")
        h.post("sb", "ztag2")
        # The host hook marks all deleted IDs before invoking the first disposer.
        # Simulate client setup finishing while an earlier disposer is still busy.
        h.before_client = lambda: h.stager._retired_sessions.update(frozenset({"sa"}))
        h.queue.run_all()
        self.assertIsNone(h.before_client)
        self.assertEqual(h.stager.status()["jev_errors"], 0)
        self.assertEqual(set(h.stage_calls), {"ztag2"})

    def test_revocation_during_client_setup_prevents_dispatch_after_reenable(self) -> None:
        h = self.make_harness()
        h.resolve("sa", "ztag1")
        h.queue.run_all()  # complete the facet fingerprints before the stage job
        h.post("sa", "ztag1")
        h.before_client = lambda: self.retire(h, "disabled_resolve")
        h.queue.run_all()
        self.assertIsNone(h.before_client, "the stage job reached client setup")
        self.assertEqual(h.stager.status()["jev_errors"], 0)
        self.assertEqual(h.stage_calls, {})

    def test_a_reply_already_inside_the_client_cannot_publish_after_the_turn_is_retired(self) -> None:
        for boundary in (*RETIRE_BOUNDARIES, "newer_turn", "revoked_then_newer_turn"):
            with self.subTest(boundary=boundary):
                h = self.make_harness()
                h.resolve("sa", "ztag1")
                h.post("sa", "ztag1")

                has_replacement = boundary in {"newer_turn", "revoked_then_newer_turn"}

                def before_reply(h=h, boundary=boundary, has_replacement=has_replacement):
                    if boundary == "revoked_then_newer_turn":
                        self.retire(h, "disabled_resolve")
                    elif boundary != "newer_turn":
                        self.retire(h, boundary)
                    if has_replacement:
                        h.resolve("sa", "ztag2", catalog_from="sb")
                        h.post("sa", "ztag2", catalog_from="sb")
                        h.queue.run_all()

                h.before_reply = before_reply
                h.queue.run_all()
                self.assertIn("ztag1", h.stage_calls, "the old request reached the client")
                self.assertEqual(h.stager.status()["jev_errors"], 0)
                if has_replacement:
                    self.assertIn("ztag2", h.stage_calls)
                    self.assertIn(h.resolve("sa", "ztag3", catalog_from="sb")[0][0], {"zero_rtt", "shortlist"})
                else:
                    self.assertEqual(h.resolve("sa", "ztag3"), (("fallback", None, None), "no_stage"))

    def test_stage_ttl_and_single_consumption_at_the_exact_boundary(self) -> None:
        for age, expired in ((599.999, False), (600.0, False), (600.001, True)):
            with self.subTest(age=age):
                h = self.make_harness()
                h.resolve("sa", "ztag1")
                h.post("sa", "ztag1")
                h.queue.run_all()
                h.clock.now += age
                (mode, _, _), reason = h.resolve("sa", "ztag2")
                if expired:
                    self.assertEqual((mode, reason), ("fallback", "stale_stage"))
                else:
                    self.assertIn(mode, {"zero_rtt", "shortlist"})
                self.assertEqual(h.resolve("sa", "ztag3")[1], "no_stage")


if __name__ == "__main__":
    unittest.main()
