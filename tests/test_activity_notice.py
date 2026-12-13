"""Offline checks of local activity notices through registered Hermes hooks."""

import asyncio
import contextvars
import json
import queue
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from hermes_switchyard import register
from hermes_switchyard.activity_notice import (
    INLINE_CARD_DIRECTIVE,
    ActivityNoticeTracker,
)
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
            self.assertEqual(ctx.posted, ["─╱ Switchyard: trimmed 3 B · 1 tool result · /switchyard wow"])
            self.assertEqual(transform(result="ééé", **scope), "x")
            self.assertTrue(ctx.handle.changed.wait(1))
            self.assertEqual(ctx.handle.lines, ["─╱ Switchyard: trimmed 8 B · 2 tool results · /switchyard wow"])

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
        self.assertRegex(ctx.posted[0], r"^─╱ Switchyard: preloaded skill · docker-management · \d+ ms · /switchyard wow$")
        with patch("hermes_switchyard.predictive_projection.PredictiveProjector.transform_tool_result",
                   return_value="y"):
            transform, = ctx.callbacks["transform_tool_result"]
            self.assertEqual(transform(**scope, result="x" * 6301, tool_name="web_extract"), "y")
        self.assertTrue(ctx.handle.changed.wait(2))
        prefix = ctx.posted[0].removesuffix(" · /switchyard wow")
        self.assertEqual(ctx.handle.lines, [prefix + " · trimmed 6.3 KB (1 tool result) · /switchyard wow"])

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
        self.assertEqual(ctx.posted, ["─╱ Switchyard: trimmed 5 B · 1 tool result · /switchyard wow"])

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
        self.assertEqual(calls.get(timeout=2), ("first", "─╱ Switchyard: trimmed 3 B · 1 tool result · /switchyard wow"))
        self.assertEqual(calls.get(timeout=2), ("first", "─╱ Switchyard: trimmed 5 B · 2 tool results · /switchyard wow"))
        self.assertEqual(calls.get(timeout=2), ("second", "─╱ Switchyard: trimmed 1 B · 1 tool result · /switchyard wow"))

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
        self.assertEqual(ctx.posted, ["─╱ Switchyard: effort low · /switchyard wow"])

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
        self.assertEqual(ctx.posted, ["─╱ Switchyard: compacted 5 B · 1 tombstone · /switchyard wow"])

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
        self.assertEqual(ctx.posted, [
            "─╱ Switchyard: trimmed 3 B · 1 tool result · /switchyard wow",
            "─╱ Switchyard: trimmed 1 B · 1 tool result · /switchyard wow",
        ])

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
        self.assertEqual(ctx.posted, ["─╱ Switchyard: trimmed 1 B · 1 tool result · /switchyard wow"])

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
            ["─╱ Switchyard: preloaded 2 skills · hermes-security:security-audit, data:reports · 42 ms · /switchyard wow"],
        )

    def test_later_turns_in_same_session_edit_one_handle_in_place(self):
        handles = []

        class _MultiHandleContext(_Context):
            def post_message(self, line):
                handle = _Handle()
                handles.append((line, handle))
                self.posted.append(line)
                self.sent.set()
                return handle

        ctx = _MultiHandleContext({})
        tracker = ActivityNoticeTracker(ctx)
        self.addCleanup(tracker.close)

        tracker.projection({"session_id": "local-s1", "turn_id": "t1", "result": "abcdef"}, "")
        self.assertTrue(ctx.sent.wait(2))
        self.assertEqual(len(handles), 1)
        first_handle = handles[0][1]

        # A second turn in the same session reuses the existing session handle via edit().
        tracker.projection({"session_id": "local-s1", "turn_id": "t2", "result": "xy"}, "")
        self.assertTrue(first_handle.changed.wait(2))
        self.assertEqual(len(ctx.posted), 1)
        self.assertEqual(first_handle.lines, ["─╱ Switchyard: trimmed 2 B · 1 tool result · /switchyard wow"])

        # A different session gets its own independent handle.
        ctx.sent.clear()
        tracker.projection({"session_id": "local-s2", "turn_id": "t1", "result": "zzz"}, "")
        self.assertTrue(ctx.sent.wait(2))
        self.assertEqual(len(ctx.posted), 2)
        self.assertEqual(len(handles), 2)

    def test_pending_earlier_turn_drains_before_newer_turn_on_same_session(self):
        events = queue.Queue()
        entered = threading.Event()
        release = threading.Event()

        def edit(line):
            events.put(("edit", line))
            return {"ok": True}

        def slow_post(line):
            entered.set()
            release.wait(3)
            events.put(("post", line))
            return SimpleNamespace(ok=True, edit=edit)

        tracker = ActivityNoticeTracker(SimpleNamespace(post_message=slow_post))
        self.addCleanup(release.set)
        self.addCleanup(tracker.close)

        tracker.projection({"session_id": "local-order", "turn_id": "t1", "result": "abc"}, "")
        self.assertTrue(entered.wait(2))
        # Queue a second update for t1 and a new turn t2 while t1's initial post is blocked.
        tracker.projection({"session_id": "local-order", "turn_id": "t1", "result": "de"}, "")
        tracker.projection({"session_id": "local-order", "turn_id": "t2", "result": "wxyz"}, "")
        release.set()

        self.assertEqual(events.get(timeout=2), ("post", "─╱ Switchyard: trimmed 3 B · 1 tool result · /switchyard wow"))
        self.assertEqual(events.get(timeout=2), ("edit", "─╱ Switchyard: trimmed 5 B · 2 tool results · /switchyard wow"))
        self.assertEqual(events.get(timeout=2), ("edit", "─╱ Switchyard: trimmed 4 B · 1 tool result · /switchyard wow"))

    def test_only_128_session_handles_are_retained(self):
        posted = threading.Event()

        def post(_line):
            posted.set()
            return _Handle()

        tracker = ActivityNoticeTracker(SimpleNamespace(post_message=post))
        self.addCleanup(tracker.close)
        for index in range(129):
            posted.clear()
            tracker.projection({"session_id": f"local-sess-{index}", "turn_id": "t1", "result": "ab"}, "")
            self.assertTrue(posted.wait(2))
        self.assertTrue(
            self._wait_for(
                lambda: len(tracker.session_handles) == 128 and "local-sess-128" in tracker.session_handles,
                tracker,
            )
        )
        with tracker.lock:
            self.assertEqual(len(tracker.session_handles), 128)
            self.assertNotIn("local-sess-0", tracker.session_handles)
            self.assertIn("local-sess-128", tracker.session_handles)

    def test_undelivered_stale_handle_re_resolves_once_for_resumed_session(self):
        first = _Handle()
        second = _Handle()
        first.result = {"ok": True, "delivered": True}
        second.result = {"ok": True, "delivered": True}
        handles = iter([first, second])
        posted = []
        second_posted = threading.Event()
        stale_edit_called = threading.Event()

        def stale_edit(line):
            first.lines.append(line)
            stale_edit_called.set()
            return {"ok": True, "delivered": False, "edited": True}

        first.edit = stale_edit

        def post_message(line):
            posted.append(line)
            handle = next(handles)
            if handle is second:
                second_posted.set()
            return handle

        tracker = ActivityNoticeTracker(SimpleNamespace(post_message=post_message))
        self.addCleanup(tracker.close)

        tracker.projection({"session_id": "local-resume", "turn_id": "t1", "result": "abc"}, "")
        self.assertTrue(
            self._wait_for(lambda: "local-resume" in tracker.session_handles, tracker),
        )

        # Simulate retired-and-resumed session: edit on the stale handle returns delivered=False.
        tracker.projection({"session_id": "local-resume", "turn_id": "t2", "result": "defg"}, "")
        self.assertTrue(stale_edit_called.wait(2))
        self.assertTrue(second_posted.wait(2))
        self.assertTrue(
            self._wait_for(lambda: tracker.session_handles.get("local-resume") is second, tracker),
        )

        # Subsequent edits in the resumed session reuse the fresh handle cleanly.
        tracker.projection({"session_id": "local-resume", "turn_id": "t3", "result": "xy"}, "")
        self.assertTrue(second.changed.wait(2))
        self.assertEqual(len(posted), 2)
        self.assertEqual(second.lines, ["─╱ Switchyard: trimmed 2 B · 1 tool result · /switchyard wow"])

    def test_detached_session_mutes_turn_instead_of_looping_fresh_posts(self):
        posted = []
        second_post = threading.Event()

        def post_message(line):
            posted.append(line)
            if len(posted) == 1:
                handle = _Handle()
                handle.result = {"ok": True, "delivered": True}
                handle.edit = lambda _line: {"ok": True, "delivered": False, "edited": True}
                return handle
            second_post.set()
            detached = _Handle()
            detached.result = {"ok": True, "delivered": False}
            return detached

        tracker = ActivityNoticeTracker(SimpleNamespace(post_message=post_message))
        self.addCleanup(tracker.close)

        tracker.projection({"session_id": "local-detach", "turn_id": "t1", "result": "abc"}, "")
        self.assertTrue(self._wait_for(lambda: "local-detach" in tracker.session_handles, tracker))

        # Viewer disconnects before t2: edit reports delivered=False, fresh post also reports delivered=False.
        tracker.projection({"session_id": "local-detach", "turn_id": "t2", "result": "de"}, "")
        self.assertTrue(second_post.wait(2))
        self.assertTrue(
            self._wait_for(
                lambda: ("local-detach", "t2") in tracker.turns and tracker.turns[("local-detach", "t2")].muted,
                tracker,
            )
        )
        # Further events on t2 stay muted without spamming extra post_message calls.
        tracker.projection({"session_id": "local-detach", "turn_id": "t2", "result": "fghi"}, "")
        self.assertEqual(len(posted), 2)
        with tracker.lock:
            self.assertNotIn("local-detach", tracker.session_handles)

    def test_inline_style_accumulates_turn_and_posts_one_card_on_flush(self):
        cards = []
        posted_card = threading.Event()

        class _CardContext(_Context):
            def post_card(self, card):
                cards.append(card)
                posted_card.set()
                return {"ok": True, "card_id": card["id"], "status": "queued"}

        ctx = _CardContext({
            "activity_notice_enabled": True,
            "activity_notice_style": "inline",
            "predictive_field_projection": True,
            "automatic_skill_recommendation": True,
            "automatic_skill_routing_mode": "local_only",
            "automatic_skill_candidates": ["docker-management"],
        })
        with patch("hermes_switchyard._load_skill_context", return_value="Synthetic skill body"):
            register(ctx)
        for callback in ctx.unload_callbacks:
            self.addCleanup(callback)

        scope = dict(session_id="local-inline", platform="local", turn_id="turn-1")
        with patch("hermes_switchyard.activity_notice.redact_for_jev", side_effect=lambda s: (s, None)):
            for callback in ctx.callbacks["pre_llm_call"]:
                result = callback(**scope, user_message="Help with docker management", conversation_history=[])
        self.assertEqual(result["metadata"]["skill_recommendation"]["status"], "loaded")
        with patch("hermes_switchyard.predictive_projection.PredictiveProjector.transform_tool_result",
                   return_value="y"):
            transform, = ctx.callbacks["transform_tool_result"]
            self.assertEqual(transform(**scope, result="x" * 6301, tool_name="web_extract"), "y")

        # Mid-turn hooks accumulate without firing toasts or premature cards.
        self.assertEqual(ctx.posted, [])
        self.assertEqual(cards, [])

        # Turn finalization (`post_llm_call`) posts one deterministic inline card.
        for callback in ctx.callbacks["post_llm_call"]:
            callback(**scope)
        self.assertTrue(posted_card.wait(2))
        self.assertEqual(len(cards), 1)
        card = cards[0]
        self.assertRegex(card["id"], r"^sy-[0-9a-f]{24}$")
        self.assertRegex(
            card["text"],
            r"^─╱ Switchyard: preloaded skill · docker-management · \d+ ms · trimmed 6\.3 KB \(1 tool result\) · /switchyard wow$",
        )
        directive = card["directive"]
        self.assertEqual(directive["name"], INLINE_CARD_DIRECTIVE)
        attrs = directive["attrs"]
        self.assertEqual(attrs["primary"], "Preloaded docker-management")
        self.assertRegex(attrs["detail"], r"^\d+ ms · trimmed 6\.3 KB \(1 tool result\)$")
        self.assertEqual(attrs["hint"], "/switchyard wow")
        self.assertTrue(all(isinstance(k, str) and isinstance(v, str) for k, v in attrs.items()))
        self.assertLessEqual(len(json.dumps(attrs, ensure_ascii=False)), 2048)

        # Replaying post_llm_call for the same turn never double-posts.
        for callback in ctx.callbacks["post_llm_call"]:
            callback(**scope)
        self.assertEqual(len(cards), 1)
        self.assertEqual(ctx.posted, [])

    def test_inline_consent_required_falls_back_to_toast_while_uncertain_errors_stay_silent(self):
        card_responses = iter([
            {"ok": False, "error": "consent_required"},
            {"ok": False, "error": "rate_limited"},
            {"ok": False, "error": "timeout", "certain": False},
            {"ok": False, "error": "post_failed", "certain": False},
        ])
        card_calls = []
        done = threading.Event()

        class _FallbackContext(_Context):
            def post_card(self, card):
                card_calls.append(card)
                response = next(card_responses)
                if len(card_calls) == 4:
                    done.set()
                return response

        ctx = _FallbackContext({})
        tracker = ActivityNoticeTracker(ctx, style="inline")
        self.addCleanup(tracker.close)

        # Turn 1: consent_required falls back cleanly to a single toast.
        scope1 = {"session_id": "local-fb", "turn_id": "t1", "result": "abcdef"}
        tracker.projection(scope1, "")
        tracker.flush_turn(**scope1)
        self.assertTrue(ctx.sent.wait(2))
        self.assertEqual(ctx.posted, ["─╱ Switchyard: trimmed 6 B · 1 tool result · /switchyard wow"])

        # Turns 2-4: rate_limited / timeout / post_failed stay silent (no fallback toast spam).
        for idx in (2, 3, 4):
            scope = {"session_id": "local-fb", "turn_id": f"t{idx}", "result": "abc"}
            tracker.projection(scope, "")
            tracker.flush_turn(**scope)
        self.assertTrue(done.wait(2))
        self.assertTrue(
            self._wait_for(
                lambda: ("local-fb", "t4") in tracker.turns and tracker.turns[("local-fb", "t4")].muted,
                tracker,
            )
        )
        self.assertEqual(len(card_calls), 4)
        self.assertEqual(len(ctx.posted), 1)
        self.assertEqual(ctx.handle.lines, [])

    def test_toast_style_uses_post_message_even_when_post_card_is_available(self):
        cards = []

        class _BothContext(_Context):
            def post_card(self, card):
                cards.append(card)
                return {"ok": True, "card_id": card["id"], "status": "queued"}

        ctx = _BothContext({})
        tracker = ActivityNoticeTracker(ctx, style="toast")
        self.addCleanup(tracker.close)

        scope = {"session_id": "local-toast", "turn_id": "t1", "result": "abc"}
        tracker.projection(scope, "")
        self.assertTrue(ctx.sent.wait(2))
        tracker.flush_turn(**scope)
        self.assertEqual(cards, [])
        self.assertEqual(ctx.posted, ["─╱ Switchyard: trimmed 3 B · 1 tool result · /switchyard wow"])

    def test_inline_mode_preserves_contextvars_and_guards_event_loop_and_nonlocal(self):
        marker = contextvars.ContextVar("inline_notice_marker", default="unset")
        surface = contextvars.ContextVar("inline_surface", default="discord")
        seen = []
        sent = threading.Event()

        def post_card(card):
            seen.append((marker.get(), card["id"]))
            sent.set()
            return {"ok": True, "card_id": card["id"], "status": "queued"}

        ctx = SimpleNamespace(post_card=post_card, session_surface=surface.get)
        tracker = ActivityNoticeTracker(ctx, style="inline")
        self.addCleanup(tracker.close)

        # Event loop stays silent.
        async def on_loop():
            scope = {"session_id": "local-ev", "turn_id": "loop-turn", "result": "abc"}
            tracker.projection(scope, "")
            tracker.flush_turn(**scope)

        asyncio.run(on_loop())
        self.assertEqual(seen, [])

        # Non-local surface veto stays silent.
        veto_scope = {"session_id": "local-ev", "turn_id": "discord-turn", "result": "abc"}
        tracker.projection(veto_scope, "")
        tracker.flush_turn(**veto_scope)
        self.assertTrue(
            self._wait_for(
                lambda: ("local-ev", "discord-turn") in tracker.turns
                and tracker.turns[("local-ev", "discord-turn")].muted,
                tracker,
            )
        )
        self.assertEqual(seen, [])

        # Local surface preserves ContextVars across the worker thread.
        s_tok = surface.set("local")
        m_tok = marker.set("session-ctx-ok")
        try:
            ok_scope = {"session_id": "local-ev", "turn_id": "local-turn", "result": "abcd"}
            tracker.projection(ok_scope, "")
            tracker.flush_turn(**ok_scope)
        finally:
            marker.reset(m_tok)
            surface.reset(s_tok)
        self.assertTrue(sent.wait(2))
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][0], "session-ctx-ok")

    def test_desktop_plugin_guards_against_prose_spoofing(self):
        plugin_js = Path(__file__).resolve().parent.parent / "desktop" / "plugin.js"
        self.assertTrue(plugin_js.is_file(), "desktop/plugin.js must exist")
        source = plugin_js.read_text(encoding="utf-8")
        self.assertIn(f"'{INLINE_CARD_DIRECTIVE}'", source)
        self.assertIn("TRANSCRIPT_DIRECTIVE_AREA", source)
        # Anti-spoof guard: prose `::switchyard-notice{...}` carries non-empty `source`.
        self.assertRegex(source, r"source\.length\s*>\s*0[\s\S]{0,60}return\s+source")
        self.assertNotIn("dangerouslySetInnerHTML", source)
        self.assertIn("source !== ''", source)
        self.assertIn("@container sy-notice", source)
        self.assertIn("prefers-reduced-motion: reduce", source)
        self.assertIn("forced-colors: active", source)
        self.assertIn("ctx.onDispose(removeStyle)", source)

    def test_desktop_plugin_passes_hermes_desktop_lint_when_hermes_available(self):
        plugin_js = Path(__file__).resolve().parent.parent / "desktop" / "plugin.js"
        source = plugin_js.read_text(encoding="utf-8")
        try:
            from hermes_cli.plugin_validate_desktop import desktop_review_findings, desktop_surface_findings
        except ModuleNotFoundError as exc:
            if exc.name in {"hermes_cli", "hermes_cli.plugin_validate_desktop"}:
                self.skipTest(f"Hermes Desktop lint unavailable: {exc}")
            raise
        self.assertEqual(desktop_surface_findings(source), [])
        self.assertEqual(desktop_review_findings(source), [])

    @staticmethod
    def _wait_for(predicate, tracker, timeout=2.0):
        deadline = threading.Event()
        for _ in range(int(timeout / 0.01)):
            with tracker.lock:
                if predicate():
                    return True
            deadline.wait(0.01)
        return False
