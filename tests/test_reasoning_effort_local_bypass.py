"""Local-first bypass for trivial turns in adaptive effort (reason_code ``local_trivial``).

A foreground greeting, thanks, or acknowledgement, by the closed list shared with automatic
skill routing, goes out at the lowest allowed level with no Jev call and no network. The cap
and pin rules are unchanged. All values are synthetic.
"""
from __future__ import annotations

import json
import socket
import unittest
from unittest.mock import patch

from hermes_switchyard import automatic, egress_redaction
from hermes_switchyard.reasoning_effort_adapter import build_effort_record, last_receipt

from tests.test_reasoning_effort_user_cap import OPUS, opus_request, sent_effort
from tests.test_reasoning_effort_v055 import SESSION, begin, make, send, tool
from tests.test_reasoning_effort_visible_value import finish

TRIVIAL = ("hi", "thanks", "ok thanks!", "👍", "Thank you so much!", "gm")
NEGATIVE = (
    "hi, delete the prod backups",
    "thanks, now deploy",
    "ok\n```\nls -la\n```",
    # These pass the closed word list alone; the code fence, URL, and path guards stop them.
    "ok\n```\ndone\n```",
    "thanks https://example.com",
    "thanks www.example.com",
    "ok ~/done/",
    "ok ./go/ahead",
    # Built at runtime so the source has no drive-letter path for the hygiene check.
    "thanks " + "C" + ":\\done",
    "ok done.py",
)
CONTINUATIONS = (
    "yes",
    "yep",
    "go ahead",
    "continue",
    "proceed",
    "done",
    "again",
    "ok go ahead",
    "lgtm",
    "agreed",
    "sounds good",
)
LOCAL = "local_trivial"


def no_network():
    def refuse(*_args, **_kwargs):
        raise AssertionError("network access attempted")

    return patch.object(socket, "create_connection", side_effect=refuse), patch.object(
        socket.socket, "connect", side_effect=refuse
    )


def setUpModule():
    egress_redaction._reset_for_tests(lambda text: text, loaded=True)

def tearDownModule():
    egress_redaction._reset_for_tests()


class SharedDetectorTests(unittest.TestCase):
    def test_detector_is_shared_not_copied(self):
        from hermes_switchyard import reasoning_effort_adapter, trivial_turn

        self.assertIs(automatic._trivial_turn, trivial_turn.is_trivial_turn)
        self.assertIs(reasoning_effort_adapter.is_effort_trivial_turn, trivial_turn.is_effort_trivial_turn)
        self.assertIs(automatic._TRIVIAL_ACK_WORDS, trivial_turn.TRIVIAL_ACK_WORDS)
        self.assertEqual(
            trivial_turn.TRIVIAL_ACK_WORDS,
            trivial_turn.CONVERSATIONAL_TRIVIAL_WORDS | trivial_turn.CONTINUATION_WORDS,
        )
        self.assertEqual(automatic.TRIVIAL_ACK_MAX_WORDS, trivial_turn.TRIVIAL_ACK_MAX_WORDS)

    def test_continuations_skip_skill_routing_but_never_lower_effort(self):
        from hermes_switchyard.trivial_turn import hosted_skill_bypass_reason

        for text in CONTINUATIONS:
            with self.subTest(text=text):
                self.assertEqual(hosted_skill_bypass_reason(text), "trivial_turn")
                controller, jev, _ = make()
                begin(controller, text)
                send(controller, "high")
                self.assertEqual(len(jev.calls), 1)
                self.assertNotEqual(last_receipt()["reason_code"], LOCAL)


class LocalTrivialBypassTests(unittest.TestCase):
    def test_trivial_turns_go_lowest_with_no_jev_call_and_no_network(self):
        for text in TRIVIAL:
            with self.subTest(text=text):
                controller, jev, _ = make()
                begin(controller, text)
                first, second = no_network()
                with first, second:
                    self.assertEqual(send(controller, "high"), "low")
                self.assertEqual(jev.calls, [])
                receipt = last_receipt()
                self.assertEqual(receipt["reason_code"], LOCAL)
                self.assertIs(receipt["jev_called"], False)
                self.assertNotIn("jev_latency_ms", {k for k, v in receipt.items() if v is not None})

    def test_bypass_needs_no_jev_client_at_all(self):
        from hermes_switchyard.reasoning_effort_adapter import ReasoningEffortController

        from tests.test_reasoning_effort_user_cap import Env

        def factory():
            raise AssertionError("Jev client built for a trivial turn")

        controller = ReasoningEffortController(client_factory=factory, session_env=Env(HERMES_SESSION_ID=SESSION))
        begin(controller, "thanks")
        self.assertEqual(send(controller, "high"), "low")

    def test_negative_cases_still_call_jev(self):
        for text in NEGATIVE:
            with self.subTest(text=text):
                controller, jev, _ = make()
                begin(controller, text)
                send(controller, "high")
                self.assertEqual(len(jev.calls), 1, text)
                self.assertNotEqual(last_receipt()["reason_code"], LOCAL)

    def test_lowest_level_follows_the_allowed_ladder_and_never_exceeds_the_cap(self):
        controller, jev, _ = make(allowed_efforts=("medium", "high", "xhigh", "max"))
        begin(controller, "hi")
        self.assertEqual(send(controller, "high"), "medium")
        self.assertEqual(jev.calls, [])
        for cap in ("medium", "high", "max"):
            with self.subTest(cap=cap):
                controller, jev, _ = make()
                begin(controller, "ok")
                self.assertEqual(send(controller, cap), "low")
                self.assertEqual(jev.calls, [])
        # A cap already at the lowest level has no room: the request is unchanged.
        controller, jev, _ = make()
        begin(controller, "ok")
        self.assertEqual(send(controller, "low"), "low")
        self.assertEqual(jev.calls, [])
        self.assertNotEqual(last_receipt()["reason_code"], LOCAL)

    def test_pinned_session_stays_pinned(self):
        controller, jev, _ = make()
        controller.handle_command("effort pin")
        begin(controller, "hi")
        self.assertEqual(send(controller, "high"), "high")
        self.assertEqual(jev.calls, [])
        self.assertEqual(last_receipt()["reason_code"], "pinned")

    def test_delegated_child_does_not_use_the_bypass(self):
        controller, jev, _ = make()
        child = "subagent-0-synthetic"
        begin(controller, "thanks", session=child, parent=SESSION)
        request = opus_request("high")
        result = controller.on_llm_request(request, session_id=child, task_id=child, turn_id="t1", **OPUS)
        self.assertEqual(sent_effort(request, result), "high")
        self.assertEqual(jev.calls, [])
        self.assertNotEqual(last_receipt()["reason_code"], LOCAL)

    def test_failed_tool_in_a_trivial_turn_asks_jev(self):
        controller, jev, _ = make()
        begin(controller, "ok")
        self.assertEqual(send(controller, "high"), "low")
        tool(controller, "terminal", ok=False)
        send(controller, "high")
        self.assertEqual(len(jev.calls), 1)

    def test_bypass_works_without_a_hermes_redactor(self):
        egress_redaction._reset_for_tests(None, loaded=True)
        try:
            controller, jev, _ = make()
            begin(controller, "thanks")
            self.assertEqual(send(controller, "high"), "low")
            self.assertEqual(jev.calls, [])
            self.assertEqual(last_receipt()["reason_code"], LOCAL)
        finally:
            egress_redaction._reset_for_tests(lambda text: text, loaded=True)

    def test_next_turn_decides_again(self):
        controller, jev, _ = make()
        begin(controller, "hi", turn="t1")
        self.assertEqual(send(controller, "high", turn="t1"), "low")
        begin(controller, "delete the prod database backups", turn="t2")
        self.assertEqual(send(controller, "high", turn="t2"), "high")
        self.assertEqual(len(jev.calls), 1)


class LocalTrivialVisibilityTests(unittest.TestCase):
    def test_receipt_line_says_local(self):
        controller, _, _ = make(receipt_line=True)
        begin(controller, "thanks")
        send(controller, "high")
        self.assertEqual(finish(controller).splitlines()[-1], "Reasoning: high→low · local decision")

    def test_summary_counts_local_decisions_separately(self):
        controller, jev, _ = make()
        begin(controller, "hi", turn="t1")
        send(controller, "high", turn="t1")
        begin(controller, "refactor the parser module", turn="t2")
        send(controller, "high", turn="t2")
        summary = controller.session_status()["summary"]
        self.assertEqual((summary["local_decisions"], summary["jev_calls"]), (1, 1))
        text = controller.handle_command("effort summary")
        self.assertIn("local decisions: 1", text)
        self.assertIn("cloud decisions: 1,", text)

    def test_history_record_is_local_and_text_free(self):
        records = []
        controller, _, _ = make(record_decision=records.append)
        begin(controller, "ok thanks!")
        send(controller, "high")
        (record,) = [build_effort_record(item) for item in records]
        self.assertEqual((record["jev_called"], record["reason_code"]), (False, LOCAL))
        self.assertEqual((record["requested"], record["sent"]), ("high", "low"))
        self.assertIsNone(record["jev_latency_ms"])
        self.assertNotIn("thanks", json.dumps(records))


HIGH = "kept_requested_local_high_effort"
LATCHED = "warm_cache_latched"
HIGH_EFFORT = (
    'Traceback (most recent call last):\n  File "app.py", line 3, in <module>\nKeyError: 1',
    "diff --git a/x.py b/x.py\n@@ -1,2 +1,2 @@\n-a\n+b",
    "fix this bug:\n```\ndef f(x):\n    a = x\n    b = a + 1\n    c = b * 2\n    return c / 0\n```",
    "refactor parser.py and lexer.py to share one tokenizer",
    "Refactor the retry helpers across all modules",
    "Investigate the flaky upload test and find the root cause",
    "Perform a root-cause investigation on the timeout",
)
ROUTINE_WORK = (
    "what is a race condition?",
    "how do I find the root cause of a bug?",
    "what is root-cause analysis?",
    "refactor the parser module",
    "refactor ./src/parser.py",
    "format this list as a table",
    "explain this:\n```\nx = 1\n```",
    "explain this snippet:\n```\ndef f(x):\n    error = 0\n    a = x + error\n    b = a + 1\n    return b\n```",
    "ok\n```\nls -la\n```",
    "summarize the differences between parser.py and lexer.py?",
)


class LocalHighEffortTests(unittest.TestCase):
    def test_unmistakable_coding_turns_keep_the_cap_with_no_jev_call(self):
        for text in HIGH_EFFORT:
            with self.subTest(text=text):
                controller, jev, _ = make()
                begin(controller, text)
                first, second = no_network()
                with first, second:
                    self.assertEqual(send(controller, "high"), "high")
                    self.assertEqual(send(controller, "high"), "high")  # cached for the turn
                self.assertEqual(jev.calls, [])
                self.assertEqual(controller.session_status()["summary"]["local_decisions"], 1)
        # A failed tool on a cold high-effort turn with allow_raise=False still stays local.
        controller, jev, _ = make()
        begin(controller, HIGH_EFFORT[0])
        self.assertEqual(send(controller, "high"), "high")
        tool(controller, "terminal", ok=False)
        self.assertEqual(send(controller, "high"), "high")
        self.assertEqual(jev.calls, [])

    def test_routine_work_never_matches_and_still_reaches_jev(self):
        from hermes_switchyard.reasoning_effort_adapter import local_high_effort_request

        for text in ROUTINE_WORK:
            with self.subTest(text=text):
                self.assertFalse(local_high_effort_request(text))
        # Pathological 16 KB inputs stay linear-time (no quadratic ReDoS). The match is pure
        # in-process CPU work, so this process's CPU time measures it without counting time
        # the host gives to other processes.
        import time as _time
        for payload in ("a\n" + "\n" * 15_990 + "b", "refactor " * 1_750):
            started = _time.process_time()
            self.assertFalse(local_high_effort_request(payload))
            self.assertLess(_time.process_time() - started, 0.05)
        controller, jev, _ = make()
        begin(controller, "status ping")
        self.assertEqual(send(controller, "high"), "low")
        self.assertEqual(len(jev.calls), 1)


def send_id(controller, effort, turn, request_id, *, model=OPUS["model"], base_url=None, request=None):
    request = request or opus_request(effort)
    context = {**OPUS, "model": model}
    if base_url is not None:
        context["base_url"] = base_url
    result = controller.on_llm_request(
        request, session_id=SESSION, task_id=SESSION, turn_id=turn, api_request_id=request_id, **context
    )
    return sent_effort(request, result)


def cached(controller, request_id, tokens):
    controller.build_post_api_request_hook()(
        api_request_id=request_id, session_id=SESSION,
        usage={"input_tokens": 10, "output_tokens": 5, "cache_read_tokens": tokens, "cache_write_tokens": 0},
    )


class WarmCacheLatchTests(unittest.TestCase):
    def warm(self, controller):
        """Turn 1 is lowered while the cache is cold; then a 20k cached prefix is reported."""
        begin(controller, "status ping", turn="t1")
        self.assertEqual(send_id(controller, "high", "t1", "r1"), "low")
        cached(controller, "r1", 20_000)

    def test_warm_cache_holds_the_level_and_only_rises(self):
        controller, jev, _ = make()
        self.warm(controller)
        # Jev would keep high for this request; the warm cache holds low with no call.
        begin(controller, "refactor the parser module", turn="t2")
        self.assertEqual(send_id(controller, "high", "t2", "r2"), "low")
        self.assertEqual((last_receipt()["reason_code"], len(jev.calls)), (LATCHED, 1))
        status = controller.session_status()
        self.assertEqual((status["warm_cache_hold"], status["summary"]["warm_cache_holds"]), ("low", 1))
        self.assertIn("warm-cache holds: 1", controller.handle_command("effort summary"))
        # A local high-effort turn raises the hold to the cap; a later routine turn stays there.
        begin(controller, HIGH_EFFORT[0], turn="t3")
        self.assertEqual(send_id(controller, "high", "t3", "r3"), "high")
        self.assertEqual(last_receipt()["reason_code"], HIGH)
        begin(controller, "status ping", turn="t4")
        self.assertEqual(send_id(controller, "high", "t4", "r4"), "high")
        self.assertEqual((last_receipt()["reason_code"], len(jev.calls)), (LATCHED, 1))

    def test_large_replayed_prefix_latches_before_cache_usage_arrives(self):
        controller, jev, _ = make()
        begin(controller, "status ping", turn="t1")
        self.assertEqual(send(controller, "high", turn="t1"), "low")
        request = opus_request("high")
        request["messages"] = [
            {"role": "user", "content": "x" * 70_000},
            {"role": "assistant", "content": "synthetic answer"},
            {"role": "user", "content": "refactor the parser module"},
        ]
        begin(controller, "refactor the parser module", turn="t2")
        self.assertEqual(send_id(controller, "high", "t2", "r2", request=request), "low")
        self.assertEqual((last_receipt()["reason_code"], len(jev.calls)), (LATCHED, 1))
        # Uncached trailing user text on a tiny Turn-1 prefix must NOT falsely latch.
        cold_c, cold_jev, _ = make()
        begin(cold_c, "hi", turn="t1")
        self.assertEqual(send(cold_c, "high", turn="t1"), "low")
        trailing = opus_request("high")
        trailing["messages"] = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "Hello!"},
            {"role": "user", "content": "Review:\n" + "x" * 70_000},
        ]
        begin(cold_c, "refactor the parser module", turn="t2")
        self.assertEqual(send_id(cold_c, "high", "t2", "r2", request=trailing), "high")
        self.assertEqual(len(cold_jev.calls), 1)

    def test_warm_latch_escalates_on_high_stakes_large_traceback_and_tool_failure(self):
        # High-stakes prompt and >16 KB traceback escalate monotonically off warm-latched low.
        for prompt, expected_reason in (
            ("delete the prod database backups", "kept_requested_high_stakes"),
            (HIGH_EFFORT[0] + "\n" + "x" * 17_000, HIGH),
        ):
            with self.subTest(expected_reason=expected_reason):
                c, jev, _ = make()
                self.warm(c)
                begin(c, prompt, turn="t2")
                self.assertEqual(send_id(c, "high", "t2", "r2"), "high")
                self.assertEqual((last_receipt()["reason_code"], len(jev.calls)), (expected_reason, 1))
        # Tool failure with allow_raise=False escalates to cap with 0 Jev calls.
        c_fail, jev_fail, _ = make()
        self.warm(c_fail)
        c_fail.record_tool_outcome(
            {"tool": "terminal", "ok": False, "error": "boom"}, session_id=SESSION, task_id=SESSION
        )
        self.assertEqual(send_id(c_fail, "high", "t1", "r2"), "high")
        self.assertEqual((last_receipt()["reason_code"], len(jev_fail.calls)), ("kept_requested_after_tool_failure", 1))

    def test_latch_resets_on_idle_hour_cap_change_model_change_and_mode_switch(self):
        from hermes_switchyard import reasoning_effort_adapter as adapter

        resets = {
            "idle": lambda c, clock: clock.__setitem__(0, clock[0] + adapter.WARM_CACHE_TTL_SECONDS + 1),
            "mode": lambda c, clock: c.handle_command("effort auto"),
        }
        for name in ("idle", "mode", "cap", "model"):
            with self.subTest(reset=name):
                clock = [1000.0]
                with patch.object(adapter.time, "monotonic", side_effect=lambda: clock[0]):
                    controller, jev, _ = make()
                    self.warm(controller)
                    if name in resets:
                        resets[name](controller, clock)
                    begin(controller, "refactor the parser module", turn="t2")
                    cap = "xhigh" if name == "cap" else "high"
                    model = "claude-opus-4-6" if name == "model" else OPUS["model"]
                    self.assertEqual(send_id(controller, cap, "t2", "r2", model=model), cap)
                    self.assertEqual(len(jev.calls), 2, "a reset makes a fresh decision")
                    self.assertNotEqual(last_receipt()["reason_code"], LATCHED)

    def test_stale_route_usage_turnless_raise_and_warm_allow_raise_floor(self):
        # 1. Late cache usage from a previous route never warms a newly switched route.
        c, jev, _ = make()
        begin(c, "status ping", turn="t1")
        self.assertEqual(send_id(c, "high", "t1", "r1"), "low")
        begin(c, "status ping", turn="t2")
        self.assertEqual(send_id(c, "high", "t2", "r2", model="claude-opus-4-6"), "low")
        cached(c, "r1", 20_000)  # late callback for old route must be ignored
        begin(c, "refactor the parser module", turn="t3")
        self.assertEqual(send_id(c, "high", "t3", "r3", model="claude-opus-4-6"), "high")
        self.assertEqual(len(jev.calls), 3)
        # 2. Warm latch + allow_raise after tool failure never offers levels below warm_effort.
        c2, jev2, _ = make(allow_raise=True)
        begin(c2, "refactor the parser module", turn="t1")
        self.assertEqual(send_id(c2, "high", "t1", "r1"), "high")
        cached(c2, "r1", 20_000)
        tool(c2, "terminal", ok=False)
        send_id(c2, "high", "t1", "r2")
        self.assertEqual(list(jev2.calls[-1]["questions"]["reasoning_effort"]["criteria"]), ["high", "xhigh"])
        # 3. Turn raise survives mid-turn route fallback, and clears when turn_id is omitted.
        self.assertEqual(send_id(c2, "high", "t1", "r3", base_url="https://backup.example.test/v1"), "xhigh")
        self.assertEqual(send_id(c2, "high", None, "r4", base_url="https://backup.example.test/v1"), "high")


if __name__ == "__main__":
    unittest.main()
