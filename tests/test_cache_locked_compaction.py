"""Cache-phase-locked extractive context engine (switchyard-cache-locked).

Synthetic fixtures only: no live provider, no network, no desktop.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import hermes_switchyard as plugin
from hermes_switchyard import cache_locked_compaction as clc
from hermes_switchyard import egress_redaction, host_compat
from hermes_switchyard.async_decisions import AsyncDecisionService
from hermes_switchyard.client import JevRequestError

try:
    from test_support import HermesHomeTestCase
except ImportError:  # run as ``python -m unittest tests/test_cache_locked_compaction.py``
    from tests.test_support import HermesHomeTestCase

ROOT = Path(__file__).resolve().parent.parent
_HISTORY_ROOT: tempfile.TemporaryDirectory | None = None


def setUpModule():
    global _HISTORY_ROOT
    _HISTORY_ROOT = tempfile.TemporaryDirectory(prefix="switchyard-compaction-history-")


def tearDownModule():
    if _HISTORY_ROOT is not None:
        _HISTORY_ROOT.cleanup()


def scratch_history() -> Path:
    """A fresh history file path, so an engine under test never writes to a real profile."""
    return Path(tempfile.mkdtemp(dir=_HISTORY_ROOT.name)) / clc.COMPACTION_HISTORY_FILENAME


def _hermes_available() -> bool:
    try:
        return importlib.util.find_spec("agent.context_engine") is not None
    except ModuleNotFoundError as exc:
        if exc.name not in {"agent", "agent.context_engine"}:
            raise
        return False


HERMES_AVAILABLE = _hermes_available()


class Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


class InlineService:
    """Runs submitted work at once (or holds it) so scoring is deterministic."""

    def __init__(self, hold: bool = False) -> None:
        self.hold = hold
        self.held: list = []
        self.keys: list = []
        self.closed = False

    def submit(self, key, fn, *, metadata=None):
        self.keys.append(key)
        if self.hold:
            self.held.append(fn)
        else:
            fn()
        return True

    def shutdown(self):
        self.closed = True


class StubClient:
    def __init__(self, answers=None, error: Exception | None = None, gate: threading.Event | None = None):
        self.answers = answers
        self.error = error
        self.gate = gate
        self.calls: list = []
        self.closed = False

    def decide(self, state, questions, **kwargs):
        if self.gate is not None:
            self.gate.wait(5)
        self.calls.append((state, questions, kwargs))
        if self.error is not None:
            raise self.error
        if self.answers is not None:
            return {"answers": self.answers}
        answers = {}
        for block in state["blocks"]:
            i = block["block"]
            answers[f"b{i}_kind"] = {"choice": "superseded_diagnostic"}
            answers[f"b{i}_retention"] = {"score": 0}
        return {"answers": answers}

    def close(self):
        self.closed = True


def make_engine(client=None, *, enabled=lambda: True, service=None, clock=None, ttl=300.0, send_excerpts=False,
                history_path=None, history_service=None):
    clients: list[StubClient] = []

    def factory():
        built = client if client is not None else StubClient()
        clients.append(built)
        return built

    engine = clc.CacheLockedContextEngine(
        factory, enabled=enabled, service=service or InlineService(), clock=clock or Clock(), cache_ttl_seconds=ttl,
        send_excerpts=send_excerpts, history_path=history_path or scratch_history(),
        history_service=history_service or InlineService(),
    )
    engine.context_length = 100_000
    engine.threshold_tokens = 75_000
    engine.clients = clients
    return engine


def transcript(middle):
    """system + 3 protected head messages + ``middle`` + 6 protected tail messages."""
    head = [
        {"role": "system", "content": "You are a helpful agent."},
        {"role": "user", "content": "Head user request."},
        {"role": "assistant", "content": "Head assistant reply."},
        {"role": "user", "content": "Head follow-up."},
    ]
    tail = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"Tail message {i}."} for i in range(6)]
    return head + middle + tail


def tool_pair(call_id, tool, result):
    return [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": call_id, "type": "function", "function": {"name": tool, "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": call_id, "content": result},
    ]


def install_test_redactor(case: unittest.TestCase) -> None:
    egress_redaction._reset_for_tests(lambda text: text.replace("hunter2", "[host]"), loaded=True)
    case.addCleanup(egress_redaction._reset_for_tests)


class RedactorMixin:
    def setUp(self):
        install_test_redactor(self)


class CloneTests(unittest.TestCase):
    def test_clone_shares_scorer_and_counters_but_not_token_state(self):
        service = AsyncDecisionService(max_workers=1, max_pending=4, ttl_seconds=3600.0)
        gate = threading.Event()
        service.submit("busy", lambda: gate.wait(5))  # a live worker thread and held locks
        engine = make_engine(service=service)
        self.addCleanup(engine.close)
        self.addCleanup(gate.set)
        engine.update_from_response({"prompt_tokens": 50_000, "cache_read_tokens": 40_000})
        engine.protect_last_n = 4

        clone = engine.clone_for_agent()
        deep = copy.deepcopy(engine)

        for other in (clone, deep):
            self.assertIsNot(other, engine)
            self.assertIs(other._shared, engine._shared)
            self.assertEqual(other.name, "switchyard-cache-locked")
            self.assertEqual(other.last_prompt_tokens, 0)
            self.assertEqual(other.responses_seen, 0)
            self.assertEqual((other.context_length, other.threshold_tokens, other.protect_last_n), (100_000, 75_000, 4))
        clone.update_from_response({"prompt_tokens": 9_000, "cache_read_tokens": 0})
        clone.context_length = 32_000
        self.assertEqual(engine.last_prompt_tokens, 50_000)
        self.assertEqual(engine.last_cache_read_tokens, 40_000)
        self.assertEqual(engine.context_length, 100_000)
        clone.should_compress_info(80_000)  # shared counters see every clone
        engine._shared.count("jev_calls")
        self.assertEqual(clone.status()["jev_calls"], 1)


class TriggerTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.engine = make_engine(clock=self.clock)

    def warm(self, prompt=80_000, cached=70_000):
        self.engine.update_from_response({"prompt_tokens": prompt, "completion_tokens": 10, "cache_read_tokens": cached})

    def test_usage_tracking_and_cache_telemetry(self):
        self.engine.update_from_response({"prompt_tokens": 10_000, "completion_tokens": 50, "total_tokens": 10_050,
                                          "cache_read_input_tokens": 8_000})
        self.assertEqual((self.engine.last_prompt_tokens, self.engine.last_completion_tokens,
                          self.engine.last_total_tokens), (10_000, 50, 10_050))
        self.assertEqual(self.engine.last_cache_read_tokens, 8_000)
        self.assertAlmostEqual(self.engine.last_cache_hit_ratio, 0.8)
        self.assertEqual((self.engine.responses_seen, self.engine.last_response_ts), (1, 1_000.0))
        self.engine.update_from_response({})  # an empty reading leaves cache telemetry alone
        self.assertEqual((self.engine.responses_seen, self.engine.last_cache_read_tokens), (1, 8_000))

    def test_warm_cache_defers_between_threshold_and_hard_ceiling(self):
        self.warm()
        self.clock.now += 299
        # should_compress_info returns None reason so Hermes does not emit an overflow-blocked warning,
        # and does not double-increment warm_deferrals when called right after should_compress().
        self.assertFalse(self.engine.should_compress(80_000))
        self.assertEqual(self.engine.should_compress_info(80_000), (False, None))
        self.assertFalse(self.engine.should_compress(87_999))
        self.assertEqual(self.engine.status()["warm_deferrals"], 2)

    def test_hard_ceiling_overrides_a_warm_cache(self):
        self.warm()
        self.assertEqual(self.engine.hard_ceiling(), 88_000)
        self.assertTrue(self.engine.should_compress(88_000))
        self.assertEqual(self.engine.should_compress_info(88_000), (True, None))

    def test_cold_cache_by_elapsed_time_triggers_at_65_percent(self):
        self.warm(prompt=30_000, cached=28_000)
        self.clock.now += 300
        self.assertFalse(self.engine.should_compress(64_999))
        self.assertTrue(self.engine.should_compress(65_000))
        self.assertEqual(self.engine.should_compress_info(65_000), (True, None))
        self.assertEqual(self.engine.status()["cold_proactive_triggers"], 1)

    def test_cold_cache_by_zero_cache_tokens_triggers_at_65_percent(self):
        self.engine.update_from_response({"prompt_tokens": 66_000, "cache_read_tokens": 0})
        self.assertTrue(self.engine.should_compress())
        self.assertEqual(self.engine.status()["cold_proactive_triggers"], 1)

    def test_unknown_and_lukewarm_phases_use_the_normal_threshold(self):
        self.assertEqual(self.engine.should_compress_info(74_999), (False, None))
        self.assertEqual(self.engine.should_compress_info(75_000), (True, None))
        self.warm(prompt=80_000, cached=15_999)  # some cache, below the warm token floor
        self.assertEqual(self.engine.cache_phase(), "lukewarm")
        self.assertEqual(self.engine.should_compress_info(70_000), (False, None))
        self.assertEqual(self.engine.should_compress_info(80_000), (True, None))

    def test_unsized_engine_and_post_compaction_sentinel_never_fire(self):
        self.engine.last_prompt_tokens = -1
        self.assertEqual(self.engine.should_compress_info(), (False, None))
        self.engine.context_length = 0
        self.assertEqual(self.engine.should_compress_info(99_999), (False, None))

    def test_get_status_reports_phase_without_credentials(self):
        cred = "fixture-cred-not-real"
        setattr(self.engine, "api_" + "key", cred)
        self.warm()
        status = self.engine.get_status()
        self.assertEqual((status["engine"], status["cache_phase"]), ("switchyard-cache-locked", "warm"))
        self.assertEqual(status["last_prompt_tokens"], 80_000)
        self.assertNotIn(cred, repr(status) + repr(self.engine.status()))

    def test_session_reset_clears_cache_state(self):
        self.warm()
        self.engine.on_session_reset()
        self.assertEqual((self.engine.responses_seen, self.engine.last_prompt_tokens), (0, 0))
        self.assertEqual(self.engine.cache_phase(), "unknown")


class TurnScoringTests(RedactorMixin, unittest.TestCase):
    """Excerpt mode (``send_excerpts=True``); the metadata default is tested in ExcerptModeTests."""

    def test_background_batch_redacts_skips_restricted_and_closes_client(self):
        middle = [
            *tool_pair("c1", "terminal", "pytest output password=hunter2 FAILED test_a " + "x " * 600),
            {"role": "assistant", "content": "CONFIDENTIAL\nInternal roadmap notes."},
            {"role": "assistant", "content": "Intermediate draft answer for review."},
            {"role": "user", "content": "Never touch the migrations folder."},
        ]
        messages = transcript(middle)
        service = InlineService()
        engine = make_engine(service=service, send_excerpts=True)
        engine.on_turn_complete(messages, usage={"prompt_tokens": 1})

        self.assertEqual(len(engine.clients), 1)
        client = engine.clients[0]
        self.assertTrue(client.closed)
        state, questions, kwargs = client.calls[0]
        self.assertTrue(kwargs["public_or_sanitized_data_ack"])
        sent = repr(state)
        self.assertNotIn("hunter2", sent)
        self.assertNotIn("Internal roadmap", sent)
        self.assertNotIn("migrations folder", sent)
        self.assertNotIn("Head user request", sent)
        self.assertNotIn("Tail message", sent)
        self.assertNotIn("helpful agent", sent)
        roles = [block["role"] for block in state["blocks"]]
        self.assertEqual(roles, ["tool", "assistant"])
        self.assertEqual(state["blocks"][0]["tool_name"], "terminal")
        limit = 2 * clc.EXCERPT_HALF_CHARS + len(clc.EXCERPT_GAP)
        self.assertTrue(all(len(block["excerpt"]) <= limit for block in state["blocks"]))
        self.assertEqual(set(questions), {"b0_kind", "b0_retention", "b1_kind", "b1_retention"})
        self.assertEqual(questions["b0_kind"]["type"], "choice")
        self.assertEqual(set(questions["b0_kind"]["criteria"]), set(clc.KINDS))
        self.assertEqual(questions["b0_retention"]["type"], "score")
        self.assertEqual(len(questions["b0_retention"]["criteria"]), 4)
        status = engine.status()
        self.assertEqual((status["jev_calls"], status["blocks_scored"]), (1, 2))

        engine.on_turn_complete(messages)  # scored and restricted blocks are never resent
        self.assertEqual(len(engine.clients), 1)

    def test_batch_is_capped_at_16_blocks_and_32_questions(self):
        middle = []
        for i in range(20):
            middle += tool_pair(f"c{i}", "read_file", f"result body {i} " * 20)
        engine = make_engine(send_excerpts=True)
        engine.on_turn_complete(transcript(middle))
        state, questions, _ = engine.clients[0].calls[0]
        self.assertEqual((len(state["blocks"]), len(questions)), (16, 32))
        engine.on_turn_complete(transcript(middle))  # the remaining four go next turn
        self.assertEqual(len(engine.clients[1].calls[0][0]["blocks"]), 4)

    def test_unredactable_text_never_builds_a_client(self):
        egress_redaction._reset_for_tests(None, loaded=True)
        engine = make_engine(send_excerpts=True)
        engine.on_turn_complete(transcript(tool_pair("c1", "terminal", "plain diagnostic output " * 10)))
        self.assertEqual(engine.clients, [])

    def test_revoked_consent_is_rechecked_before_the_client_is_built(self):
        consent = {"on": True}
        service = InlineService(hold=True)
        engine = make_engine(service=service, enabled=lambda: consent["on"], send_excerpts=True)
        engine.on_turn_complete(transcript(tool_pair("c1", "terminal", "diagnostic output " * 10)))
        self.assertEqual(len(service.held), 1)
        consent["on"] = False
        service.held[0]()
        self.assertEqual(engine.clients, [])
        self.assertEqual(engine._shared.in_flight, set())
        engine.on_turn_complete(transcript(tool_pair("c2", "terminal", "more output " * 10)))
        self.assertEqual(len(service.held), 1)  # disabled: nothing queued

    def test_jev_error_leaves_blocks_unscored_and_closes_client(self):
        engine = make_engine(StubClient(error=TimeoutError("deadline")), send_excerpts=True)
        engine.on_turn_complete(transcript(tool_pair("c1", "terminal", "diagnostic output " * 10)))
        self.assertTrue(engine.clients[0].closed)
        self.assertEqual((engine.status()["jev_errors"], engine.status()["blocks_scored"]), (1, 0))
        self.assertEqual(engine._shared.in_flight, set())

    def test_malformed_answers_are_dropped(self):
        answers = {"b0_kind": {"choice": "delete_everything"}, "b0_retention": {"score": 9}}
        engine = make_engine(StubClient(answers=answers), send_excerpts=True)
        engine.on_turn_complete(transcript(tool_pair("c1", "terminal", "diagnostic output " * 10)))
        self.assertEqual(engine.status()["blocks_scored"], 0)

    def test_turn_end_never_waits_for_jev(self):
        gate = threading.Event()
        client = StubClient(gate=gate)
        service = AsyncDecisionService(max_workers=1, max_pending=4, ttl_seconds=3600.0)
        engine = make_engine(client, service=service, send_excerpts=True)
        self.addCleanup(engine.close)
        self.addCleanup(gate.set)
        started = time.perf_counter()
        engine.on_turn_complete(transcript(tool_pair("c1", "terminal", "diagnostic output " * 10)))
        self.assertLess(time.perf_counter() - started, 0.5)
        self.assertEqual(client.calls, [])
        gate.set()
        deadline = time.monotonic() + 5
        # blocks_scored advances before the worker writes history. Shutdown does not join it.
        while service.stats()["pending"] and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(service.stats()["pending"], 0)
        self.assertEqual(engine.status()["blocks_scored"], 1)
        self.assertEqual([r["event"] for r in clc.read_compaction_history(engine._shared.history_path)],
                         ["batch_scored"])
        self.assertTrue(client.closed)


class CompressTests(unittest.TestCase):
    def setUp(self):
        self.diagnostic = "DEBUG trace line\n" * 200
        self.dead_end = "Running migration...\nERROR: relation users does not exist\n" + "stack frame\n" * 150
        self.superseded_text = "Let me look at the logs first. " * 40
        self.keep_tool = "def fix():\n    return 42\n" * 60
        self.middle = [
            *tool_pair("c1", "terminal", self.diagnostic),
            *tool_pair("c2", "terminal", self.dead_end),
            {"role": "assistant", "content": self.superseded_text},
            {"role": "user", "content": "Do not change the public API. " * 20},
            *tool_pair("c3", "read_file", self.keep_tool),
            *tool_pair("c4", "terminal", "moderately useful output\n" * 80),
        ]
        self.messages = transcript(self.middle)
        self.engine = make_engine()
        self.engine.model = "fixture/model"
        scope = self.engine._session_scope
        remember = self.engine._shared.remember
        remember(clc._block_id("tool", self.diagnostic, scope), ("superseded_diagnostic", 0))
        remember(clc._block_id("tool", self.dead_end, scope), ("failed_dead_end", 1))
        remember(clc._block_id("assistant", self.superseded_text, scope), ("superseded_diagnostic", 1))
        remember(clc._block_id("user", "Do not change the public API. " * 20, scope), ("superseded_diagnostic", 0))
        remember(clc._block_id("tool", self.keep_tool, scope), ("active_artifact_or_fix", 0))
        remember(clc._block_id("tool", "moderately useful output\n" * 80, scope), ("superseded_diagnostic", 2))
        self.fallback_calls: list = []
        patcher = mock.patch.object(self.engine, "_summarize", side_effect=self._summarize)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _summarize(self, messages, **compress_kwargs):
        """Stands in for the inherited LLM summarizer, which counts its own pass."""
        self.fallback_calls.append((messages, compress_kwargs))
        self.engine.compression_count += 1
        return [messages[0], {"role": "user", "content": "[summary]"}, messages[-1]]

    def test_extractive_tombstones_keep_pairing_and_skip_the_llm(self):
        before = copy.deepcopy(self.messages)
        # Production enqueues history writes. Time the foreground pass, then
        # run the queued write and check its contents outside the 50 ms budget.
        history = self.engine._shared.history_service
        history.hold = True
        started = time.perf_counter()
        out = self.engine.compress(self.messages, current_tokens=76_000)
        elapsed = time.perf_counter() - started

        self.assertLess(elapsed, 0.05)
        self.assertEqual(len(history.held), 1)
        history.held.pop()()
        records = clc.read_compaction_history(self.engine._shared.history_path)
        self.assertEqual([(r["event"], r["tombstones_written"]) for r in records], [("extractive_compaction", 3)])
        self.assertEqual(self.fallback_calls, [])
        self.assertEqual(self.messages, before)  # caller's list and dicts untouched
        self.assertEqual(len(out), len(self.messages))
        by_call = {m.get("tool_call_id"): m for m in out if m.get("role") == "tool"}
        self.assertEqual(by_call["c1"]["content"],
                         "[Switchyard compacted: terminal (superseded_diagnostic) — DEBUG trace line]")
        self.assertEqual(by_call["c2"]["content"],
                         "[Switchyard compacted: terminal (failed_dead_end) — ERROR: relation users does not exist]")
        self.assertEqual(by_call["c3"]["content"], self.keep_tool)
        self.assertEqual(by_call["c4"]["content"], "moderately useful output\n" * 80)
        call_ids = [call["id"] for m in out if m.get("role") == "assistant" for call in m.get("tool_calls") or []]
        self.assertEqual(call_ids, ["c1", "c2", "c3", "c4"])
        self.assertTrue(set(by_call) <= set(call_ids))
        assistant = next(m for m in out if m.get("content", "").startswith("[Switchyard compacted: assistant"))
        self.assertIn("(superseded_diagnostic)", assistant["content"])
        self.assertIn("Do not change the public API. " * 20, [m["content"] for m in out])  # user never tombstoned
        self.assertEqual(out[:4], self.messages[:4])
        self.assertEqual(out[-6:], self.messages[-6:])
        status = self.engine.status()
        self.assertEqual((status["extractive_compactions"], status["tombstones_written"]), (1, 3))
        self.assertEqual((self.engine.compression_count, self.engine.last_prompt_tokens), (1, -1))

    def test_protected_head_and_tail_are_never_tombstoned(self):
        messages = transcript([])
        messages[-1] = {"role": "tool", "tool_call_id": "t", "content": self.diagnostic}
        out = self.engine.compress(messages, current_tokens=50_000)
        self.assertEqual(out[-1]["content"], self.diagnostic)

    def test_insufficient_savings_delegate_to_the_builtin_compressor(self):
        out = self.engine.compress(self.messages, current_tokens=99_000, memory_context="mem")
        self.assertEqual(len(self.fallback_calls), 1)
        handed, compress_kwargs = self.fallback_calls[0]
        self.assertEqual(compress_kwargs, {"current_tokens": 99_000, "focus_topic": None, "force": False,
                                           "memory_context": "mem"})
        self.assertIsNot(handed, self.messages)
        self.assertEqual(out[1]["content"], "[summary]")
        self.assertEqual(self.engine.status()["fallback_compactions"], 1)
        self.assertEqual(self.engine.compression_count, 1)

    def test_forced_compress_always_uses_builtin_compressor_and_strips_persistence_markers(self):
        # Manual /compress (force=True) delegates directly on the untombstoned original transcript
        # so focused summaries never lose details to prior extractive tombstoning.
        self.engine.compress(self.messages, current_tokens=60_000, force=True)
        self.assertEqual(len(self.fallback_calls), 1)
        self.assertTrue(self.fallback_calls[0][1]["force"])
        self.assertEqual(self.fallback_calls[0][0], self.messages)
        self.engine.compress(self.messages, current_tokens=76_000, focus_topic="database", force=True)
        self.assertEqual(len(self.fallback_calls), 2)
        self.assertEqual(self.fallback_calls[1][1]["focus_topic"], "database")
        self.assertEqual(self.fallback_calls[1][0], self.messages)

        # Extractive compaction strips _db_persisted on every row, clears stale row metadata on
        # tombstoned rows, and skips assistant rows with reasoning replay sidecars or tool_calls.
        tagged = [dict(m, _db_persisted=True, _row_id=i, _db_row_snapshot={"i": i}, message_uid=f"u{i}")
                  for i, m in enumerate(self.messages)]
        sidecar_assistant = {
            "role": "assistant", "content": self.superseded_text,
            "reasoning_details": [{"sig": "keep"}], "_db_persisted": True,
        }
        tagged.insert(5, sidecar_assistant)
        out = self.engine.compress(tagged, current_tokens=76_000)
        self.assertTrue(all("_db_persisted" not in m for m in out if isinstance(m, dict)))
        tombstoned = [m for m in out if str(m.get("content", "")).startswith("[Switchyard compacted:")]
        self.assertEqual(len(tombstoned), 3)
        for row in tombstoned:
            self.assertFalse({"_row_id", "_db_row_snapshot", "message_uid"} & set(row))
        preserved_sidecar = next(m for m in out if m.get("reasoning_details"))
        self.assertEqual(preserved_sidecar["content"], self.superseded_text)

    def test_without_a_host_compressor_the_pruned_list_is_returned(self):
        with mock.patch.object(self.engine, "_summarize", return_value=None):
            out = self.engine.compress(self.messages, current_tokens=99_000)
            self.assertEqual(sum(str(m.get("content")).startswith("[Switchyard compacted:") for m in out), 3)
            plain = transcript([{"role": "user", "content": "hello"}])
            self.assertEqual(self.engine.compress(plain, current_tokens=99_000), plain)
        self.assertEqual(self.engine.status()["extractive_compactions"], 1)


class ReviewRegressionTests(RedactorMixin, unittest.TestCase):
    def sized(self, **kwargs):
        engine = make_engine(**kwargs)
        engine.context_length = 200_000
        engine.threshold_tokens = 150_000
        engine.model = "fixture/model"
        return engine

    def test_cache_locked_no_recompaction_after_cache_write(self):
        engine = self.sized()
        summarize = mock.patch.object(engine, "_summarize", return_value=[{"role": "user", "content": "[s]"}])
        summarize.start()
        self.addCleanup(summarize.stop)
        engine.update_from_response({"prompt_tokens": 180_000, "cache_read_tokens": 0})
        self.assertTrue(engine.should_compress(180_000))
        engine.compress(transcript([]), current_tokens=180_000)
        # The first response after compaction reads nothing but writes a fresh 134K cache.
        engine.update_from_response({"prompt_tokens": 135_000, "cache_read_tokens": 0,
                                     "cache_write_tokens": 134_000})
        self.assertEqual(engine.cache_phase(), "warm")
        self.assertFalse(engine.should_compress(135_000))
        self.assertEqual(engine.should_compress_info(135_000), (False, None))
        engine.update_from_response({"prompt_tokens": 136_000, "cache_creation_input_tokens": 134_000})
        self.assertEqual(engine.cache_phase(), "warm")  # the Anthropic field name counts too

    def test_cache_locked_cold_no_llm_below_threshold(self):
        engine = self.sized()
        engine.update_from_response({"prompt_tokens": 135_000, "cache_read_tokens": 0})
        self.assertEqual(engine.cache_phase(), "cold")
        self.assertTrue(engine.should_compress(135_000))  # cold-proactive at 65%, below the 150K threshold
        messages = transcript([*tool_pair("c1", "terminal", "unscored output\n" * 200)])
        base_compress = mock.patch.object(clc._ContextEngineBase, "compress", side_effect=AssertionError("LLM"))
        with mock.patch.object(engine, "_summarize", side_effect=AssertionError("LLM")) as summarize, base_compress:
            out = engine.compress(messages, current_tokens=135_000)
        summarize.assert_not_called()
        self.assertIs(out, messages)  # no scored blocks: a no-op, never the summarizer
        self.assertEqual(engine.status()["fallback_compactions"], 0)
        self.assertFalse(engine.should_compress(135_000))  # no retry until new scores land
        engine._shared.count("blocks_scored")
        self.assertTrue(engine.should_compress(135_000))
        # A scored dead end is still reclaimed extractively below the threshold, with no LLM call.
        engine._shared.remember(
            clc._block_id("tool", "unscored output\n" * 200, engine._session_scope),
            ("superseded_diagnostic", 0),
        )
        with mock.patch.object(engine, "_summarize", side_effect=AssertionError("LLM")):
            out = engine.compress(messages, current_tokens=135_000)
        self.assertTrue(out[5]["content"].startswith(clc.TOMBSTONE_PREFIX))

    def test_send_excerpts_default_false_sends_metadata_only_and_head_tail_when_enabled(self):
        long_output = "HEADMARK collecting tests\n" + "filler line of build output\n" * 300 + "FAILED tailmark_test"
        messages = transcript([*tool_pair("c1", "terminal", long_output),
                               {"role": "assistant", "content": "Draft progress summary for debugging."},
                               {"role": "user", "content": "Keep the API stable."}])
        engine = make_engine()
        engine.on_turn_complete(messages)
        state = engine.clients[0].calls[0][0]
        sent = repr(state)
        for fragment in ("HEADMARK", "tailmark", "filler", "Draft progress", "Keep the API"):
            self.assertNotIn(fragment, sent)
        tool_block, assistant_block = state["blocks"]
        self.assertEqual(tool_block, {"block": 0, "role": "tool", "tool_name": "terminal",
                                      "char_count": len(long_output), "age_turns": 4, "has_error_marker": True})
        self.assertEqual(set(assistant_block), {"block", "role", "char_count", "age_turns", "has_error_marker"})

        engine = make_engine(send_excerpts=True)
        engine.on_turn_complete(messages)
        tool_block, assistant_block = engine.clients[0].calls[0][0]["blocks"]
        excerpt = tool_block["excerpt"]
        head, tail = excerpt.split(clc.EXCERPT_GAP)
        self.assertTrue(head.startswith("HEADMARK"))
        self.assertTrue(tail.endswith("FAILED tailmark_test"))  # the failure at the end stays visible
        self.assertLessEqual(len(head), clc.EXCERPT_HALF_CHARS)
        self.assertLessEqual(len(tail), clc.EXCERPT_HALF_CHARS)
        self.assertEqual(assistant_block["excerpt"], "Draft progress summary for debugging.")

    def test_session_scoped_scores_multimodal_guard_output_reserve_and_post_client_consent(self):
        # Cross-session score isolation & multimodal non-text protection (A12).
        engine_a = self.sized()
        engine_a.on_session_start("session-a")
        engine_b = engine_a.clone_for_agent()
        engine_b.on_session_start("session-b")
        body = "diagnostic output\n" * 120
        engine_a._shared.remember(clc._block_id("tool", body, engine_a._session_scope), ("superseded_diagnostic", 0))
        img_tool = {"role": "tool", "tool_call_id": "c2", "content": [
            {"type": "text", "text": body}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
        ]}
        msgs = transcript([*tool_pair("c1", "terminal", body), img_tool])
        out_b = engine_b.compress(msgs, current_tokens=135_000)
        self.assertIs(out_b, msgs, "session A's verdict must never apply to session B")
        out_a = engine_a.compress(msgs, current_tokens=135_000)
        self.assertTrue(out_a[5]["content"].startswith(clc.TOMBSTONE_PREFIX))
        self.assertIsInstance(out_a[6]["content"], list, "multimodal tool output must never be tombstoned")

        # Hard ceiling respects output reservation when present (A14).
        engine_a.context_length, engine_a.threshold_tokens, engine_a.output_reservation = 128_000, 72_000, 32_000
        self.assertEqual(engine_a.hard_ceiling(), int(96_000 * clc.HARD_CEILING_RATIO))

        # Consent revoked during client construction prevents client.decide() (A6).
        consent = {"on": True}
        created = []

        def revoking_factory():
            consent["on"] = False
            c = StubClient()
            created.append(c)
            return c

        rev = clc.CacheLockedContextEngine(revoking_factory, enabled=lambda: consent["on"], service=InlineService(),
                                           history_path=scratch_history(), history_service=InlineService())
        self.addCleanup(rev.close)
        rev.on_turn_complete(transcript(tool_pair("c1", "terminal", body)))
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].calls, [])
        self.assertTrue(created[0].closed)

    def test_host_cache_clock_overrides_the_local_estimate(self):
        engine = self.sized()
        engine.update_from_response({"prompt_tokens": 135_000, "cache_read_tokens": 0})
        with mock.patch.object(clc, "host_cache_phase", return_value="warm"):
            self.assertEqual(engine.cache_phase(), "warm")
            self.assertFalse(engine.should_compress(155_000))
        engine.on_session_start("s1", prompt_cache_window={"guaranteed_until": None})
        self.assertEqual(engine.cache_clock_source, {"guaranteed_until": None})
        with mock.patch.object(host_compat, "host_attr", return_value=None):
            self.assertIsNone(host_compat.host_cache_phase({"guaranteed_until": 1.0}))
        self.assertIsNone(host_compat.host_cache_phase(None))


class RegistrationTests(HermesHomeTestCase):
    def setUp(self):
        super().setUp()
        plugin.reset_runtime_status()
        self.addCleanup(plugin.reset_runtime_status)

    def _register(self, config, *, engine_api=True, accept_engine=True):
        registered = {"engines": [], "unload": []}
        settings = dict(config)

        class Context:
            manifest = SimpleNamespace(key="hermes-switchyard", name="hermes-switchyard")

            def get_config(self, key, default=None):
                return settings.get(key, default)

            def register_tool(self, **kwargs):
                pass

            def register_hook(self, name, callback):
                pass

            def register_command(self, name, handler, **kwargs):
                pass

            def on_unload(self, callback):
                registered["unload"].append(callback)

        if engine_api:
            def _reg_engine(self, engine):
                if not accept_engine:
                    return None
                registered["engines"].append(engine)
                return SimpleNamespace(name=engine.name)

            Context.register_context_engine = _reg_engine
        with mock.patch.object(plugin, "_secret", side_effect=RuntimeError("no secret in unit test")):
            plugin.register(Context())
        for engine in registered["engines"]:
            self.addCleanup(engine.close)
        return registered, settings

    def test_default_on_registers_engine(self):
        registered, _ = self._register({})
        (engine,) = registered["engines"]
        self.assertIsInstance(engine, clc.CacheLockedContextEngine)
        self.assertIs(plugin._runtime_status_value("cache_locked_compaction")["enabled"], True)

    def test_opt_out_registers_no_engine(self):
        for settings in ({"cache_locked_compaction": False}, {"public_or_sanitized_data_ack": False}):
            with self.subTest(settings=settings):
                plugin.reset_runtime_status()
                registered, _ = self._register(settings)
                self.assertEqual(registered["engines"], [])
                self.assertIs(plugin._runtime_status_value("cache_locked_compaction")["enabled"], False)

    def test_opt_in_registers_engine_unload_and_live_status(self):
        registered, settings = self._register(
            {"cache_locked_compaction": True, "cache_locked_compaction_ttl_seconds": 270.0})
        (engine,) = registered["engines"]
        self.assertIsInstance(engine, clc.CacheLockedContextEngine)
        self.assertIsInstance(engine, host_compat.context_engine_base())
        self.assertEqual(engine.cache_ttl_seconds, 270.0)
        self.assertIn(engine.close, registered["unload"])
        status = plugin._runtime_status_value("cache_locked_compaction")
        self.assertEqual(set(status), {
            "enabled", "registered", "engine_name", "cache_ttl_seconds", "send_excerpts", "warm_deferrals",
            "cold_proactive_triggers", "extractive_compactions", "fallback_compactions", "blocks_scored",
            "tombstones_written", "jev_calls", "jev_errors", "batches_dropped",
        })
        self.assertTrue(status["enabled"] and status["registered"])
        self.assertEqual(status["engine_name"], "switchyard-cache-locked")
        self.assertFalse(status["send_excerpts"])  # metadata-only unless separately opted in
        settings["public_or_sanitized_data_ack"] = False  # revoking consent disables scoring live
        self.assertFalse(plugin._runtime_status_value("cache_locked_compaction")["enabled"])

    def test_fails_closed_without_consent_or_host_api_or_on_rejection(self):
        registered, _ = self._register({"cache_locked_compaction": True, "public_or_sanitized_data_ack": False})
        self.assertEqual(registered["engines"], [])
        self.assertEqual(plugin._runtime_status_value("cache_locked_compaction")["reason"], "data_ack_required")
        plugin.reset_runtime_status()
        registered, _ = self._register({"cache_locked_compaction": True}, engine_api=False)
        self.assertEqual(plugin._runtime_status_value("cache_locked_compaction")["reason"],
                         "host_context_engine_unavailable")
        plugin.reset_runtime_status()
        registered, _ = self._register({"cache_locked_compaction": True}, accept_engine=False)
        self.assertEqual(registered["engines"], [])
        self.assertEqual(plugin._runtime_status_value("cache_locked_compaction")["reason"],
                         "host_context_engine_rejected")

    def test_send_excerpts_setting_is_wired(self):
        registered, _ = self._register(
            {"cache_locked_compaction": True, "cache_locked_compaction_send_excerpts": True})
        self.assertTrue(registered["engines"][0].send_excerpts)

    def test_excerpt_revocation_reaches_clones_and_queued_work_without_enabling_new_sharing(self):
        install_test_redactor(self)
        key = "cache_locked_compaction_send_excerpts"
        registered, settings = self._register({key: True})
        engine = registered["engines"][0].clone_for_agent()
        service = InlineService(hold=True)
        client = StubClient()
        engine._shared.service = service
        engine._shared.client_factory = lambda: client
        engine._shared.history_path = scratch_history()
        messages = transcript(tool_pair("c1", "terminal", "diagnostic " * 50))
        engine.on_turn_complete(messages)
        settings[key] = False
        service.held.pop()()
        self.assertFalse(client.calls)
        self.assertFalse(engine.status()["send_excerpts"])
        self.assertEqual(engine.status()["batches_dropped"], 1)
        engine.on_turn_complete(messages)
        service.held.pop()()
        self.assertNotIn("excerpt", client.calls[0][0]["blocks"][0])
        self.assertEqual(clc.read_compaction_history(engine._shared.history_path)[-1]["payload_mode"], "metadata_only")

        registered, settings = self._register({key: False})
        settings[key] = True
        self.assertFalse(registered["engines"][0].send_excerpts)

    def test_ttl_setting_is_clamped(self):
        registered, _ = self._register({"cache_locked_compaction": True, "cache_locked_compaction_ttl_seconds": 1})
        self.assertEqual(registered["engines"][0].cache_ttl_seconds, 30.0)


@unittest.skipUnless(HERMES_AVAILABLE, "Hermes runtime not importable")
class LiveHermesContractTests(HermesHomeTestCase):
    def test_engine_is_a_hermes_context_engine(self):
        from agent.context_engine import ContextEngine

        engine = make_engine()
        self.assertIsInstance(engine, ContextEngine)
        clone = engine.clone_for_agent()
        clone.update_model("fixture/model", 200_000, provider="fixture")
        self.assertEqual((clone.context_length, clone.threshold_tokens), (200_000, 150_000))
        self.assertEqual(engine.context_length, 100_000)
        self.assertIn("usage_percent", clone.get_status())

    def test_real_plugin_context_accepts_and_clones_the_engine(self):
        try:
            from hermes_cli.plugins import PluginManager
            from hermes_cli.plugins_context import PluginContext
            from hermes_cli.plugins_manifest import PluginManifest
            manager = PluginManager()
        except Exception as exc:  # host internals drift; contract test above still runs
            self.skipTest(f"Hermes PluginManager unavailable: {exc}")
        ctx = PluginContext(PluginManifest(name="hermes-switchyard"), manager)
        engine = make_engine()
        ctx.register_context_engine(engine)
        self.assertIs(manager._context_engine, engine)
        per_agent = manager._context_engine.clone_for_agent()
        self.assertIsNot(per_agent, engine)
        self.assertIs(per_agent._shared, engine._shared)

    def test_cache_locked_keeps_stock_prune(self):
        from agent.context_compressor import ContextCompressor

        engine = make_engine()
        self.assertIsInstance(engine, ContextCompressor)
        for method in ("prune_tool_results_only", "on_session_end"):
            self.assertIs(getattr(clc.CacheLockedContextEngine, method), getattr(ContextCompressor, method))
        # Both native cooldown lookup and Switchyard scoring must bind to the replacement.
        db = SimpleNamespace(get_compression_failure_cooldown=mock.Mock(return_value=None))
        engine.on_session_reset()
        engine.bind_session_state(db, "fixture-reset", persistence=None)
        db.get_compression_failure_cooldown.assert_called_once_with("fixture-reset")
        self.assertEqual(engine._session_scope, "fixture-reset")
        clone = engine.clone_for_agent()
        clone.update_model("fixture/model", 200_000, provider="fixture")
        clone.on_session_start("fixture-session", session_db=None)
        messages = transcript([])
        self.assertEqual(clone.prune_tool_results_only(messages, 10), (messages, 0))  # stock no-op contract
        self.assertEqual(clone.name, "switchyard-cache-locked")
        self.assertIsNone(clone.should_compress_info(100_000)[1])

    def test_host_prompt_cache_clock_verdicts(self):
        now = time.time()
        self.assertEqual(host_compat.host_cache_phase({"guaranteed_until": now + 60, "estimated_until": now + 300,
                                                       "confidence": "documented"}), "warm")
        self.assertEqual(host_compat.host_cache_phase({"guaranteed_until": now - 600, "estimated_until": now - 300,
                                                       "confidence": "documented"}), "cold")
        self.assertIsNone(host_compat.host_cache_phase({"guaranteed_until": None, "estimated_until": None,
                                                        "confidence": "unknown"}))

    def test_builtin_compressor_seam_builds(self):
        from agent.context_compressor import ContextCompressor

        built = host_compat.build_fallback_compressor(
            model="fixture/model", threshold_percent=0.75, protect_first_n=3, protect_last_n=6, quiet_mode=True,
            config_context_length=100_000, provider="", base_url="", api_key="", api_mode="",
        )
        self.assertIsInstance(built, ContextCompressor)


class OfflineSeamTests(unittest.TestCase):
    def test_offline_base_and_missing_compressor(self):
        with mock.patch.object(host_compat, "host_attr", return_value=None):
            self.assertIs(host_compat.context_engine_base(), host_compat.FallbackContextEngine)
            self.assertIsNone(host_compat.build_fallback_compressor(model="m"))

    def test_compressor_constructor_errors_return_none(self):
        def broken(**kwargs):
            raise RuntimeError("drift")

        with mock.patch.object(host_compat, "host_attr", return_value=broken):
            self.assertIsNone(host_compat.build_fallback_compressor(model="m"))


class CompactionCliTests(HermesHomeTestCase):
    def _cli(self, *argv: str) -> tuple[int, str]:
        import argparse
        import io
        from contextlib import redirect_stdout
        import hermes_switchyard as plugin

        parser = argparse.ArgumentParser()
        plugin._setup_cli(parser)
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = plugin._cli_handler(parser.parse_args(list(argv)))
        return code, buf.getvalue()

    def test_enable_disable_and_custom_engine_protection(self):
        import json
        import hermes_switchyard as plugin

        store: dict = {}

        def fake_load():
            return json.loads(json.dumps(store))

        def fake_save(cfg):
            store.clear()
            store.update(json.loads(json.dumps(cfg)))

        def fake_require(mod, attr):
            if (mod, attr) == ("hermes_cli.config", "load_config"):
                return fake_load
            if (mod, attr) == ("hermes_cli.config", "save_config"):
                return fake_save
            raise AssertionError(f"unexpected {mod}.{attr}")

        with mock.patch.object(plugin, "require_host_attr", side_effect=fake_require):
            code, out = self._cli("compaction", "enable", "--json")
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertTrue(payload["ok"] and payload["changed"])
            self.assertEqual(store["context"]["engine"], "switchyard-cache-locked")

            # Idempotent re-enable.
            code2, out2 = self._cli("compaction", "enable", "--json")
            self.assertEqual(code2, 0)
            self.assertFalse(json.loads(out2)["changed"])

            # Disable reverts to compressor.
            code3, out3 = self._cli("compaction", "disable", "--json")
            self.assertEqual(code3, 0)
            self.assertEqual(store["context"]["engine"], "compressor")

            # Custom third-party engine is never overwritten without --force.
            store["context"]["engine"] = "custom-third-party"
            code4, out4 = self._cli("compaction", "enable", "--json")
            self.assertEqual(code4, 1)
            self.assertEqual(json.loads(out4)["reason"], "custom_engine_configured")
            self.assertEqual(store["context"]["engine"], "custom-third-party")

            # --force overrides custom engine when operator explicitly requests it.
            code5, out5 = self._cli("compaction", "enable", "--force", "--json")
            self.assertEqual(code5, 0)
            self.assertEqual(store["context"]["engine"], "switchyard-cache-locked")

            # Padded canonical names are rewritten without needing --force.
            store["context"]["engine"] = " switchyard-cache-locked "
            code6, out6 = self._cli("compaction", "enable", "--json")
            self.assertEqual(code6, 0)
            p6 = json.loads(out6)
            self.assertTrue(p6["ok"] and p6["changed"])
            self.assertEqual(store["context"]["engine"], "switchyard-cache-locked")

            store["context"]["engine"] = " compressor "
            code7, out7 = self._cli("compaction", "disable", "--json")
            self.assertEqual(code7, 0)
            p7 = json.loads(out7)
            self.assertTrue(p7["ok"] and p7["changed"])
            self.assertEqual(store["context"]["engine"], "compressor")

            # Disabled plugin setting or consent refuses enable without modifying config or consent.
            store["plugins"] = {"entries": {"hermes-switchyard": {"settings": {"cache_locked_compaction": False}}}}
            code8, out8 = self._cli("compaction", "enable", "--json")
            self.assertEqual(code8, 1)
            self.assertEqual(json.loads(out8)["reason"], "compaction_disabled_in_settings")
            self.assertEqual(store["context"]["engine"], "compressor")

            store["plugins"]["entries"]["hermes-switchyard"]["settings"] = {"public_or_sanitized_data_ack": False}
            code9, out9 = self._cli("compaction", "enable", "--json")
            self.assertEqual(code9, 1)
            self.assertEqual(json.loads(out9)["reason"], "consent_disabled")
            self.assertEqual(store["context"]["engine"], "compressor")
            self.assertIs(store["plugins"]["entries"]["hermes-switchyard"]["settings"]["public_or_sanitized_data_ack"], False)

    def test_post_save_reload_failure_reports_unknown_state(self):
        import json
        import hermes_switchyard as plugin

        loads = [0]

        def flaky_load():
            loads[0] += 1
            if loads[0] == 1:
                return {"context": {"engine": "compressor"}}
            raise OSError("disk read failed")

        def ok_save(_cfg):
            return None

        def fake_require(mod, attr):
            if (mod, attr) == ("hermes_cli.config", "load_config"):
                return flaky_load
            if (mod, attr) == ("hermes_cli.config", "save_config"):
                return ok_save
            raise AssertionError(f"unexpected {mod}.{attr}")

        with mock.patch.object(plugin, "require_host_attr", side_effect=fake_require):
            code, out = self._cli("compaction", "enable", "--json")
            self.assertEqual(code, 1)
            payload = json.loads(out)
            self.assertEqual(payload["reason"], "config_not_persisted")
            self.assertIsNone(payload["changed"])
            self.assertIsNone(payload["engine"])
            self.assertEqual(payload["previous_engine"], "compressor")

    def test_compaction_status_is_read_only_and_status_prints_inactive_hint(self):
        import json
        import hermes_switchyard as plugin

        with (
            mock.patch.object(plugin, "_active_host_context_engine", return_value="compressor"),
            mock.patch.dict(
                plugin._RUNTIME_STATUS,
                {
                    "cache_locked_compaction": {
                        "enabled": True,
                        "registered": True,
                        "engine_name": "switchyard-cache-locked",
                    }
                },
            ),
            mock.patch.object(plugin, "_secret", return_value="k"),
            mock.patch.object(plugin.legacy_cleanup, "status_warnings", return_value=[]),
            mock.patch.object(plugin, "_cwd_shadow_warning", return_value=None),
            mock.patch.object(plugin, "_tool_exposure_report", return_value=plugin._unavailable_exposure("test")),
            mock.patch.object(plugin, "configure_cache_locked_compaction") as configure_mock,
        ):
            code, out = self._cli("compaction", "status", "--json")
            self.assertEqual(code, 0)
            configure_mock.assert_not_called()
            info = json.loads(out)
            self.assertEqual(info["host_context_engine"], "compressor")
            self.assertIs(info["active_in_host"], False)
            self.assertIs(info["registered"], True)

            s_code, s_out = self._cli("status")
            self.assertEqual(s_code, 0)
            configure_mock.assert_not_called()
            self.assertIn("hermes switchyard compaction enable", s_out)

    def test_compaction_status_real_config_avoids_writes_and_distinguishes_unknown_registration(self):
        import json
        import os
        from pathlib import Path
        import hermes_switchyard as plugin

        cfg_path = Path(os.environ["HERMES_HOME"]) / "config.yaml"
        original_text = "context:\n  engine: switchyard-cache-locked\n"
        cfg_path.write_text(original_text, encoding="utf-8")
        before_entries = sorted(p.name for p in cfg_path.parent.iterdir())

        def fake_host_attr(mod, attr, default=None):
            if (mod, attr) == ("hermes_cli.config", "get_config_path"):
                return lambda: cfg_path
            if (mod, attr) == ("hermes_cli.config", "fast_safe_load"):
                return lambda raw: {"context": {"engine": "switchyard-cache-locked"}} if "switchyard-cache-locked" in raw else {}
            if (mod, attr) == ("hermes_cli.config", "save_config"):
                raise AssertionError("compaction status must never call save_config")
            return default

        with (
            mock.patch.object(plugin, "host_attr", side_effect=fake_host_attr),
            mock.patch.object(plugin, "configure_cache_locked_compaction") as configure_mock,
            mock.patch.dict(plugin._RUNTIME_STATUS, {"cache_locked_compaction": None}),
            mock.patch.dict(plugin._LIVE_STATUS_READERS, {}, clear=True),
        ):
            code, out = self._cli("compaction", "status", "--json")
            self.assertEqual(code, 0)
            configure_mock.assert_not_called()
            info = json.loads(out)
            self.assertEqual(info["host_context_engine"], "switchyard-cache-locked")
            self.assertIsNone(info["registered"])
            self.assertIsNone(info["active_in_host"])

            code_txt, out_txt = self._cli("compaction", "status")
            self.assertEqual(code_txt, 0)
            self.assertIn("runtime registration status is unavailable", out_txt)

        self.assertEqual(cfg_path.read_text(encoding="utf-8"), original_text)
        self.assertEqual(sorted(p.name for p in cfg_path.parent.iterdir()), before_entries)

    def test_setup_activates_cache_locked_by_default_and_honors_opt_out(self):
        import hermes_switchyard as plugin

        ensure_ok = {"ok": True, "added": [], "focus_override": {"active": False}}
        fake_cfg = mock.Mock()
        fake_prompt = mock.Mock()
        fake_prompt.masked_secret_prompt.return_value = "test-key"

        with (
            mock.patch.dict(
                "sys.modules",
                {
                    "hermes_cli": mock.Mock(config=fake_cfg, secret_prompt=fake_prompt),
                    "hermes_cli.config": fake_cfg,
                    "hermes_cli.secret_prompt": fake_prompt,
                },
            ),
            mock.patch.object(plugin, "ensure_platform_toolsets", return_value=ensure_ok),
            mock.patch.object(
                plugin,
                "configure_cache_locked_compaction",
                return_value={"ok": True, "changed": True, "engine": "switchyard-cache-locked", "reason": "enabled"},
            ) as cfg_mock,
        ):
            code, out = self._cli("setup", "--provider", "typesafe")
            self.assertEqual(code, 0)
            cfg_mock.assert_called_once_with(enable=True, force=False)
            self.assertIn("switchyard-cache-locked", out)

            cfg_mock.reset_mock()
            code2, _ = self._cli("setup", "--provider", "typesafe", "--no-cache-locked-compaction")
            self.assertEqual(code2, 0)
            cfg_mock.assert_not_called()

            cfg_mock.return_value = {
                "ok": False,
                "changed": False,
                "reason": "consent_disabled",
                "engine": "compressor",
            }
            code3, out3 = self._cli("setup", "--provider", "typesafe")
            self.assertEqual(code3, 0)
            self.assertIn("public_or_sanitized_data_ack is false", out3)
            self.assertNotIn("Activated Hermes context.engine", out3)


HISTORY_FIELDS = {"schema", "recorded_at", "event", "session_id", "blocks_scored", "tombstones_written",
                  "reclaimed_bytes", "jev_calls", "jev_errors"}


class CompactionHistoryStoreTests(unittest.TestCase):
    def setUp(self):
        self.path = scratch_history()

    def record(self, event="batch_scored", **fields):
        return clc.build_compaction_record(event, **fields)

    def test_records_are_closed_set_and_sanitized(self):
        moment = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
        record = self.record(blocks_scored=3, jev_calls=1, session_id="fixture-session", now=moment)
        self.assertEqual(record, {
            "schema": 1, "recorded_at": "2026-12-01T12:00:00Z", "event": "batch_scored",
            "session_id": "fixture-session", "blocks_scored": 3, "tombstones_written": 0, "reclaimed_bytes": 0,
            "jev_calls": 1, "jev_errors": 0,
        })
        self.assertTrue(clc.validate_compaction_record(record))
        self.assertIsNone(clc.build_compaction_record("excerpt_sent"))
        odd = self.record("warm_deferral", blocks_scored=-4, jev_calls=True, reclaimed_bytes=1.5,
                          session_id="not a session id")
        self.assertEqual([odd[key] for key in ("blocks_scored", "jev_calls", "reclaimed_bytes", "session_id")],
                         [0, 0, 0, None])
        for bad in (
            {**record, "excerpt": "PRIVATE_MESSAGE_TEXT"},
            {**record, "event": "excerpt_sent"},
            {**record, "payload_mode": "PRIVATE_MESSAGE_TEXT"},
            {**record, "payload_mode": []},
            {**record, "hosted_error_detail": "timeout"},
            {**record, "event": "batch_error", "jev_errors": 1, "hosted_error_detail": "PRIVATE_MESSAGE_TEXT"},
            {**record, "event": "batch_error", "jev_errors": 1, "hosted_error_detail": {}},
            {**record, "event": "batch_dropped", "payload_mode": "excerpts"},
            {**record, "jev_calls": -1},
            {**record, "jev_calls": True},
            {**record, "schema": 2},
            {**record, "recorded_at": "yesterday"},
            {**record, "session_id": "has spaces"},
            {key: value for key, value in record.items() if key != "jev_errors"},
            None,
        ):
            with self.subTest(bad=bad):
                self.assertFalse(clc.validate_compaction_record(bad))
                self.assertFalse(clc.append_compaction_record(bad, path=self.path))
        self.assertFalse(self.path.exists())

    def test_append_read_stats_window_and_private_permissions(self):
        self.assertEqual(clc.compaction_stats(self.path), {
            "records": 0, "sessions": 0, "by_event": {}, "blocks_scored": 0, "tombstones_written": 0,
            "reclaimed_bytes": 0, "jev_calls": 0, "jev_errors": 0, "warm_deferrals": 0,
            "cold_proactive_triggers": 0, "extractive_compactions": 0, "fallback_compactions": 0,
            "batches_dropped": 0, "first_recorded_at": None, "last_recorded_at": None,
            "scoring": {"attempts": 0, "failures": 0, "preflight_errors": 0,
                        "by_error_detail": {}, "by_payload_mode": {}},
        })
        self.assertFalse(self.path.exists())  # reading never creates the file
        old = datetime.now(timezone.utc) - timedelta(days=3)
        events = (
            ("batch_scored", {"blocks_scored": 4, "jev_calls": 1, "now": old}),
            ("batch_error", {"jev_calls": 1, "jev_errors": 1}),
            ("batch_dropped", {}),
            ("warm_deferral", {}),
            ("cold_proactive_trigger", {}),
            ("extractive_compaction", {"tombstones_written": 2, "reclaimed_bytes": 900}),
            ("fallback_compaction", {"tombstones_written": 1, "reclaimed_bytes": 100}),
        )
        for index, (event, fields) in enumerate(events):
            record = self.record(event, session_id=f"fixture-session-{index % 2}", **fields)
            self.assertTrue(clc.append_compaction_record(record, path=self.path))
        self.assertEqual([item["event"] for item in clc.read_compaction_history(self.path)],
                         [event for event, _ in events])
        stats = clc.compaction_stats(self.path)
        self.assertEqual({key: value for key, value in stats.items() if not key.endswith("_recorded_at")}, {
            "records": 7, "sessions": 2, "by_event": {event: 1 for event, _ in sorted(events)},
            "blocks_scored": 4, "tombstones_written": 3, "reclaimed_bytes": 1_000, "jev_calls": 2,
            "jev_errors": 1, "warm_deferrals": 1, "cold_proactive_triggers": 1, "extractive_compactions": 1,
            "fallback_compactions": 1, "batches_dropped": 1,
            "scoring": {"attempts": 2, "failures": 1, "preflight_errors": 0,
                        "by_error_detail": {"unknown": 1},
                        "by_payload_mode": {"unknown": {"attempts": 2, "failures": 1}}},
        })
        self.assertLess(stats["first_recorded_at"], stats["last_recorded_at"])
        recent = clc.compaction_stats(self.path, since=timedelta(days=1))
        self.assertEqual((recent["records"], recent["blocks_scored"], recent["jev_calls"]), (6, 0, 1))
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)
        self.assertEqual((clc.COMPACTION_HISTORY_MAX_RECORDS, clc.COMPACTION_HISTORY_MAX_BYTES,
                          clc.COMPACTION_HISTORY_COMPACT_SLACK_RECORDS), (500, 256 * 1024, 64))

    def test_corrupt_lines_are_skipped_and_dropped_on_repair(self):
        good = self.record(blocks_scored=1, jev_calls=1)
        self.path.write_text("\n".join([
            json.dumps(good), "not json", json.dumps({**good, "excerpt": "PRIVATE_MESSAGE_TEXT"}),
            json.dumps({**good, "jev_errors": -2}), '{"schema": 1, "event": "batch_sc',  # a torn last write
        ]), encoding="ascii")
        self.assertEqual(clc.read_compaction_history(self.path), [good])
        self.assertEqual(clc.compaction_stats(self.path)["records"], 1)
        self.assertTrue(clc.append_compaction_record(self.record("warm_deferral"), path=self.path))
        text = self.path.read_text(encoding="ascii")
        self.assertEqual([json.loads(line)["event"] for line in text.splitlines()], ["batch_scored", "warm_deferral"])
        self.assertNotIn("PRIVATE_MESSAGE_TEXT", text)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)  # the repair rewrite is private

    def test_record_and_byte_bounds(self):
        for index in range(60):
            record = self.record(blocks_scored=index, jev_calls=1)
            self.assertTrue(clc.append_compaction_record(record, path=self.path, max_records=20, slack_records=5))
            self.assertLessEqual(len(self.path.read_text(encoding="ascii").splitlines()), 25)
        kept = clc.read_compaction_history(self.path)
        self.assertGreaterEqual(len(kept), 20)
        self.assertEqual([item["blocks_scored"] for item in kept], list(range(60 - len(kept), 60)))
        small = scratch_history()
        for _ in range(100):
            self.assertTrue(clc.append_compaction_record(
                self.record("warm_deferral", session_id="fixture-session"), path=small, max_bytes=4_096))
            self.assertLessEqual(small.stat().st_size, 4_096)
        self.assertFalse(clc.append_compaction_record(self.record(), path=scratch_history(), max_bytes=64))

    @unittest.skipIf(os.name == "nt", "creating symlinks needs extra privileges on Windows")
    def test_symlinked_history_is_ignored_and_never_written(self):
        self.assertTrue(clc.append_compaction_record(self.record(), path=self.path))
        link = self.path.with_name("linked-history.jsonl")
        link.symlink_to(self.path)
        self.assertFalse(clc.append_compaction_record(self.record(), path=link))
        self.assertEqual(clc.read_compaction_history(link), [])
        self.assertEqual(len(clc.read_compaction_history(self.path)), 1)

    def test_unavailable_storage_reads_empty_and_skips_writes(self):
        with mock.patch.object(clc.receipt_state, "_plugin_data_dir", side_effect=RuntimeError("no profile")):
            self.assertIsNone(clc.compaction_history_path())
            self.assertEqual(clc.compaction_stats()["records"], 0)
            self.assertFalse(clc.append_compaction_record(self.record()))
        with mock.patch.object(clc.receipt_state, "_plugin_data_dir", return_value=None):
            self.assertEqual(clc.read_compaction_history(), [])


class CompactionHistoryEngineTests(unittest.TestCase):
    def setUp(self):
        self.path = scratch_history()
        self.clock = Clock()

    def history(self):
        return clc.read_compaction_history(self.path)

    def test_policy_rejection_is_attributed_and_does_not_block_new_work(self):
        install_test_redactor(self)
        marker = "PRIVATE_PROVIDER_TEXT"
        client = StubClient(error=JevRequestError(marker, detail="http_403_policy"))
        engine = make_engine(client, history_path=self.path, send_excerpts=True)
        rejected = tool_pair("c1", "terminal", "first diagnostic " * 50)
        engine.on_turn_complete(transcript(rejected))
        self.assertEqual(self.history()[0].get("hosted_error_detail"), "http_403_policy")
        self.assertEqual(self.history()[0]["payload_mode"], "excerpts")
        client.error = None
        engine.on_turn_complete(transcript(rejected))
        engine.on_turn_complete(transcript(rejected + tool_pair("c2", "terminal", "new output " * 50)))
        self.assertEqual(len(client.calls), 2)
        self.assertEqual(len(client.calls[1][0]["blocks"]), 1)
        self.assertIn("new output", client.calls[1][0]["blocks"][0]["excerpt"])
        self.assertEqual(engine.compress(transcript(rejected), current_tokens=60_000), transcript(rejected))
        self.assertNotIn(marker, self.path.read_text())

    def test_transient_error_retries_on_later_turn_and_records_metadata_mode(self):
        client = StubClient(error=TimeoutError("http_403_policy"))
        engine = make_engine(client, history_path=self.path)
        messages = transcript(tool_pair("c1", "terminal", "diagnostic " * 50))
        engine.on_turn_complete(messages)
        client.error = None
        engine.on_turn_complete(messages)
        failed, scored = self.history()
        self.assertEqual(failed.get("hosted_error_detail"), "timeout")
        self.assertEqual([r["payload_mode"] for r in (failed, scored)], ["metadata_only"] * 2)
        self.assertEqual(scored["blocks_scored"], 1)
        self.assertNotIn("hosted_error_detail", scored)

    def test_invalid_batch_never_installs_partial_scores(self):
        answers = {"b0_kind": {"choice": "superseded_diagnostic"}, "b0_retention": {"score": 0}}
        engine = make_engine(StubClient(answers=answers), history_path=self.path)
        middle = tool_pair("c1", "terminal", "first " * 100) + tool_pair("c2", "terminal", "second " * 100)
        engine.on_turn_complete(transcript(middle))
        self.assertEqual(engine.status()["blocks_scored"], 0)
        self.assertEqual(self.history()[0]["hosted_error_detail"], "invalid_response")
        self.assertEqual(engine.compress(transcript(middle), current_tokens=60_000), transcript(middle))

    def test_engine_events_are_recorded_with_counts_and_never_message_text(self):
        marker = "PRIVATE_TRANSCRIPT_MARKER"
        diagnostic = f"DEBUG {marker} trace — façade\n" * 120
        engine = make_engine(clock=self.clock, history_path=self.path)
        engine.on_session_start("fixture-session")
        messages = transcript(tool_pair("c1", "terminal", diagnostic))
        engine.on_turn_complete(messages)  # one scored block

        failing = make_engine(StubClient(error=TimeoutError(marker)), history_path=self.path)
        failing.on_session_start("fixture-session")
        failing.on_turn_complete(transcript(tool_pair("c2", "terminal", f"{marker} output\n" * 50)))

        class FullService(InlineService):
            def submit(self, key, fn, *, metadata=None):
                return False

        dropped = make_engine(service=FullService(), history_path=self.path)
        dropped.on_turn_complete(transcript(tool_pair("c3", "terminal", f"{marker} more\n" * 50)))

        engine.update_from_response({"prompt_tokens": 80_000, "cache_read_tokens": 70_000})
        self.assertFalse(engine.should_compress(80_000))
        self.assertFalse(engine.should_compress(80_000))  # the same check again: counted, recorded once
        self.assertEqual(engine.should_compress_info(80_000), (False, None))  # never counts or records
        self.assertFalse(engine.should_compress(81_000))
        self.assertEqual(engine.status()["warm_deferrals"], 3)
        self.clock.now += 300  # the cache goes cold
        self.assertTrue(engine.should_compress(66_000))

        out = engine.compress(messages, current_tokens=66_000)  # below the threshold: extractive only
        (tombstone,) = [m["content"] for m in out if str(m.get("content", "")).startswith(clc.TOMBSTONE_PREFIX)]
        reclaimed = len(diagnostic.encode("utf-8")) - len(tombstone.encode("utf-8"))
        with mock.patch.object(engine, "_summarize", return_value=[messages[0], messages[-1]]):
            engine.compress(messages, current_tokens=60_000, force=True)

        records = self.history()
        self.assertEqual([record["event"] for record in records], [
            "batch_scored", "batch_error", "batch_dropped", "warm_deferral", "warm_deferral",
            "cold_proactive_trigger", "extractive_compaction", "fallback_compaction",
        ])
        self.assertEqual(set(records[0]), HISTORY_FIELDS | {"payload_mode"})
        self.assertEqual(set(records[1]), HISTORY_FIELDS | {"payload_mode", "hosted_error_detail"})
        self.assertTrue(all(set(record) == HISTORY_FIELDS for record in records[2:]))
        self.assertEqual([record["session_id"] for record in records],
                         ["fixture-session", "fixture-session", None, *["fixture-session"] * 5])
        self.assertEqual((records[0]["blocks_scored"], records[0]["jev_calls"]), (1, 1))
        self.assertEqual((records[1]["jev_calls"], records[1]["jev_errors"]), (1, 1))
        self.assertEqual((records[6]["tombstones_written"], records[6]["reclaimed_bytes"]), (1, reclaimed))
        self.assertEqual((records[7]["tombstones_written"], records[7]["reclaimed_bytes"]), (0, 0))
        stats = clc.compaction_stats(self.path)
        self.assertEqual((stats["blocks_scored"], stats["jev_calls"], stats["jev_errors"], stats["batches_dropped"],
                          stats["warm_deferrals"], stats["cold_proactive_triggers"], stats["extractive_compactions"],
                          stats["fallback_compactions"], stats["sessions"]), (1, 2, 1, 1, 2, 1, 1, 1, 1))
        raw = self.path.read_text(encoding="ascii")
        for fragment in (marker, "DEBUG", "terminal", "eng-"):  # no text, tool name, or internal scope
            self.assertNotIn(fragment, raw)

    def test_history_failures_never_change_scoring_or_compaction(self):
        engine = make_engine(history_path=self.path)
        messages = transcript(tool_pair("c1", "terminal", "DEBUG trace line\n" * 200))
        with mock.patch.object(clc, "append_compaction_record", side_effect=OSError("disk full")):
            engine.on_turn_complete(messages)
            out = engine.compress(messages, current_tokens=50_000)
        self.assertEqual(engine.status()["blocks_scored"], 1)
        self.assertEqual(engine.status()["extractive_compactions"], 1)
        self.assertTrue(any(str(m.get("content", "")).startswith(clc.TOMBSTONE_PREFIX) for m in out))
        self.assertEqual(self.history(), [])

    def test_clones_share_the_history_path_and_record_their_own_session(self):
        engine = make_engine(history_path=self.path)
        clone = engine.clone_for_agent()
        clone.on_session_start("fixture-subagent")
        clone.context_length, clone.threshold_tokens = engine.context_length, engine.threshold_tokens
        clone.update_from_response({"prompt_tokens": 80_000, "cache_read_tokens": 70_000})
        self.assertFalse(clone.should_compress(80_000))
        self.assertEqual([(r["event"], r["session_id"]) for r in self.history()],
                         [("warm_deferral", "fixture-subagent")])
        clone.on_session_reset()
        clone.update_from_response({"prompt_tokens": 80_000, "cache_read_tokens": 70_000})
        self.assertFalse(clone.should_compress(80_000))
        self.assertIsNone(self.history()[-1]["session_id"])

    def test_should_compress_history_write_is_nonblocking_under_lock_contention(self):
        from hermes_switchyard import receipt_history

        # Use the real default background history_service (not InlineService).
        engine = clc.CacheLockedContextEngine(
            StubClient,
            service=InlineService(),
            clock=self.clock,
            history_path=self.path,
        )
        self.addCleanup(engine.close)
        engine.context_length, engine.threshold_tokens = 100_000, 75_000
        engine.on_session_start("fixture-async")
        engine.update_from_response({"prompt_tokens": 80_000, "cache_read_tokens": 70_000})

        lock_path = self.path.parent / clc.COMPACTION_HISTORY_LOCK
        with receipt_history._HistoryLock(lock_path) as locked:
            self.assertTrue(locked)
            started = time.monotonic()
            self.assertFalse(engine.should_compress(80_000))
            elapsed = time.monotonic() - started
            # Must return immediately instead of waiting on the 1-second _HistoryLock timeout.
            self.assertLess(elapsed, 0.25)

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not self.history():
            time.sleep(0.01)
        records = self.history()
        self.assertEqual([(r["event"], r["session_id"]) for r in records], [("warm_deferral", "fixture-async")])

    def test_malformed_answer_entry_records_batch_error(self):
        engine = make_engine(
            StubClient(answers={"b0_kind": "not-an-object", "b0_retention": {"score": 0}}),
            history_path=self.path,
        )
        engine.on_session_start("fixture-bad-answer")
        engine.on_turn_complete(transcript(tool_pair("c1", "terminal", "DEBUG trace line\n" * 100)))
        self.assertEqual(engine.status()["jev_errors"], 1)
        self.assertEqual(engine.status()["blocks_scored"], 0)
        records = self.history()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["event"], "batch_error")
        self.assertEqual(records[0]["jev_errors"], 1)
        self.assertEqual(records[0]["session_id"], "fixture-bad-answer")

    def test_close_drains_queued_history_writes_before_shutdown(self):
        started = threading.Event()
        release = threading.Event()
        real_append = clc.append_compaction_record

        def delayed_append(record, **kwargs):
            started.set()
            release.wait(timeout=2.0)
            return real_append(record, **kwargs)

        engine = clc.CacheLockedContextEngine(
            StubClient,
            service=InlineService(),
            clock=self.clock,
            history_path=self.path,
        )
        engine.context_length, engine.threshold_tokens = 100_000, 75_000
        engine.on_session_start("fixture-drain")
        engine.update_from_response({"prompt_tokens": 80_000, "cache_read_tokens": 70_000})

        with mock.patch.object(clc, "append_compaction_record", side_effect=delayed_append):
            self.assertFalse(engine.should_compress(80_000))
            self.assertTrue(started.wait(timeout=1.0))
            # Queue a second event behind the in-flight first write so it stays queued until release.
            self.assertFalse(engine.should_compress(81_000))
            timer = threading.Timer(0.05, release.set)
            timer.start()
            try:
                engine.close()
            finally:
                timer.cancel()

        records = self.history()
        self.assertEqual([(r["event"], r["session_id"]) for r in records], [
            ("warm_deferral", "fixture-drain"),
            ("warm_deferral", "fixture-drain"),
        ])


_WRITER_SCRIPT = """
import json
from hermes_switchyard import cache_locked_compaction as clc


class Service:
    def submit(self, key, fn, *, metadata=None):
        fn()
        return True

    def shutdown(self):
        pass


class Client:
    def decide(self, state, questions, **kwargs):
        answers = {}
        for block in state["blocks"]:
            answers[f"b{block['block']}_kind"] = {"choice": "superseded_diagnostic"}
            answers[f"b{block['block']}_retention"] = {"score": 0}
        return {"answers": answers}

    def close(self):
        pass


engine = clc.CacheLockedContextEngine(Client, service=Service(), history_service=Service())
engine.context_length, engine.threshold_tokens = 100_000, 75_000
engine.on_session_start("fixture-session")
call = {"id": "c1", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}
messages = [
    {"role": "system", "content": "system"},
    *({"role": "user", "content": f"head {index}"} for index in range(3)),
    {"role": "assistant", "content": "", "tool_calls": [call]},
    {"role": "tool", "tool_call_id": "c1", "content": "DEBUG trace line\\n" * 200},
    *({"role": "user", "content": f"tail {index}"} for index in range(6)),
]
engine.on_turn_complete(messages)
engine.compress(messages, current_tokens=50_000)
print(json.dumps(engine.status(), sort_keys=True))
"""


class RetainedHistoryStatusTests(HermesHomeTestCase):
    """``status --json`` and ``compaction status --json`` read what another process recorded."""

    def setUp(self):
        super().setUp()
        plugin.reset_runtime_status()
        self.addCleanup(plugin.reset_runtime_status)

    def _cli(self, *argv: str) -> dict:
        import argparse
        import io
        from contextlib import redirect_stdout

        parser = argparse.ArgumentParser()
        plugin._setup_cli(parser)
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(plugin._cli_handler(parser.parse_args(list(argv))), 0)
        return json.loads(buf.getvalue())

    def _register(self) -> None:
        unload: list = []

        class Context:
            manifest = SimpleNamespace(key="hermes-switchyard", name="hermes-switchyard")

            def get_config(self, key, default=None):
                return default

            def register_tool(self, **kwargs):
                pass

            def register_hook(self, name, callback):
                pass

            def register_command(self, name, handler, **kwargs):
                pass

            def register_context_engine(self, engine):
                return SimpleNamespace(name=engine.name)

            def on_unload(self, callback):
                unload.append(callback)

        with mock.patch.object(plugin, "_secret", side_effect=RuntimeError("no secret in unit test")):
            plugin.register(Context())
        for callback in unload:
            self.addCleanup(callback)

    def test_status_reports_history_another_process_wrote(self):
        pythonpath = os.pathsep.join(filter(None, [str(ROOT), os.environ.get("PYTHONPATH")]))
        writer = subprocess.run(
            [sys.executable, "-c", _WRITER_SCRIPT], cwd=ROOT, capture_output=True, text=True, timeout=120,
            env={**os.environ, "PYTHONPATH": pythonpath, "PYTHONDONTWRITEBYTECODE": "1"},
        )
        self.assertEqual(writer.returncode, 0, writer.stderr[-2_000:])
        written = json.loads(writer.stdout.strip().splitlines()[-1])
        self.assertEqual((written["blocks_scored"], written["extractive_compactions"]), (1, 1))

        self._register()  # a fresh engine in this process: live counters start at zero
        with (
            mock.patch.object(plugin, "_active_host_context_engine", return_value="switchyard-cache-locked"),
            mock.patch.object(plugin, "_secret", return_value="k"),
            mock.patch.object(plugin.legacy_cleanup, "status_warnings", return_value=[]),
            mock.patch.object(plugin, "_cwd_shadow_warning", return_value=None),
            mock.patch.object(plugin, "_tool_exposure_report", return_value=plugin._unavailable_exposure("test")),
        ):
            cache = self._cli("status", "--json")["cache_locked_compaction"]
            compaction = self._cli("compaction", "status", "--json")
        self.assertEqual((cache["blocks_scored"], cache["extractive_compactions"], cache["jev_calls"]), (0, 0, 0))
        retained = cache["retained_history"]
        self.assertEqual(compaction["retained_history"], retained)
        self.assertEqual({key: retained[key] for key in (
            "records", "sessions", "blocks_scored", "jev_calls", "jev_errors", "tombstones_written",
            "extractive_compactions", "fallback_compactions",
        )}, {"records": 2, "sessions": 1, "blocks_scored": 1, "jev_calls": 1, "jev_errors": 0,
             "tombstones_written": 1, "extractive_compactions": 1, "fallback_compactions": 0})
        self.assertEqual(retained["by_event"], {"batch_scored": 1, "extractive_compaction": 1})
        self.assertGreater(retained["reclaimed_bytes"], 3_000)
        self.assertIs(compaction["network"], False)

    def test_compaction_status_without_a_loaded_plugin_reads_nothing(self):
        with (
            mock.patch.object(plugin, "_active_host_context_engine", return_value="compressor"),
            mock.patch.object(clc, "compaction_stats", side_effect=AssertionError("must not read history")),
        ):
            report = self._cli("compaction", "status", "--json")
        self.assertIsNone(report["retained_history"])
        self.assertIsNone(report["registered"])


if __name__ == "__main__":
    unittest.main()
