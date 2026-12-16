"""Offline and pinned-Hermes tests for provider-agnostic session disposal.

Verifies Switchyard's ``on_session_delete`` lifecycle cleanup across all
session-keyed runtime components, async decision cancellation, deferred effort
receipt flushing, late-work non-resurrection, soft-archive negative controls,
and pinned Hermes delete/prune/archive/profile/memory-provider paths without
touching provider memory, conversation storage, or retained local histories.
"""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import contextmanager, redirect_stdout
from contextvars import ContextVar
from io import StringIO
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
from types import SimpleNamespace
import unittest
from unittest import mock
import weakref

import hermes_switchyard
from hermes_switchyard import (
    automatic,
    cache_locked_compaction as clc,
    cohort_routing as cr,
    egress_redaction,
    output_pruning as op,
    predictive_projection as pp,
    predictive_skill_stager as pss,
    reasoning_effort_adapter as rea,
    receipt_history,
    receipt_state,
    source_prefetch,
    speculative_verification as sv,
    stuck_detection as sd,
)
from hermes_switchyard.activity_notice import ActivityNoticeTracker
from hermes_switchyard.async_decisions import AsyncDecisionService
from hermes_switchyard.session_disposal import (
    DeletedSessions,
    GENUINE_DELETE_REASONS,
    build_session_delete_hook,
    parse_session_delete_event,
    scope_matches_sessions,
)
from hermes_switchyard.two_stage_routing import TwoStageConfig

try:
    from test_support import HermesHomeTestCase
except ModuleNotFoundError:
    from tests.test_support import HermesHomeTestCase

ROOT = Path(__file__).resolve().parent.parent

DEFAULT_ON_OFF = {
    "activity_notice_enabled": False,
    "predictive_field_projection": False,
    "automatic_skill_recommendation": False,
    "predictive_skill_staging": False,
    "cache_locked_compaction": False,
}

STAGING_CATALOG = (
    {"name": "docker-management", "description": "Manage Docker containers and compose stacks."},
    {"name": "postgres-queries", "description": "Write and inspect PostgreSQL queries."},
) + tuple(
    {"name": f"synthetic-skill-{idx:02d}", "description": f"Synthetic skill entry {idx}."}
    for idx in range(40)
)


class _DeferredService:
    """In-memory queued job stand-in supporting ``cancel_where``."""

    def __init__(self) -> None:
        self.jobs: list[tuple[object, object]] = []
        self.closed = False

    def submit(self, key: object, fn: object, *, metadata: object = None) -> bool:
        if self.closed:
            return False
        self.jobs.append((key, fn))
        return True

    def cancel_where(self, predicate) -> int:
        kept = []
        cancelled = 0
        for key, fn in self.jobs:
            if predicate(key):
                cancelled += 1
            else:
                kept.append((key, fn))
        self.jobs = kept
        return cancelled

    def run_all(self) -> int:
        pending, self.jobs = self.jobs, []
        for _, fn in pending:
            fn()
        return len(pending)

    def shutdown(self) -> None:
        self.closed = True
        self.jobs.clear()


class _FakeHandle:
    def __init__(self) -> None:
        self.ok = True
        self.edits: list[str] = []

    def edit(self, text: str) -> dict[str, object]:
        self.edits.append(text)
        return {"ok": True, "delivered": True}


class _RecordingCtx:
    """Minimal PluginContext stub for register(ctx) wiring tests."""

    def __init__(self, config: dict[str, object] | None = None) -> None:
        self.config = dict(config or {})
        self.hooks: dict[str, list[object]] = {}
        self.middleware: dict[str, list[object]] = {}
        self.engines: list[object] = []
        self.delegation_providers: list[object] = []
        self.commands: dict[str, object] = {}
        self.unload_callbacks: list[object] = []
        self.emitted: list[tuple[object, ...]] = []
        self.posted: list[str] = []

    def get_config(self, key: str, default: object = None) -> object:
        return self.config.get(key, default)

    def register_hook(self, name: str, callback: object) -> None:
        self.hooks.setdefault(name, []).append(callback)

    def register_middleware(self, name: str, callback: object, **_kwargs: object) -> None:
        self.middleware.setdefault(name, []).append(callback)

    def register_tool(self, **_kwargs: object) -> None:
        pass

    def register_cli_command(self, *_args: object, **_kwargs: object) -> None:
        pass

    def register_command(self, name: str, handler: object, **_kwargs: object) -> None:
        self.commands[name] = handler

    def register_system_prompt_section(self, *_args: object, **_kwargs: object) -> None:
        pass

    def register_skill(self, *_args: object, **_kwargs: object) -> None:
        pass

    def register_auxiliary_task(self, *_args: object, **_kwargs: object) -> None:
        pass

    def register_context_engine(self, engine: object) -> bool:
        self.engines.append(engine)
        return True

    def register_delegation_provider(self, provider: object) -> None:
        self.delegation_providers.append(provider)

    def on_unload(self, callback: object) -> None:
        self.unload_callbacks.append(callback)

    def emit_to_session(self, *args: object, **_kwargs: object) -> dict[str, object]:
        self.emitted.append(args)
        return {"ok": True, "delivered": True}

    def post_message(self, text: str) -> _FakeHandle:
        self.posted.append(text)
        return _FakeHandle()


def _copy_switchyard_plugin(target_dir: Path) -> None:
    target_dir.mkdir(parents=True, exist_ok=True)
    for filename in ("plugin.yaml", "__init__.py", "after-install.md"):
        shutil.copy2(ROOT / filename, target_dir / filename)
    shutil.copytree(
        ROOT / "hermes_switchyard",
        target_dir / "hermes_switchyard",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )


def _require_hermes(case: unittest.TestCase) -> None:
    """Import pinned Hermes modules or skip cleanly unless required by CI."""
    host_modules = (
        "agent",
        "agent.memory_manager",
        "agent.memory_provider",
        "gateway",
        "gateway.session_prune",
        "hermes_cli",
        "hermes_cli.config",
        "hermes_cli.lifecycle",
        "hermes_cli.plugins",
        "hermes_cli.sessions_cmd",
        "hermes_cli.web_server_sessions",
        "hermes_constants",
        "persistence",
        "persistence_assembly",
        "persistence.authority.runtime",
        "persistence.conversation.messages",
        "persistence.conversation.sessions",
        "plugins",
        "plugins.memory",
        "session_retention",
        "tools",
        "tools.memory_tool",
        "tools.memory_tool_store",
    )
    for mod in host_modules:
        try:
            spec = importlib.util.find_spec(mod)
        except ModuleNotFoundError as exc:
            if exc.name not in set(host_modules):
                raise
            spec = None
        if spec is None:
            msg = f"Hermes host module {mod!r} is unavailable"
            if os.environ.get("SWITCHYARD_REQUIRE_HERMES") == "1":
                raise AssertionError(msg)
            case.skipTest(msg)



class SessionDisposalParserAndHookTests(unittest.TestCase):
    def test_genuine_delete_reasons_contract(self):
        self.assertEqual(
            GENUINE_DELETE_REASONS,
            frozenset({"delete", "empty_sweep", "prune", "profile_repair"}),
        )


    def test_parse_single_bulk_and_all_genuine_reasons(self):
        for reason in GENUINE_DELETE_REASONS:
            for ids in (None, ["parent", "delegate"]):
                with self.subTest(reason=reason, ids=ids):
                    fields = {} if ids is None else {"deleted_ids": ids}
                    self.assertEqual(
                        parse_session_delete_event(
                            session_id="parent", reason=reason, profile="alpha",
                            registered_profile="alpha", **fields,
                        ),
                        frozenset(ids or ["parent"]),
                    )

    def test_parse_ignores_soft_archive_and_malformed_events(self):
        event = {"session_id": "session", "profile": "alpha", "reason": "delete", "registered_profile": "alpha"}
        cases = [
            {"reason": "archive"}, {"reason": "ghost_prune"}, {"reason": None}, {"reason": []},
            {"deleted_ids": []}, {"deleted_ids": None}, {"deleted_ids": "session"}, {"deleted_ids": [False]},
            {"deleted_ids": ["sibling"]}, {"deleted_ids": ["session", "_default"]},
            {"session_id": None, "deleted_ids": ["session"]},
            {"profile": "beta"}, {"profile": None}, {"registered_profile": None},
            {"profile": None, "registered_profile": None},
        ] + [{"session_id": value} for value in (None, "", " padded ", "_default", "bad\x00id", 123)]
        for fields in cases:
            with self.subTest(fields=fields):
                self.assertFalse(parse_session_delete_event(**(event | fields)))
        del event["profile"]
        self.assertFalse(parse_session_delete_event(**event))


    def test_large_sweep_keeps_early_session_ids_revoked(self):
        seen = DeletedSessions()
        hook = build_session_delete_hook([], registered_profile="default", deleted_sessions=seen)
        ids = [f"session-{index:04}" for index in range(4100)]
        hook(session_id=ids[0], deleted_ids=ids, reason="prune", profile="default")
        hook(session_id=ids[0], reason="delete", profile="default")
        self.assertIn(ids[0], seen)
        self.assertIn(ids[-1], seen)
        self.assertNotIn("sibling", seen)
        self.assertEqual(len(seen._fingerprints), len(ids))
        self.assertTrue(all(isinstance(item, bytes) and len(item) == 32 for item in seen._fingerprints))
        self.assertNotIn(ids[0].encode("utf-8"), seen._fingerprints)

    def test_build_hook_is_fail_open_nonblocking_and_idempotent(self):
        seen: list[frozenset[str]] = []

        def boom(_ids):
            raise RuntimeError("boom")

        def collect(ids):
            seen.append(ids)

        hook = build_session_delete_hook([boom, collect], registered_profile="alpha")
        self.assertIsNone(hook(session_id="s1", reason="delete", profile="alpha"))
        self.assertIsNone(hook(session_id="s1", reason="delete", profile="alpha"))
        self.assertIsNone(hook(session_id="s-other", reason="archive", profile="alpha"))
        self.assertIsNone(hook(session_id="s-beta", reason="delete", profile="beta"))
        self.assertEqual(seen, [frozenset({"s1"}), frozenset({"s1"})])

    def test_scope_matches_sessions(self):
        targets = frozenset({"s-del", "child-del"})
        self.assertTrue(scope_matches_sessions(("session", "s-del"), targets))
        self.assertTrue(scope_matches_sessions(("task", "s-del", "task-1"), targets))
        self.assertFalse(scope_matches_sessions(("task", "other", "child-del"), targets))
        self.assertFalse(scope_matches_sessions(("task", "", "child-del"), targets))
        self.assertFalse(scope_matches_sessions(("session", "s-keep"), targets))
        self.assertFalse(scope_matches_sessions(("other", "s-del"), targets))


class SessionDisposalFullInventoryTests(HermesHomeTestCase):
    def setUp(self):
        super().setUp()
        hermes_switchyard.reset_runtime_status()
        egress_redaction._reset_for_tests(lambda text: text, loaded=True)
        self.addCleanup(hermes_switchyard.reset_runtime_status)
        self.addCleanup(egress_redaction._reset_for_tests)
        self.enterContext(mock.patch("hermes_switchyard.host_compat.active_profile_name", return_value="default"))
        self._saved_last_receipt = rea._LAST_RECEIPT, rea._LAST_RECEIPT_OWNER
        self.addCleanup(self._restore_last_receipt)

    def _restore_last_receipt(self) -> None:
        rea._LAST_RECEIPT, rea._LAST_RECEIPT_OWNER = self._saved_last_receipt

    def test_all_eleven_components_disposed_preserve_siblings_flush_effort_and_keep_histories(self):
        # 0. AsyncDecisionService direct cancel_where unit verification
        real_service = AsyncDecisionService(max_workers=1, max_pending=8, ttl_seconds=60.0)
        self.addCleanup(real_service.shutdown)
        gate = threading.Event()
        keep_done = threading.Event()
        ran: list[str] = []

        def deleted_work():
            ran.append("sess-del")

        self.assertTrue(real_service.submit(("stage", "blocker", 1), lambda: (gate.wait(timeout=2.0), ran.append("blocker"))))
        deleted_work_ref = weakref.ref(deleted_work)
        self.assertTrue(real_service.submit(("stage", "sess-del", 1), deleted_work))
        del deleted_work
        self.assertTrue(real_service.submit(("stage", "sess-keep", 1), lambda: (ran.append("sess-keep"), keep_done.set())))
        removed_count = real_service.cancel_where(
            lambda key: isinstance(key, tuple) and len(key) >= 2 and key[1] == "sess-del"
        )
        self.assertIsNone(deleted_work_ref())
        gate.set()
        self.assertTrue(keep_done.wait(timeout=2.0))
        real_service.shutdown()
        self.assertEqual(removed_count, 1)
        self.assertIn("sess-keep", ran)
        self.assertNotIn("sess-del", ran)

        # Seed histories that this test doesn't otherwise write through the usual feature paths.
        data_dir = receipt_state._plugin_data_dir()
        self.assertIsNotNone(data_dir)
        receipt_file = data_dir / "receipt-history.jsonl"
        projection_file = data_dir / "projection-history.jsonl"
        compaction_file = data_dir / "compaction-history.jsonl"
        tool_file = data_dir / "tool-history.jsonl"
        for history in (projection_file, compaction_file, tool_file):
            history.write_text('{"event":"seed","session_id":"sess-del"}\n', encoding="utf-8")

        # 1. ActivityNoticeTracker (keep running=True while seeding so queued updates remain in pending)
        notice_ctx = _RecordingCtx({"activity_notice_enabled": True, "activity_notice_style": "inline"})
        notices = ActivityNoticeTracker(notice_ctx, style="inline")
        self.addCleanup(notices.close)
        with notices.lock:
            notices.running = True
            notices.session_handles["sess-del"] = _FakeHandle()
            notices.session_handles["sess-keep"] = _FakeHandle()
        notices.skill_result(
            {"session_id": "sess-del", "turn_id": "t1", "platform": "cli"},
            {"metadata": {"skill_recommendation": {"status": "loaded", "selected": "docker-management", "loaded_once": True}}},
            5,
        )
        notices.skill_result(
            {"session_id": "sess-keep", "turn_id": "t1", "platform": "cli"},
            {"metadata": {"skill_recommendation": {"status": "loaded", "selected": "postgres-queries", "loaded_once": True}}},
            5,
        )
        notices.record_effort({"session_id": "sess-del", "turn_id": "t1", "applied": True, "effort": "low"})
        notices.record_effort({"session_id": "sess-keep", "turn_id": "t1", "applied": True, "effort": "low"})
        del_turn_obj = notices.turns[("sess-del", "t1")]

        # 2. ReasoningEffortController + pending deferred effort flush without queueing notices
        effort_ctx = _RecordingCtx()
        written_records: list[dict[str, object]] = []
        writer_started = threading.Event()
        writer_release = threading.Event()
        receipt_written = threading.Event()
        writer_scope = ContextVar("writer_scope", default="")
        writer_scopes: list[str] = []

        def effort_writer(receipt: dict[str, object]) -> bool:
            writer_started.set()
            if not writer_release.wait(timeout=5):
                return False
            writer_scopes.append(writer_scope.get())
            notices.record_effort(receipt)
            written_records.append(dict(receipt))
            result = rea.append_effort_record(receipt, data_dir=data_dir)
            receipt_written.set()
            return result

        rea_receipt = rea.register_reasoning_effort_adapter(
            effort_ctx,
            enabled=True,
            record_decision=effort_writer,
            client_factory=lambda: None,
        )
        self.assertTrue(rea_receipt["enabled"])
        ctrl = rea.register_reasoning_effort_adapter.last_controller

        def finish_writer():
            writer_release.set()
            with ctrl._turn_receipts_lock:
                writer = ctrl._deleted_record_writer
            if writer is not None:
                writer.join(timeout=5)
                self.assertFalse(writer.is_alive())

        self.addCleanup(finish_writer)
        with ctrl._registry_lock:
            ctrl._sessions["sess-del"] = rea._SessionEffortState("auto")
            ctrl._sessions["sess-keep"] = rea._SessionEffortState("auto")
            ctrl._pending_modes["sess-del"] = (1, "auto")
            ctrl._pending_modes["sess-keep"] = (1, "auto")
            ctrl._foreground_tasks["foreground-del"] = "sess-del"
            ctrl._foreground_tasks["foreground-keep"] = "sess-keep"
            ctrl._task_states["task-del"] = ("sess-del", rea._SessionEffortState("auto"))
            ctrl._task_states["task-keep"] = ("sess-keep", rea._SessionEffortState("auto"))
            ctrl._key_to_session["alias-del"] = "sess-del"
            ctrl._key_to_session["alias-keep"] = "sess-keep"
        for session in ("sess-del", "sess-keep"):
            self.assertTrue(ctrl.capture_user_message("Investigate failing tests", session_id=session, turn_id="t1"))
        pending_effort_record = {
            "session_id": "sess-del",
            "turn_id": "t1",
            "applied": True,
            "requested_effort": "medium",
            "effort": "low",
            "reason_code": "fast_turn_below_cap",
            "decision_source": "hosted",
            "source": "llm_request",
            "_api_request_id": "req-del",
        }
        ctrl._publish(pending_effort_record, ctrl._sessions["sess-del"])
        with ctrl._turn_receipts_lock:
            ctrl._turn_receipts["t2"] = {"session": "sess-keep", "receipt": {"session_id": "sess-keep"}, "metric": None}
            ctrl._request_usage["req-keep"] = {"session": "sess-keep", "record": {"session_id": "sess-keep", "effort": "medium"}}

        # 3. PredictiveSkillStager
        stager_service = _DeferredService()
        stager = pss.PredictiveSkillStager(lambda: None, service=stager_service)
        with stager._lock:
            stager._signals["sess-del"] = ["tool:terminal"]
            stager._signals["sess-keep"] = ["tool:read_file"]
            stager._stages["sess-del"] = {"recommended": "docker-management", "confidence": 0.9}
            stager._stages["sess-keep"] = {"recommended": "postgres-queries", "confidence": 0.9}
            stager._turns["sess-del"] = ("t1", True, 1, None, None)
            stager._turns["sess-keep"] = ("t1", True, 1, None, None)
            stager._turn_seq["sess-del"] = 1
            stager._turn_seq["sess-keep"] = 1
            stager._catalogs["sess-del"] = (("docker-management", "abc"),)
            stager._catalogs["sess-keep"] = (("postgres-queries", "def"),)
            stager._last_resolutions["sess-del"] = {"mode": "staged"}
            stager._last_resolutions["sess-keep"] = {"mode": "staged"}
            stager._turn_resolutions[("sess-del", "t1")] = {"mode": "staged"}
            stager._turn_resolutions[("sess-keep", "t1")] = {"mode": "staged"}
        stager_service.submit(("stage", "sess-del", 1), lambda: None)
        stager_service.submit(("stage", "sess-keep", 1), lambda: None)

        # 4. automatic.build_pre_llm_call_hook (including standalone consumed_turns without setup/observed!)
        loader_calls = []

        def fake_skill_loader(name, **_kwargs):
            loader_calls.append(name)
            return f"Skill content for {name}"

        auto_hook = automatic.build_pre_llm_call_hook(
            configured_candidates=STAGING_CATALOG,
            routing_mode="local_only",
            client_factory=lambda: None,
            enabled=True,
            consumer_mode="load",
            skill_loader=fake_skill_loader,
            two_stage=TwoStageConfig(),
        )
        # Populate consumed_turns ONLY via skipped platform (no setup_blocks / observed_turns!)
        with mock.patch.object(receipt_history, "record_turn_receipt", wraps=receipt_history.record_turn_receipt) as rec_spy:
            r1 = auto_hook(user_message="run cron task", session_id="sess-del", turn_id="t-cron", platform="cron")
            r2 = auto_hook(user_message="run cron task", session_id="sess-keep", turn_id="t-cron", platform="cron")
            self.assertIn("metadata", r1)
            self.assertIn("metadata", r2)
            self.assertEqual(rec_spy.call_count, 2)
            # Re-calling same turn hits consumed_turns cache (does not increment rec_spy)
            auto_hook(user_message="run cron task", session_id="sess-del", turn_id="t-cron", platform="cron")
            self.assertEqual(rec_spy.call_count, 2)

        # Also populate preloaded & observed_turns for sess-del and sess-keep on an enabled catalog hook
        auto_hook_full = automatic.build_pre_llm_call_hook(
            configured_candidates=STAGING_CATALOG,
            routing_mode="local_only",
            local_threshold=0.05,
            local_margin=0.0,
            client_factory=lambda: None,
            enabled=True,
            consumer_mode="load",
            skill_loader=fake_skill_loader,
            two_stage=TwoStageConfig(),
        )
        r_del = auto_hook_full(
            user_message="Manage Docker containers and compose stacks with docker-management",
            session_id="sess-del",
            turn_id="t-obs",
            platform="cli",
        )
        r_keep = auto_hook_full(
            user_message="Manage Docker containers and compose stacks with docker-management",
            session_id="sess-keep",
            turn_id="t-obs",
            platform="cli",
        )
        self.assertTrue(r_del.get("context") or "metadata" in r_del)
        self.assertTrue(r_keep.get("context") or "metadata" in r_keep)

        # 5. PredictiveProjector
        proj_service = _DeferredService()
        projector = pp.PredictiveProjector(lambda: None, service=proj_service)
        with projector._lock:
            projector._intents[("session", "sess-del")] = ("h1", "check")
            projector._intents[("session", "sess-keep")] = ("h2", "keep")
            projector._intent_reasons[("session", "sess-del")] = "ok"
            projector._intent_reasons[("session", "sess-keep")] = "ok"
            projector._eligible_turns[("session", "sess-del")] = 2
            projector._eligible_turns[("session", "sess-keep")] = 2
            projector._projected[("session", "sess-del")] = ("t1", {}, {})
            projector._projected[("session", "sess-keep")] = ("t1", {}, {})
            projector._calls[("session", "sess-del", "t1", "c1")] = ("h1", "web_search", "ch1")
            projector._calls[("session", "sess-keep", "t1", "c1")] = ("h2", "web_search", "ch2")
            projector._failed_decisions[(("session", "sess-del"), "web_search", "h1")] = None
            projector._failed_decisions[(("session", "sess-keep"), "web_search", "h2")] = None
            projector._decision_gen[(("session", "sess-del"), "web_search", "h1")] = 1
            projector._decision_gen[(("session", "sess-keep"), "web_search", "h2")] = 1
        proj_service.submit((("session", "sess-del"), "web_search", "h1"), lambda: None)
        proj_service.submit((("session", "sess-keep"), "web_search", "h2"), lambda: None)

        # 6. SpeculativeVerifier
        verify_root = self.hermes_home / "verify_ws"
        verify_root.mkdir()
        (verify_root / "tests.py").write_text("print('ok')\n", encoding="utf-8")
        recipes = sv.parse_recipes(
            [{"id": "r1", "version": "1", "description": "run", "command": "python tests.py", "argv": ["python", "tests.py"], "inputs": ["tests.py"]}],
            verify_root,
        )
        verifier = sv.SpeculativeVerifier(lambda: None, root=verify_root, recipes=recipes, enabled=lambda: True)
        self.addCleanup(verifier.close)
        verifier._service = _DeferredService()
        with verifier._lock:
            verifier._shell_tainted["sess-del"] = None
            verifier._shell_tainted["sess-keep"] = None
            key_only_del = ("python tests.py", "id-del")
            key_keep = ("python tests.py", "id-keep")
            verifier._cache[key_only_del] = (1e12, 0, 0, "ok-del", "sess-del")
            verifier._cache[key_keep] = (1e12, 0, 0, "ok-keep", "sess-keep")
        verifier._service.submit(("verify", "sess-del", ("tests.py",)), lambda: None)
        verifier._service.submit(("verify", "sess-keep", ("tests.py",)), lambda: None)

        # 7. OutputCompactionGuard
        guard = op.OutputCompactionGuard()
        guard.capture(user_message="run tests", session_id="sess-del", turn_id="t1")
        guard.capture(user_message="run tests", session_id="sess-keep", turn_id="t1")

        # 8. StuckDetector
        stuck = sd.StuckDetector(lambda: None)
        stuck.turns[("sess-del", "task-del", "t1")] = {"tools": ["terminal"], "at": 100.0}
        stuck.turns[("sess-keep", "task-keep", "t1")] = {"tools": ["terminal"], "at": 100.0}

        # 9. CohortRouter
        cohort = cr.CohortRouter(lambda: None)
        with cohort._lock:
            cohort._plans[(0, "dg1")] = deque([
                (object(), ("sess-del", "t1"), {"tier": "fast"}, "r0", 1.0, 999.0),
                (object(), ("sess-keep", "t1"), {"tier": "fast"}, "r0", 1.0, 999.0),
            ])
            cohort._pending[("sess-del", "t1", "dg1")] = deque([(object(), "r0", 999.0)])
            cohort._pending[("sess-keep", "t1", "dg1")] = deque([(object(), "r0", 999.0)])
            cohort._active["child-of-del"] = ("fast", 1.0, "sess-del")
            cohort._active["child-of-keep"] = ("fast", 1.0, "sess-keep")
            cohort._observed["fast"] = [0.25, 0.30]
            cohort._counters["batches_routed"] = 3

        # 10. CacheLockedContextEngine + _SharedScorer
        engine_service = _DeferredService()
        hist_service = _DeferredService()
        engine = clc.CacheLockedContextEngine(
            lambda: None,
            service=engine_service,
            history_service=hist_service,
            history_path=compaction_file,
        )
        self.addCleanup(engine.close)
        eng_del = engine.clone_for_agent()
        eng_del.on_session_start("sess-del", prompt_cache_window={"marker": "del"})
        eng_del.update_from_response({"prompt_tokens": 1000, "completion_tokens": 50, "total_tokens": 1050,
                                      "cache_read_tokens": 200})
        eng_del.compression_count = 2
        eng_keep = engine.clone_for_agent()
        eng_keep.on_session_start("sess-keep", prompt_cache_window={"marker": "keep"})
        eng_keep.update_from_response({"prompt_tokens": 1000, "cache_read_tokens": 200})
        shared = engine._shared
        self.assertTrue(shared.claim("blk-del", session_scope="sess-del"))
        self.assertTrue(shared.claim("blk-keep", session_scope="sess-keep"))
        shared.remember("blk-del", ("keep", 3), session_scope="sess-del")
        shared.remember("blk-keep", ("keep", 3), session_scope="sess-keep")
        engine_service.submit(("cache_locked_batch", "sess-del", "d1"), lambda: None)
        engine_service.submit(("cache_locked_batch", "sess-keep", "k1"), lambda: None)

        # 11. source_prefetch.build_hook
        prefetch_root = self.hermes_home / "src_root"
        prefetch_root.mkdir()
        (prefetch_root / "notes.md").write_text("Retry limit is 3.\n", encoding="utf-8")
        prefetch_hook = source_prefetch.build_hook(
            enabled=True, root=str(prefetch_root), standing_ack=True, client_factory=lambda: None,
        )
        with mock.patch("hermes_switchyard.source_prefetch.locate", return_value={
            "status": "found", "reason": "ok", "source": "notes.md", "sha256": "0" * 64,
            "start_line": 1, "end_line": 1, "evidence": "Retry limit is 3.", "next_action": "use",
        }):
            self.assertIsNotNone(prefetch_hook(
                user_message="In notes.md, find the retry limit.",
                session_id="sess-del", task_id="task-del", turn_id="t1", parent_session_id="", platform="cli",
            ))
            self.assertIsNotNone(prefetch_hook(
                user_message="In notes.md, find the retry limit.",
                session_id="sess-keep", task_id="task-keep", turn_id="t1", parent_session_id="", platform="cli",
            ))
        # A retired session stays suppressed even if a later callback omits its refusal envelope.
        self.assertIsNone(prefetch_hook(
            user_message="In notes.md, find the retry limit.",
            session_id="sess-del", task_id="task-del", turn_id="t-refused", parent_session_id="", platform="cli",
            turn_egress_policy={"mode": "deny"},
        ))

        disposers = [
            notices.dispose_sessions,
            ctrl.dispose_sessions,
            stager.dispose_sessions,
            auto_hook.dispose_sessions,
            auto_hook_full.dispose_sessions,
            projector.dispose_sessions,
            verifier.dispose_sessions,
            guard.dispose_sessions,
            stuck.dispose_sessions,
            cohort.dispose_sessions,
            engine.dispose_sessions,
            prefetch_hook.dispose_sessions,
        ]
        on_session_delete = build_session_delete_hook(disposers, registered_profile="default")

        # Negative control 1: soft archive must NOT dispose anything
        on_session_delete(session_id="sess-del", reason="archive", profile="default")
        self.assertIn(("sess-del", "t1"), notices.turns)
        self.assertIn("sess-del", ctrl._sessions)
        self.assertIn("sess-del", stager._stages)
        self.assertIn(("session", "sess-del"), projector._intents)
        self.assertEqual(len(verifier._service.jobs), 2)
        self.assertIsNotNone(eng_del.cache_clock_source)

        histories = {path: path.read_bytes() for path in (receipt_file, projection_file, compaction_file, tool_file)}
        # Deleting returns while the worker is blocked, and duplicate delivery and late usage
        # cannot write the same pending record a second time.
        token = writer_scope.set("delete-profile-context")
        try:
            on_session_delete(session_id="sess-del", reason="delete", profile="default")
        finally:
            writer_scope.reset(token)
        self.assertTrue(writer_started.wait(timeout=2))
        self.assertFalse(receipt_written.is_set())
        on_session_delete(session_id="sess-del", reason="delete", profile="default")
        ctrl.record_request_usage("req-del", {"cache_read_input_tokens": 500})
        writer_release.set()
        self.assertTrue(receipt_written.wait(timeout=2))
        self.assertEqual(writer_scopes, ["delete-profile-context"])
        for path, before in histories.items():
            self.assertEqual(path.read_bytes(), before)

        # 1. ActivityNoticeTracker
        self.assertTrue(del_turn_obj.muted)
        self.assertNotIn(("sess-del", "t1"), notices.turns)
        self.assertNotIn(("sess-del", "t1"), notices.pending)
        self.assertNotIn(("sess-del", "t1"), notices.efforts)
        self.assertNotIn("sess-del", notices.session_handles)
        self.assertIn(("sess-keep", "t1"), notices.turns)
        self.assertIn("sess-keep", notices.session_handles)

        # 2. ReasoningEffortController + effort flush
        self.assertNotIn("sess-del", ctrl._sessions)
        self.assertNotIn("alias-del", ctrl._key_to_session)
        self.assertNotIn("task-del", ctrl._task_states)
        self.assertNotIn("sess-del", ctrl._scope_sessions)
        self.assertNotIn("t1", ctrl._turn_receipts)
        self.assertNotIn("req-del", ctrl._request_usage)
        self.assertNotEqual(rea._LAST_RECEIPT.get("session_id"), "sess-del")
        self.assertEqual(len(written_records), 1)
        self.assertEqual(written_records[0]["session_id"], "sess-del")
        effort_rows = rea.read_effort_history(data_dir=data_dir)
        self.assertTrue(any(row.get("session_id") == "sess-del" for row in effort_rows))
        # Sibling effort state intact
        self.assertIn("sess-keep", ctrl._sessions)
        self.assertIn("alias-keep", ctrl._key_to_session)
        self.assertIn("task-keep", ctrl._task_states)
        self.assertIn("req-keep", ctrl._request_usage)

        # 3. PredictiveSkillStager
        for mapping in (
            stager._signals, stager._stages, stager._turns, stager._turn_seq, stager._catalogs, stager._last_resolutions
        ):
            self.assertNotIn("sess-del", mapping)
            self.assertIn("sess-keep", mapping)
        self.assertNotIn(("sess-del", "t1"), stager._turn_resolutions)
        self.assertIn(("sess-keep", "t1"), stager._turn_resolutions)
        self.assertEqual([k for k, _ in stager_service.jobs], [("stage", "sess-keep", 1)])

        # 4. automatic.build_pre_llm_call_hook (including standalone consumed_turns without setup/observed!)
        with mock.patch.object(receipt_history, "record_turn_receipt", wraps=receipt_history.record_turn_receipt) as rec_spy:
            auto_hook(user_message="run cron task", session_id="sess-keep", turn_id="t-cron", platform="cron")
            self.assertIsNone(auto_hook(user_message="run cron task", session_id="sess-del", turn_id="t-cron", platform="cron"))
            self.assertEqual(rec_spy.call_count, 0)

        # A live copy of the sibling's preloaded skill still avoids a duplicate injection.
        sibling_response = auto_hook_full(
            user_message="Manage Docker containers with docker-management",
            conversation_history=[{"role": "user", "api_content": r_keep["context"]}],
            session_id="sess-keep", turn_id="t-obs-2", platform="cli",
        )
        self.assertEqual(sibling_response["metadata"]["skill_recommendation"]["status"], "already_loaded")

        # 5. PredictiveProjector
        for mapping in (projector._intents, projector._intent_reasons, projector._eligible_turns, projector._projected):
            self.assertNotIn(("session", "sess-del"), mapping)
            self.assertIn(("session", "sess-keep"), mapping)
        self.assertNotIn(("session", "sess-del", "t1", "c1"), projector._calls)
        self.assertIn(("session", "sess-keep", "t1", "c1"), projector._calls)
        self.assertNotIn((("session", "sess-del"), "web_search", "h1"), projector._failed_decisions)
        self.assertIn((("session", "sess-keep"), "web_search", "h2"), projector._failed_decisions)
        self.assertEqual([k for k, _ in proj_service.jobs], [(("session", "sess-keep"), "web_search", "h2")])

        # 6. SpeculativeVerifier
        self.assertNotIn("sess-del", verifier._shell_tainted)
        self.assertIn("sess-keep", verifier._shell_tainted)
        self.assertNotIn(("python tests.py", "id-del"), verifier._cache)
        self.assertIn(("python tests.py", "id-keep"), verifier._cache)
        self.assertEqual([k for k, _ in verifier._service.jobs], [("verify", "sess-keep", ("tests.py",))])

        # 7. OutputCompactionGuard
        self.assertNotIn(("session", "sess-del"), guard._turns)
        self.assertIn(("session", "sess-keep"), guard._turns)

        # 8. StuckDetector
        self.assertNotIn(("sess-del", "task-del", "t1"), stuck.turns)
        self.assertIn(("sess-keep", "task-keep", "t1"), stuck.turns)

        # 9. CohortRouter (retains _observed EWMA and _counters!)
        self.assertEqual(len(cohort._plans[(0, "dg1")]), 1)
        self.assertEqual(cohort._plans[(0, "dg1")][0][1][0], "sess-keep")
        self.assertNotIn(("sess-del", "t1", "dg1"), cohort._pending)
        self.assertIn(("sess-keep", "t1", "dg1"), cohort._pending)
        self.assertNotIn("child-of-del", cohort._active)
        self.assertIn("child-of-keep", cohort._active)
        self.assertEqual(cohort._observed["fast"], [0.25, 0.30])
        self.assertEqual(cohort._counters["batches_routed"], 3)

        # 10. CacheLockedContextEngine + _SharedScorer
        self.assertIsNone(eng_del.cache_clock_source)
        self.assertEqual(eng_del.responses_seen, 0)
        self.assertEqual((eng_del.last_prompt_tokens, eng_del.last_completion_tokens,
                          eng_del.last_total_tokens, eng_del.compression_count), (0, 0, 0, 0))
        self.assertEqual(eng_keep.last_prompt_tokens, 1000)
        eng_del.update_from_response({"prompt_tokens": 80000})
        self.assertEqual(eng_del.last_prompt_tokens, 0)
        self.assertNotIn("blk-del", shared.scores)
        self.assertNotIn("sess-del", shared._block_sessions.values())
        self.assertIsNotNone(eng_keep.cache_clock_source)
        self.assertEqual(eng_keep.responses_seen, 1)
        self.assertIn("blk-keep", shared.scores)
        self.assertIn("sess-keep", shared._block_sessions.values())
        self.assertEqual([k for k, _ in engine_service.jobs], [("cache_locked_batch", "sess-keep", "k1")])

        # 11. source_prefetch (the deleted session stays suppressed)
        locate_spy = mock.Mock(return_value={
            "status": "found", "reason": "ok", "source": "notes.md", "sha256": "0" * 64,
            "start_line": 1, "end_line": 1, "evidence": "Retry limit is 3.", "next_action": "use",
        })
        with mock.patch("hermes_switchyard.source_prefetch.locate", side_effect=locate_spy):
            # Security refusal and retired session both refuse without calling locate
            self.assertIsNone(prefetch_hook(
                user_message="In notes.md, find the retry limit.",
                session_id="sess-del", task_id="task-del", turn_id="t-refused", parent_session_id="", platform="cli",
            ))
            self.assertIsNone(prefetch_hook(
                user_message="In notes.md, find the retry limit.",
                session_id="sess-del", task_id="task-del", turn_id="t-new", parent_session_id="", platform="cli",
            ))
            locate_spy.assert_not_called()
            # sess-keep still suppressed in consumed for same turn
            self.assertIsNone(prefetch_hook(
                user_message="In notes.md, find the retry limit.",
                session_id="sess-keep", task_id="task-keep", turn_id="t1", parent_session_id="", platform="cli",
            ))
            # sess-keep new turn STILL works and calls locate
            self.assertIsNotNone(prefetch_hook(
                user_message="In notes.md, find the retry limit.",
                session_id="sess-keep", task_id="task-keep", turn_id="t2", parent_session_id="", platform="cli",
            ))
            self.assertEqual(locate_spy.call_count, 1)

        # Delete the sibling separately and verify its own work is released.
        receipt_written.clear()
        on_session_delete(session_id="sess-keep", reason="delete", profile="default")
        self.assertTrue(receipt_written.wait(timeout=2))
        self.assertNotIn(("python tests.py", "id-keep"), verifier._cache)
        self.assertEqual(engine_service.jobs, [])

    def test_dispose_without_pending_effort_does_not_create_plugin_data_dir(self):
        ctx = _RecordingCtx({"adaptive_reasoning_effort": True})
        hermes_switchyard.register(ctx)
        self.addCleanup(lambda: [cb() for cb in ctx.unload_callbacks])
        ctrl = rea.register_reasoning_effort_adapter.last_controller
        with ctrl._registry_lock:
            ctrl._sessions["sess-clean"] = rea._SessionEffortState("auto")
        expected_dir = self.hermes_home / "plugin-data" / "hermes-switchyard"
        self.assertFalse(expected_dir.exists())
        ctx.hooks["on_session_delete"][0](session_id="sess-clean", reason="delete", profile="default")
        self.assertFalse(expected_dir.exists())
        self.assertNotIn("sess-clean", ctrl._sessions)

    def test_deletion_during_preload_suppresses_context_but_keeps_accounting(self):
        def load(name, **_kwargs):
            hook.dispose_sessions(frozenset({"retire"}))
            return f"Skill content for {name}"

        hook = automatic.build_pre_llm_call_hook(
            configured_candidates=STAGING_CATALOG, routing_mode="local_only", enabled=True,
            client_factory=lambda: None, skill_loader=load, two_stage=TwoStageConfig(),
        )
        with mock.patch.object(receipt_history, "record_turn_receipt") as record:
            result = hook(user_message="Manage Docker containers", session_id="retire", turn_id="t1", platform="cli")
        record.assert_called_once()
        self.assertIsNone(result)
        self.assertIsNotNone(hook(user_message="Manage Docker containers", session_id="keep", turn_id="t1", platform="cli"))

    def test_deletion_during_early_return_suppresses_metadata_without_turn_id(self):
        hook = automatic.build_pre_llm_call_hook(
            configured_candidates=STAGING_CATALOG, routing_mode="local_only", enabled=True,
            client_factory=lambda: None, skill_loader=lambda *args: "", two_stage=TwoStageConfig(),
        )
        with mock.patch.object(receipt_history, "record_turn_receipt",
                               side_effect=lambda *_a, **_k: hook.dispose_sessions(frozenset({"retire"}))) as record:
            result = hook(user_message="Thanks!", session_id="retire", platform="cron")
        record.assert_called_once()
        self.assertIsNone(result)

    def test_deletion_does_not_wait_for_skill_receipt_io(self):
        hook = automatic.build_pre_llm_call_hook(
            configured_candidates=STAGING_CATALOG, routing_mode="local_only", enabled=True,
            client_factory=lambda: None, skill_loader=lambda name, **_kwargs: f"Skill content for {name}",
            two_stage=TwoStageConfig(),
        )
        self.assertIsNotNone(hook(user_message="Manage Docker containers", session_id="retire", turn_id="t1", platform="cli"))
        started, release, finished = threading.Event(), threading.Event(), threading.Event()

        def update_receipt(*_args, **_kwargs):
            started.set()
            release.wait(timeout=5)
            finished.set()
            return True

        with mock.patch.object(receipt_history, "update_turn_receipt", side_effect=update_receipt) as update:
            observation = {"tool_name": "skill_view", "args": {"name": "docker-management"},
                           "result": {"success": True}, "session_id": "retire", "turn_id": "t1"}
            worker = threading.Thread(target=hook.post_tool_call, kwargs=observation)
            worker.start()
            try:
                self.assertTrue(started.wait(timeout=2))
                hook.dispose_sessions(frozenset({"retire"}))
                self.assertFalse(finished.is_set())
            finally:
                release.set()
                worker.join(timeout=5)
            self.assertFalse(worker.is_alive())
            hook.post_tool_call(**observation)
            self.assertEqual(update.call_count, 1)

    def test_notices_alone_register_one_cleanup_listener_by_default(self):
        settings = DEFAULT_ON_OFF.copy()
        del settings["activity_notice_enabled"]
        ctx = _RecordingCtx(settings)
        hermes_switchyard.register(ctx)
        for callback in ctx.unload_callbacks:
            self.addCleanup(callback)
        self.assertEqual(set(ctx.hooks), {"on_session_delete"})
        self.assertEqual(len(ctx.hooks["on_session_delete"]), 1)
        self.assertEqual(ctx.middleware, {})

    def test_default_on_off_registers_no_session_delete_hook_or_components(self):
        ctx = _RecordingCtx(DEFAULT_ON_OFF)
        hermes_switchyard.register(ctx)
        self.assertNotIn("on_session_delete", ctx.hooks)
        self.assertEqual(ctx.hooks, {})
        self.assertEqual(ctx.middleware, {})
        self.assertEqual(ctx.engines, [])


class SessionDisposalNonResurrectionAndRaceTests(HermesHomeTestCase):
    def setUp(self):
        super().setUp()
        hermes_switchyard.reset_runtime_status()
        egress_redaction._reset_for_tests(lambda text: text, loaded=True)
        self.addCleanup(hermes_switchyard.reset_runtime_status)
        self.addCleanup(egress_redaction._reset_for_tests)
        self.enterContext(mock.patch("hermes_switchyard.host_compat.active_profile_name", return_value="default"))

    def test_reset_only_new_session_owns_its_scoring_state(self):
        from gateway.session_context import scoped_current_session_id
        from run_agent import AIAgent

        service = _DeferredService()
        client = mock.Mock(spec=["decide", "close"])
        client.decide.return_value = {"answers": {
            "b0_kind": {"choice": "active_artifact_or_fix"}, "b0_retention": {"score": 3},
        }}
        engine = clc.CacheLockedContextEngine(lambda: client, service=service)
        self.addCleanup(engine.close)
        sibling = engine.clone_for_agent()
        sibling.on_session_start("other")
        engine.on_session_start("original", prompt_cache_window={"marker": "old"})
        shared = engine._shared
        messages = [{"role": "assistant", "content": "fixture"}] * 10
        # Drive the native reset-only path without constructing a live model client.
        agent = AIAgent.__new__(AIAgent)
        agent.context_compressor = engine
        agent.session_id = "replacement"
        with scoped_current_session_id("different-task-context"):
            agent.reset_session_state()
        engine.update_from_response({"prompt_tokens": 80000})
        engine.on_turn_complete(messages)
        self.assertEqual(service.run_all(), 1)
        client.decide.assert_called_once()
        self.assertEqual(len(shared.scores), 1)
        engine.on_turn_complete([{"role": "assistant", "content": "new block"}] * 10)
        sibling.on_turn_complete(messages)
        shared.dispose_sessions(frozenset({"original"}))
        self.assertEqual(len(service.jobs), 2)
        self.assertEqual(engine.last_prompt_tokens, 80000)
        self.assertEqual(len(shared.scores), 1)
        self.assertEqual(engine._history_session_id, "replacement")
        late_job = service.jobs[0][1]
        shared.dispose_sessions(frozenset({"replacement"}))
        self.assertEqual([key[1] for key, _ in service.jobs], ["other"])
        self.assertFalse(shared.scores)
        self.assertEqual(list(shared._block_sessions.values()), ["other"])
        self.assertEqual(engine.last_prompt_tokens, 0)
        self.assertIsNone(engine.cache_clock_source)
        late_job()
        engine.on_turn_complete(messages)
        client.decide.assert_called_once()
        self.assertEqual(service.run_all(), 1)
        self.assertEqual(client.decide.call_count, 2)

    def test_reset_without_a_new_bound_owner_cannot_queue_anonymous_work(self):
        from gateway.session_context import scoped_current_session_id

        service = _DeferredService()
        engine = clc.CacheLockedContextEngine(lambda: None, service=service)
        self.addCleanup(engine.close)
        messages = [{"role": "assistant", "content": "fixture"}] * 10
        for identity in ("", "original"):
            with self.subTest(identity=identity), scoped_current_session_id(identity):
                engine.on_session_start("original")
                engine.on_session_reset()
                engine.on_turn_complete(messages, task_id="unrelated-task")
                self.assertFalse(service.jobs)
                engine.on_session_start("named")
                engine.on_turn_complete(messages)
                self.assertEqual([key[1] for key, _ in service.jobs], ["named"])
                service.run_all()

    def test_late_callbacks_and_worker_completions_do_not_resurrect_deleted_session(self):
        # Register full active stack (all hooks/components)
        ctx = _RecordingCtx({
            "activity_notice_enabled": True,
            "activity_notice_style": "toast",
            "adaptive_reasoning_effort": True,
            "repeated_output_compaction": True,
            "cross_tool_stuck_detection": True,
            "cohort_delegation_routing": True,
        })
        hermes_switchyard.register(ctx)
        self.addCleanup(lambda: [cb() for cb in ctx.unload_callbacks])
        on_delete = ctx.hooks["on_session_delete"][0]

        ctrl = rea.register_reasoning_effort_adapter.last_controller
        stager = next(cb.__self__ for cb in ctx.hooks["post_llm_call"] if isinstance(getattr(cb, "__self__", None), pss.PredictiveSkillStager))
        projector = next(cb.__self__ for cb in ctx.hooks["on_tool_start"] if isinstance(getattr(cb, "__self__", None), pp.PredictiveProjector))
        guard = next(cb.__self__ for cb in ctx.hooks["pre_llm_call"] if isinstance(getattr(cb, "__self__", None), op.OutputCompactionGuard))
        transform_hook = ctx.hooks["transform_tool_result"][0]
        direct_stuck = sd.StuckDetector(lambda: None)
        engine = ctx.engines[0]
        shared = engine._shared
        notices = ctx.hooks["on_session_delete"][0]
        self.assertIsNotNone(notices)

        # Delete first so sess-retired is tombstoned everywhere
        on_delete(session_id="sess-retired", reason="delete", profile="default")
        direct_stuck.dispose_sessions(frozenset({"sess-retired"}))

        # Late effort callbacks / commands must not resurrect state
        self.assertFalse(ctrl.capture_user_message("Investigate failing test", session_id="sess-retired", turn_id="t1"))
        self.assertEqual(
            ctrl.set_mode("pinned", session_id="sess-retired")["reason"],
            "session_deleted",
        )
        ctrl.record_tool_outcome({"tool": "terminal", "ok": False, "error": "err"}, session_id="sess-retired")
        self.assertNotIn("sess-retired", ctrl._sessions)
        self.assertNotIn("sess-retired", ctrl._task_states)
        self.assertTrue(ctrl.capture_user_message(
            "Investigate failing tests", session_id="sess-keep", task_id="shared-task", turn_id="t1",
        ))
        ctrl.discard_user_message(session_id="sess-retired", task_id="shared-task", turn_id="t1")
        self.assertIn("shared-task", ctrl._turn_tasks)

        # Late stager, projector, guard, stuck, engine remember must not resurrect
        stager.post_tool_call(session_id="sess-retired", turn_id="t1", tool_name="terminal", result="ok")
        self.assertNotIn("sess-retired", stager._signals)
        projector.capture_intent(user_message="Search github issues", session_id="sess-retired", turn_id="t1")
        self.assertNotIn(("session", "sess-retired"), projector._intents)
        guard.capture(user_message="run tests", session_id="sess-retired", turn_id="t1")
        self.assertNotIn(("session", "sess-retired"), guard._turns)
        transform_hook(
            tool_name="terminal", status="error", result="err",
            session_id="sess-retired", task_id="task-1", turn_id="t1", tool_call_id="c1",
        )
        direct_stuck(
            tool_name="terminal", status="error", result="err",
            session_id="sess-retired", task_id="task-1", turn_id="t1", tool_call_id="c1",
        )
        self.assertEqual([k for k in direct_stuck.turns if k[0] == "sess-retired"], [])
        shared.remember("late-block", ("keep", 2), session_scope="sess-retired")
        self.assertNotIn("late-block", shared.scores)
        self.assertNotIn("sess-retired", shared._block_sessions.values())
        late_engine = engine.clone_for_agent()
        late_engine.on_session_start("sess-retired")
        late_engine.update_from_response({"prompt_tokens": 4096, "cache_read_tokens": 4096})
        self.assertEqual(late_engine.responses_seen, 0)

        # Late PredictiveSkillStager stage worker finishing after deletion must not store stage
        stager._stage(
            "sess-retired", "Manage docker containers", ["tool:terminal"],
            (("docker-management", "Manage docker containers"),), 1, "t1",
        )
        self.assertNotIn("sess-retired", stager._stages)

        # In-flight PredictiveSkillStager stage deleted mid-Jev call must discard its late result
        calls = []

        class _MidflightDisposingClient:
            def decide(self, _state, _questions, **_kwargs):
                calls.append(session)
                if session == "sess-inflight":
                    racing_stager.dispose_sessions(frozenset({session}))
                return {
                    "answers": {
                        "next_skill": {"choice": "docker-management", "confidence": 0.95},
                        "next_fit": {"noul": 0.95},
                        "domain_0": {"noul": 0.95},
                    }
                }

            def close(self):
                pass

        racing_stager = pss.PredictiveSkillStager(lambda: _MidflightDisposingClient())
        self.addCleanup(racing_stager.close)
        for session in ("sess-inflight", "sess-live"):
            with racing_stager._lock:
                racing_stager._turn_seq[session] = 1
            racing_stager._stage(
                session, "Manage docker containers", ["tool:terminal"],
                (("docker-management", "Manage docker containers"),), 1, "t1",
            )
        self.assertEqual(calls, ["sess-inflight", "sess-live"])
        self.assertNotIn("sess-inflight", racing_stager._stages)
        self.assertEqual(racing_stager._stages["sess-live"]["top_skill"], "docker-management")

        def retire_during_catalog_scan(*_args, **_kwargs):
            racing_stager.dispose_sessions(frozenset({"sess-scanning"}))
            return STAGING_CATALOG

        with mock.patch.object(pss, "routing_candidate_pool", side_effect=retire_during_catalog_scan):
            self.assertEqual(racing_stager.resolve_for_turn(
                "sess-scanning", "Manage Docker containers", STAGING_CATALOG, egress_allowed=True,
            ), ("fallback", None, None))
        self.assertNotIn("sess-scanning", racing_stager._catalogs)

    def test_deletion_during_terminal_compaction_discards_only_the_deleted_result(self):
        guard = op.OutputCompactionGuard()
        compact = op.compact_repeated_lines

        def delete_during_compaction(text):
            reduced = compact(text)
            guard.dispose_sessions(frozenset({"gone"}))
            return reduced

        terminal = json.dumps({"exit_code": 0, "output": "processing next entry\n" * 250})
        for session in ("gone", "live"):
            with self.subTest(session=session):
                scope = dict(session_id=session, task_id=f"task-{session}", turn_id="t1")
                guard.capture(user_message="Summarize progress", **scope)
                with mock.patch.object(op, "compact_repeated_lines", side_effect=delete_during_compaction) as run:
                    result = guard.prune(tool_name="terminal", result=terminal, status="ok", **scope)
                run.assert_called_once()
                if session == "gone":
                    self.assertIsNone(result)
                else:
                    self.assertIn("[Switchyard:", json.loads(result)["output"])

    def test_delete_while_capture_is_waiting_for_the_same_session_lock(self):
        guard = op.OutputCompactionGuard()
        waiting, resume = threading.Event(), threading.Event()
        mutex = guard._lock

        class PauseCapture:
            def __enter__(self):
                if threading.current_thread() is worker:
                    waiting.set()
                    if not resume.wait(timeout=5):
                        raise TimeoutError("capture not released")
                mutex.acquire()

            def __exit__(self, *_):
                mutex.release()

        guard._lock = PauseCapture()
        completed = threading.Event()

        def capture():
            guard.capture(user_message="run tests", session_id="overlap", turn_id="t1")
            completed.set()

        worker = threading.Thread(target=capture)
        worker.start()
        try:
            self.assertTrue(waiting.wait(timeout=2))
            guard.dispose_sessions(frozenset({"overlap"}))
        finally:
            resume.set()
            worker.join(timeout=5)
        self.assertTrue(completed.is_set())
        self.assertNotIn(("session", "overlap"), guard._turns)

    def test_concurrent_turn_hooks_and_deletions_stay_race_safe(self):
        ctx = _RecordingCtx({"adaptive_reasoning_effort": True, "repeated_output_compaction": True})
        hermes_switchyard.register(ctx)
        self.addCleanup(lambda: [cb() for cb in ctx.unload_callbacks])
        on_delete = ctx.hooks["on_session_delete"][0]
        guard = next(cb.__self__ for cb in ctx.hooks["pre_llm_call"] if isinstance(getattr(cb, "__self__", None), op.OutputCompactionGuard))
        ctrl = rea.register_reasoning_effort_adapter.last_controller
        errors: list[BaseException] = []
        barrier = threading.Barrier(4)

        def worker(idx: int) -> None:
            try:
                barrier.wait(timeout=2.0)
                for step in range(25):
                    sid = f"race-{idx}-{step % 5}"
                    guard.capture(user_message="run pytest", session_id=sid, turn_id=f"t-{step}")
                    ctrl.capture_user_message("run pytest", session_id=sid, turn_id=f"t-{step}")
                    if step % 3 == 0:
                        on_delete(session_id=sid, reason="delete", profile="default")
            except BaseException as exc:
                # Report worker failures in the test thread.
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5.0)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])

        # Final delete of all race-* IDs leaves zero residual keys
        all_ids = [f"race-{idx}-{sub}" for idx in range(4) for sub in range(5)]
        on_delete(session_id=all_ids[0], deleted_ids=all_ids, reason="delete", profile="default")
        self.assertEqual([k for k in guard._turns if k[0] == "session" and k[1] in set(all_ids)], [])
        self.assertEqual([sid for sid in ctrl._sessions if sid in set(all_ids)], [])


class PinnedHermesNativeSessionDeletionIntegrationTests(unittest.TestCase):
    def setUp(self):
        super().setUp()
        _require_hermes(self)
        from hermes_cli import plugins
        import persistence_assembly

        temp = self.enterContext(tempfile.TemporaryDirectory(prefix="switchyard-delete-"))
        self.root = Path(temp).resolve()
        # Keep even the test's default profile outside the platform's default state location.
        self.default_home = self.root / "hermes-home"
        self.default_home.mkdir()
        env = dict(os.environ)
        env.pop("HERMES_SAFE_MODE", None)
        env.pop("HERMES_PROFILE", None)
        env.update(
            HOME=str(self.root), USERPROFILE=str(self.root), HERMES_HOME=str(self.default_home),
            HERMES_SHARED_AUTH_DIR=str(self.root / "shared-auth"), HERMES_DISABLE_LAZY_INSTALLS="1",
            HERMES_SKIP_UPDATE_CHECK="1", HERMES_TEST_ISOLATION="1",
        )
        self.enterContext(mock.patch.dict(os.environ, env, clear=True))
        # The first in-process CLI import would otherwise bind global file logging to this temp home.
        self.enterContext(mock.patch("hermes_logging.setup_logging", return_value=self.root / "logs"))
        plugins._reset_plugin_managers_for_tests()
        self.addCleanup(plugins._reset_plugin_managers_for_tests)
        self.addCleanup(persistence_assembly.close_all_stores)

    @contextmanager
    def _profile(self, home):
        from hermes_constants import reset_hermes_home_override, set_hermes_home_override

        token = set_hermes_home_override(str(home))
        try:
            yield
        finally:
            reset_hermes_home_override(token)

    def _store(self, home):
        from persistence_assembly import open_persistence, profile_scope

        store = open_persistence(profile_scope(home=home))
        self.addCleanup(store.close)
        return store

    def _load_switchyard(self, home, *, built_in=False, external=False, observe=None):
        from hermes_cli.plugins import get_plugin_manager

        _copy_switchyard_plugin(home / "plugins" / "hermes-switchyard")
        (home / "config.yaml").write_text(textwrap.dedent(f"""\
            plugins:
              enabled:
                - hermes-switchyard
              entries:
                hermes-switchyard:
                  settings:
                    repeated_output_compaction: true
            memory:
              memory_enabled: {str(built_in).lower()}
              user_profile_enabled: {str(built_in).lower()}
              provider: "{'recording_mem' if external else ''}"
            """), encoding="utf-8")
        manager = get_plugin_manager()
        manager.discover_and_load()
        capture = next(
            hook for hook in manager._hooks["pre_llm_call"]
            if type(getattr(hook, "__self__", None)).__name__ == "OutputCompactionGuard"
        )
        events = []

        def record(**payload):
            if observe is not None:
                observe(payload)
            events.append(payload)

        manager._hooks.setdefault("on_session_delete", []).append(record)
        return capture.__self__, events

    def _install_external_fake(self, home):
        path = home / "plugins" / "recording_mem"
        path.mkdir(parents=True)
        (path / "__init__.py").write_text(textwrap.dedent("""\
            from agent.memory_provider import MemoryProvider

            class RecordingProvider(MemoryProvider):
                name = "recording_mem"

                def __init__(self):
                    self.calls = []

                def is_available(self):
                    return True

                def initialize(self, session_id, **kwargs):
                    self.calls.append(("initialize", session_id))

                def get_tool_schemas(self):
                    return []

                def system_prompt_block(self):
                    self.calls.append(("system_prompt_block",))
                    return "synthetic memory"

                def sync_turn(self, user_content, assistant_content, **kwargs):
                    self.calls.append(("sync_turn",))

                def shutdown(self):
                    self.calls.append(("shutdown",))

            def register(ctx):
                ctx.register_memory_provider(RecordingProvider())
            """), encoding="utf-8")

    def _seed(self, store, guard, sid, *, parent=None, source="cli", empty=False, ended=False):
        from persistence.conversation.messages import NewMessage
        from persistence.conversation.sessions import NewSession, SessionLineageKind

        fields = {}
        if parent:
            fields.update(parent_session_id=parent, lineage_kind=SessionLineageKind.DELEGATE)
        store.sessions.create(NewSession(session_id=sid, source=source, **fields))
        if not empty:
            store.messages.append(sid, NewMessage.from_live({"role": "user", "content": "fixture"}))
        if ended:
            store.sessions.end(sid, "done")
        guard.capture(user_message="run tests", session_id=sid, turn_id="t1")

    @staticmethod
    def _cli_delete(store, sid):
        from hermes_cli.sessions_cmd import _cmd_delete

        with redirect_stdout(StringIO()):
            return _cmd_delete(SimpleNamespace(session_id=sid, yes=True), persistence=store)

    @staticmethod
    def _gateway_prune(store, **params):
        from gateway.session_prune import prune

        profile = str(store.scope.profile_dir)
        authority = SimpleNamespace(
            runner=SimpleNamespace(), persistence=store, sessions={}, profile_id=profile,
            instance_id="test-owner", epoch=1, _require_admission_open=lambda: None,
        )
        actor = SimpleNamespace(profile_id=profile, capabilities={"session:operator"})
        connection = SimpleNamespace(authority=authority, actor=actor, native_owner=True)
        return asyncio.run(prune(connection, None, params))

    def test_single_cascade_and_bulk_callers_across_memory_modes(self):
        from agent.memory_manager import MemoryManager
        from hermes_cli.config import load_config
        from plugins.memory import load_memory_provider
        from tools.memory_tool import MemoryStore, get_builtin_memory_store_flags

        memory_modes = (
            ("default", False, False),
            ("built-in", True, False),
            ("external-only", False, True),
            ("external-and-built-in", True, True),
        )
        for profile, enabled, external in memory_modes:
            with self.subTest(profile=profile, built_in=enabled, external=external):
                home = self.default_home if profile == "default" else self.default_home / "profiles" / profile
                with self._profile(home):
                    if external:
                        self._install_external_fake(home)
                    guard, events = self._load_switchyard(home, built_in=enabled, external=external)
                    config = load_config()
                    self.assertEqual(get_builtin_memory_store_flags(config), (enabled, enabled))
                    provider = None
                    originals = {}
                    if enabled:
                        memory = MemoryStore(memory_char_limit=2200, user_char_limit=1375)
                        memory.load_from_disk()
                        for target, name in (("memory", "MEMORY.md"), ("user", "USER.md")):
                            memory.add(target, f"Synthetic {target} record")
                            path = home / "memories" / name
                            originals[path] = path.read_bytes()
                    if external:
                        provider = load_memory_provider(config["memory"]["provider"], register_skills=False)
                        self.assertIsNotNone(provider)
                        memory_manager = MemoryManager()
                        memory_manager.add_provider(provider)
                        memory_manager.initialize_all(session_id="parent")

                    store = self._store(home)
                    self._seed(store, guard, "parent")
                    self._seed(store, guard, "delegate", parent="parent")
                    self._seed(store, guard, "single")
                    for sid in ("bulk-a", "bulk-b", "keep"):
                        self._seed(store, guard, sid)
                    # A task ID identical to a deleted session must not match the sibling.
                    guard.capture(user_message="run tests", session_id="keep", task_id="single", turn_id="t1")
                    self._cli_delete(store, "single")
                    self._cli_delete(store, "parent")
                    self.assertEqual(self._gateway_prune(store, ids=["bulk-b", "absent", "bulk-a"])["deleted"], 2)

                    self.assertEqual(
                        [(p["session_id"], p.get("deleted_ids"), p["reason"], p["profile"]) for p in events],
                        [("single", None, "delete", profile), ("parent", ["delegate", "parent"], "delete", profile),
                         ("bulk-a", ["bulk-a", "bulk-b"], "delete", profile)],
                    )
                    self.assertEqual(set(guard._turns), {("session", "keep"), ("task", "keep", "single")})
                    for path, original in originals.items():
                        self.assertEqual(path.read_bytes(), original)
                    if external:
                        self.assertEqual(provider.calls, [("initialize", "parent")])
                    if not enabled:
                        self.assertFalse((home / "memories" / "MEMORY.md").exists())
                        self.assertFalse((home / "memories" / "USER.md").exists())

    def test_owner_empty_sweep_prune_and_archive_and_no_hook_controls(self):
        from session_retention import archive_sessions

        home = self.default_home
        guard, events = self._load_switchyard(home)
        store = self._store(home)
        self._seed(store, guard, "empty", empty=True, ended=True)
        self._seed(store, guard, "prune", ended=True)
        self._seed(store, guard, "archived", source="archive-test", ended=True)
        self._seed(store, guard, "raw-store-delete")
        self._seed(store, guard, "keep")

        self.assertEqual(archive_sessions(store, home, source="archive-test"), 1)
        self.assertEqual(self._cli_delete(store, "missing"), 1)
        self.assertEqual(store.sessions.delete("raw-store-delete", media_root=str(home / "media")), ("raw-store-delete",))
        self.assertEqual([(p["session_id"], p["reason"]) for p in events], [("archived", "archive")])
        self.assertEqual(self._gateway_prune(store, empty=True)["deleted"], 1)
        self.assertEqual(self._gateway_prune(store, filters={"older_than_days": 0, "source": "cli"})["deleted"], 1)
        self.assertEqual([(p["session_id"], p["reason"]) for p in events[1:]], [("empty", "empty_sweep"), ("prune", "prune")])
        self.assertTrue(all("deleted_ids" not in payload for payload in events))
        self.assertIn("sessions_dir", events[-1])
        self.assertEqual(set(guard._turns), {("session", sid) for sid in ("archived", "raw-store-delete", "keep")})

    def test_dashboard_offline_mutation_dispatches_after_commit(self):
        from hermes_cli.web_server_sessions import _mutate_offline_store

        home = self.default_home
        from persistence_assembly import open_persistence_reader

        visible_at_dispatch = []

        def observe(payload):
            with open_persistence_reader(home) as reader:
                visible_at_dispatch.append(reader.sessions.get(payload["session_id"]) is not None)

        guard, events = self._load_switchyard(home, observe=observe)
        store = self._store(home)
        self._seed(store, guard, "dashboard")
        with open_persistence_reader(home) as reader:
            self.assertIsNotNone(reader.sessions.get("dashboard"))
        self.assertIn(("session", "dashboard"), guard._turns)
        row = store.sessions.get("dashboard")
        actor = SimpleNamespace(subject="fixture", profile_id=str(home), capabilities=set())
        fields = {
            "operation": "delete", "session_id": "dashboard", "request_id": "test-request",
            "expected_revision": row.runtime_revision, "expected_generation": row.runtime_generation, "payload": {},
        }
        result = _mutate_offline_store(None, actor, fields)
        self.assertEqual(result["deleted_ids"], ["dashboard"])
        self.assertEqual(_mutate_offline_store(None, actor, fields), result)
        self.assertEqual([(p["session_id"], p["reason"]) for p in events], [("dashboard", "delete")])
        self.assertEqual(visible_at_dispatch, [False])
        self.assertNotIn(("session", "dashboard"), guard._turns)

    def test_owner_canonical_delete_and_api_store_delete(self):
        from gateway.platforms.api_server_store import delete_session
        from gateway.session_mutations import write_mutation

        home = self.default_home
        guard, events = self._load_switchyard(home)
        store = self._store(home)
        self._seed(store, guard, "owner")
        self._seed(store, guard, "api")
        self._seed(store, guard, "keep")
        row = store.sessions.get("owner")
        authority = SimpleNamespace(
            runner=SimpleNamespace(), persistence=store, sessions={}, profile_id=str(home),
            instance_id="test-owner", epoch=store.runtime.begin_epoch(instance_id="test-owner"),
        )
        ref = SimpleNamespace(session_id="owner")
        fields = {
            "operation": "delete", "request_id": "owner-request", "expected_revision": row.runtime_revision,
            "expected_generation": row.runtime_generation, "payload": {},
        }

        result = asyncio.run(write_mutation(authority, ref, fields, None, principal_id="fixture"))
        self.assertEqual(result["deleted_ids"], ["owner"])
        self.assertEqual(asyncio.run(write_mutation(authority, ref, fields, None, principal_id="fixture")), result)
        self.assertTrue(delete_session(store, "api", home / "sessions"))
        self.assertEqual(
            [(p["session_id"], p.get("deleted_ids"), p["reason"], p["profile"]) for p in events],
            [("owner", None, "delete", "default"), ("api", None, "delete", "default")],
        )
        self.assertEqual(set(guard._turns), {("session", "keep")})

    def test_profile_binding_and_ambiguous_store_and_separate_process(self):
        home = self.default_home
        default, default_events = self._load_switchyard(home)
        default_store = self._store(home)
        self._seed(default_store, default, "same")

        named_home = home / "profiles" / "named"
        with self._profile(named_home):
            named, named_events = self._load_switchyard(named_home)
            named_store = self._store(named_home)
            self._seed(named_store, named, "same")

        self._cli_delete(named_store, "same")
        self.assertEqual([p["profile"] for p in named_events], ["named"])
        self.assertEqual(default_events, [])
        self.assertNotIn(("session", "same"), named._turns)
        self.assertIn(("session", "same"), default._turns)

        unhomed = self._store(self.root / "unhomed")
        self._seed(unhomed, default, "same")
        self._cli_delete(unhomed, "same")
        self.assertIsNone(default_events[-1]["profile"])
        self.assertIn(("session", "same"), default._turns)

        before = list(default_events)
        child = subprocess.run(
            [sys.executable, "-B", "-m", "hermes_cli.main", "sessions", "delete", "same", "--yes"],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(child.returncode, 0, child.stderr or child.stdout)
        self.assertIsNone(default_store.sessions.get("same"))
        self.assertEqual(default_events, before)
        self.assertIn(("session", "same"), default._turns)


if __name__ == "__main__":
    unittest.main()
