"""Offline checks of local activity notices through registered Hermes hooks."""

import asyncio
import contextvars
import queue
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

from hermes_switchyard import register
from hermes_switchyard.activity_notice import ActivityNoticeTracker
from test_support import HermesHomeTestCase
from test_safe_defaults import DEFAULT_ON_OFF, _CallbackContext


class _Handle:
    ok = True

    def __init__(self):
        self.lines = []
        self.changed = threading.Event()

    def edit(self, line):
        self.lines.append(line)
        self.changed.set()
        return {"ok": True}


class _Context(_CallbackContext):
    def __init__(self, config):
        super().__init__({**DEFAULT_ON_OFF, **config})
        self.posted = []
        self.sent = threading.Event()
        self.handle = _Handle()

    def post_message(self, line):
        self.posted.append(line)
        self.sent.set()
        return self.handle


class ActivityNoticeTests(HermesHomeTestCase):
    def test_registered_projection_posts_then_edits_exact_utf8_savings(self):
        ctx = _Context({"activity_notice_enabled": True, "predictive_field_projection": True})
        register(ctx)
        for callback in ctx.unload_callbacks:
            self.addCleanup(callback)
        transform, = ctx.callbacks["transform_tool_result"]
        scope = dict(session_id="local-example", turn_id="turn-a", tool_name="web_search")
        with patch("hermes_switchyard.predictive_projection.PredictiveProjector.transform_tool_result",
                   return_value="x"):
            self.assertEqual(transform(result="éé", **scope), "x")
            self.assertTrue(ctx.sent.wait(1))
            self.assertEqual(ctx.posted, ["Switchyard: trimmed 3 B (1 tool result)"])
            self.assertEqual(transform(result="ééé", **scope), "x")
            self.assertTrue(ctx.handle.changed.wait(1))
            self.assertEqual(ctx.handle.lines, ["Switchyard: trimmed 8 B (2 tool results)"])

    def test_registered_local_skill_then_projection_share_one_notice(self):
        ctx = _Context({
            "activity_notice_enabled": True,
            "automatic_skill_recommendation": True,
            "predictive_field_projection": True,
            "automatic_skill_routing_mode": "local_only",
            "automatic_skill_candidates": ["docker-management"],
        })
        with patch("hermes_switchyard._load_skill_context", return_value="Synthetic skill body"):
            register(ctx)
        for callback in ctx.unload_callbacks:
            self.addCleanup(callback)
        scope = dict(session_id="s1", platform="CLI", turn_id="turn-a")
        with patch("hermes_switchyard.activity_notice.redact_for_jev", side_effect=lambda s: (s, None)):
            for callback in ctx.callbacks["pre_llm_call"]:
                result = callback(**scope, user_message="Help with docker management", conversation_history=[])
        self.assertEqual(result["metadata"]["skill_recommendation"]["status"], "loaded")
        self.assertTrue(ctx.sent.wait(2))
        self.assertRegex(ctx.posted[0], r"^Switchyard: preloaded docker-management \(\d+ ms\)$")
        with patch("hermes_switchyard.predictive_projection.PredictiveProjector.transform_tool_result",
                   return_value="y"):
            transform, = ctx.callbacks["transform_tool_result"]
            self.assertEqual(transform(**scope, result="x" * 6301, tool_name="web_extract"), "y")
        self.assertTrue(ctx.handle.changed.wait(2))
        self.assertEqual(ctx.handle.lines, [ctx.posted[0] + " · trimmed 6.3 KB (1 tool result)"])

    def test_only_literal_true_wires_tracker(self):
        for value in (None, "true", 1, False):
            with self.subTest(value=value), patch("hermes_switchyard.activity_notice.ActivityNoticeTracker") as tracker:
                ctx = _Context({"activity_notice_enabled": value})
                register(ctx)
                tracker.assert_not_called()

    def test_platform_gates_and_quiet_events(self):
        ctx = _Context({})
        tracker = ActivityNoticeTracker(ctx)
        self.addCleanup(tracker.close)
        scope = {"session_id": "local-demo", "turn_id": "turn-b", "result": "longer"}
        for platform in ("telegram", "discord", "slack", "whatsapp", "signal", "matrix",
                         "email", "cron", "webhook", "api", "subagent", " cli", 3):
            tracker.projection({**scope, "platform": platform}, "")
        for changes in ({"turn_id": None}, {"session_id": "unknown"}, {"parent_session_id": "parent"}):
            tracker.projection({**scope, **changes}, "")
        for unchanged in (None, 42, "longer", "much longer"):
            tracker.projection(scope, unchanged)
        tracker.projection({**scope, "result": "\ud800"}, "x")
        for status, name in (("advisory", "docker"), ("load_failed", "docker"),
                             ("already_loaded", "docker"), ("loaded", "https://example.invalid"),
                             ("loaded", "some/file"), ("loaded", "some\ntext")):
            tracker.skill_result(scope, {"metadata": {"skill_recommendation": {
                "status": status, "loaded_once": status == "loaded", "selected": name}}})
        # The allowed event drains any earlier queued posts before it.
        tracker.projection(scope, "x")
        self.assertTrue(ctx.sent.wait(2))
        self.assertEqual(ctx.posted, ["Switchyard: trimmed 5 B (1 tool result)"])

    def test_event_loop_never_uses_sync_delivery(self):
        ctx = _Context({})
        tracker = ActivityNoticeTracker(ctx)
        self.addCleanup(tracker.close)

        async def observe():
            tracker.projection({"session_id": "s", "platform": "local", "turn_id": "t", "result": "abc"}, "")

        asyncio.run(observe())
        self.assertFalse(tracker.turns)
        self.assertEqual(ctx.posted, [])

    def test_slow_host_preserves_context_and_hooks_return_while_delivery_is_blocked(self):
        session = contextvars.ContextVar("notice_test_session")
        calls = queue.Queue()
        release = threading.Event()
        entered = threading.Event()

        def post(text):
            entered.set()
            release.wait(3)
            calls.put((session.get(), text))
            return SimpleNamespace(ok=True, edit=lambda line: calls.put((session.get(), line)))

        tracker = ActivityNoticeTracker(SimpleNamespace(post_message=post))
        self.addCleanup(tracker.close)
        self.addCleanup(release.set)
        scope = dict(session_id="s", platform="desktop", turn_id="t", result="abc")
        token = session.set("first")
        try:
            tracker.projection(scope, "")
            self.assertTrue(entered.wait(2))
            tracker.projection(scope, "a")
            session.set("second")
            tracker.projection({**scope, "session_id": "other"}, "ab")
        finally:
            session.reset(token)
        self.assertTrue(calls.empty())
        release.set()
        self.assertEqual(calls.get(timeout=2), ("first", "Switchyard: trimmed 3 B (1 tool result)"))
        self.assertEqual(calls.get(timeout=2), ("first", "Switchyard: trimmed 5 B (2 tool results)"))
        self.assertEqual(calls.get(timeout=2), ("second", "Switchyard: trimmed 1 B (1 tool result)"))

    def test_refusals_and_raised_errors_do_not_repost(self):
        for refusal in ({"ok": False}, SimpleNamespace(ok=False), RuntimeError()):
            with self.subTest(refusal=refusal):
                ctx = _Context({})
                post = Mock(side_effect=[refusal, ctx.handle])
                ctx.post_message = post
                tracker = ActivityNoticeTracker(ctx)
                self.addCleanup(tracker.close)
                scope = dict(session_id="local-s", turn_id="one", result="abc")
                tracker.projection(scope, "")
                tracker.projection(scope, "a")
                # An independent turn can still receive its own first post and edit.
                scope["turn_id"] = "two"
                tracker.projection(scope, "")
                tracker.projection(scope, "a")
                self.assertTrue(ctx.handle.changed.wait(2))
                self.assertEqual(post.call_count, 2)
        ActivityNoticeTracker(object()).projection(scope, "")

    def test_only_matching_turn_can_publish_an_applied_effort_receipt(self):
        ctx = _Context({})
        tracker = ActivityNoticeTracker(ctx)
        self.addCleanup(tracker.close)
        scope = {"session_id": "s", "turn_id": "one", "platform": "cli"}
        tracker.record_effort({**scope, "effort": "high", "applied": False})
        tracker.show_effort(**scope)
        tracker.record_effort({**scope, "effort": "low", "applied": True})
        tracker.show_effort(**{**scope, "turn_id": "other"})
        self.assertFalse(tracker.turns)
        tracker.show_effort(**scope)
        self.assertTrue(ctx.sent.wait(2))
        self.assertEqual(ctx.posted, ["Switchyard: effort low"])

    def test_only_turn_scoped_extractive_compaction_can_report_tombstones(self):
        from hermes_switchyard.cache_locked_compaction import TOMBSTONE_PREFIX

        ctx = _Context({})
        tracker = ActivityNoticeTracker(ctx)
        self.addCleanup(tracker.close)
        shortened = TOMBSTONE_PREFIX + " tool]"
        result = [{"role": "tool", "content": shortened}]

        class Engine:
            threshold_tokens = 100
            _session_scope = "s"

            def compress(self, *args, **kwargs):
                return result

        engine = tracker.engine_class(Engine)()
        original = [{"role": "tool", "content": shortened.replace("Switchyard", "Switchboard") + "éé"}]
        self.assertIs(engine.compress(original, 10), result)
        scope = {"session_id": "s", "turn_id": "one", "platform": "tui"}
        engine.compress(original, 10, **{**scope, "session_id": "other"})
        engine.compress(original, 200, **scope)
        engine.compress(original, 10, force=True, **scope)
        engine.compress(result, 10, **scope)
        self.assertFalse(tracker.turns)
        self.assertIs(engine.compress(original, 10, **scope), result)
        self.assertTrue(ctx.sent.wait(2))
        self.assertEqual(ctx.posted, ["Switchyard: compacted 5 B (1 tombstone)"])

    def test_only_128_turns_and_pending_deliveries_are_retained(self):
        release = threading.Event()
        entered = threading.Event()

        def slow_post(line):
            entered.set()
            release.wait(3)
            return _Handle()

        tracker = ActivityNoticeTracker(SimpleNamespace(post_message=slow_post))
        self.addCleanup(release.set)
        self.addCleanup(tracker.close)
        scope = {"session_id": "local-demo", "result": "abc", "turn_id": "oldest"}
        tracker.projection(scope, "")
        self.assertTrue(entered.wait(2))
        for number in range(129):
            tracker.projection({**scope, "turn_id": str(number)}, "")
        self.assertEqual(len(tracker.turns), 128)
        self.assertEqual(len(tracker.pending), 128)
        self.assertNotIn(("local-demo", "oldest"), tracker.turns)
        self.assertNotIn(("local-demo", "0"), tracker.pending)

    def test_failed_edit_preserves_single_message(self):
        ctx = _Context({})
        tracker = ActivityNoticeTracker(ctx)
        self.addCleanup(tracker.close)
        scope = {"session_id": "local-demo", "turn_id": "first", "result": "abc"}
        failed = threading.Event()

        def edit(line):
            failed.set()
            return {"ok": False}

        ctx.handle.edit = edit
        tracker.projection(scope, "")
        self.assertTrue(ctx.sent.wait(2))
        tracker.projection(scope, "x")
        self.assertTrue(failed.wait(2))
        tracker.projection(scope, "xy")
        ctx.sent.clear()
        tracker.projection({**scope, "turn_id": "next"}, "xy")
        self.assertTrue(ctx.sent.wait(2))
        self.assertEqual(ctx.posted, ["Switchyard: trimmed 3 B (1 tool result)",
                                     "Switchyard: trimmed 1 B (1 tool result)"])

    def test_live_surface_can_veto_a_local_looking_session(self):
        surface = contextvars.ContextVar("bound_test_surface", default="discord")
        ctx = _Context({})
        ctx.session_surface = surface.get
        tracker = ActivityNoticeTracker(ctx)
        self.addCleanup(tracker.close)
        scope = {"session_id": "local-demo", "turn_id": "one", "result": "abc"}
        tracker.projection(scope, "")
        token = surface.set("tui")
        try:
            tracker.projection({**scope, "turn_id": "two"}, "ab")
        finally:
            surface.reset(token)
        self.assertTrue(ctx.sent.wait(2))
        self.assertEqual(ctx.posted, ["Switchyard: trimmed 1 B (1 tool result)"])

    def test_namespaced_skill_labels_render_while_malformed_colons_are_rejected(self):
        ctx = _Context({})
        tracker = ActivityNoticeTracker(ctx)
        self.addCleanup(tracker.close)
        scope = {"session_id": "local-demo", "turn_id": "ns-turn"}
        with patch("hermes_switchyard.activity_notice.redact_for_jev", side_effect=lambda s: (s, None)):
            for bad in (":leading", "trailing:", "foo::bar", "a: b", "http://example.invalid", "x" * 129):
                tracker.skill_result(scope, {"metadata": {"skill_recommendation": {
                    "status": "loaded", "loaded_once": True, "selected": bad,
                }}}, latency_ms=12)
            tracker.skill_result(scope, {"metadata": {"skill_recommendation": {
                "status": "loaded",
                "loaded_once": True,
                "selected": "hermes-security:security-audit",
                "also_loaded": [{"status": "loaded", "name": "data:reports"}],
            }}}, latency_ms=42)
        self.assertTrue(ctx.sent.wait(2))
        self.assertEqual(
            ctx.posted,
            ["Switchyard: preloaded hermes-security:security-audit, data:reports (42 ms)"],
        )
