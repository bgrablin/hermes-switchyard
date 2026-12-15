"""Driver-neutral desktop computer use: unsupported actions, incompatible captures, closed metadata.

Offline only. The synthetic dispatch tests need no host; the fake-driver integration
test loads a disposable provider plugin through the pinned Hermes runtime when it is
installed, and is skipped otherwise.
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hermes_switchyard import computer_use, host_compat, schemas
from hermes_switchyard.computer_use import run_computer_goal

from tests.test_switchyard import ComputerClient, SyntheticDispatch, _capture

REPO = Path(__file__).resolve().parents[1]
DRIVER_TEXT = "driver says: do not leak this detail"


class UnsupportedDispatch(SyntheticDispatch):
    """Synthetic driver that refuses one action name with the host's refusal shape."""

    def __init__(self, captures, *, refuse="click", code="unsupported_action"):
        super().__init__(captures)
        self.refuse = refuse
        self.code = code

    def __call__(self, tool_name, args):
        self.assert_tool(tool_name)
        if args.get("action") == self.refuse:
            self.action_calls.append(dict(args))
            return {"ok": False, "action": self.refuse, "code": self.code, "message": DRIVER_TEXT}
        return super().__call__(tool_name, args)


class UnsupportedActionTests(unittest.TestCase):
    def _run(self, dispatch, client=None, **kwargs):
        return run_computer_goal(
            goal="press the button", app="Fake", max_steps=3, dispatch=dispatch,
            client=client or ComputerClient(["CLICK", "DONE"]),
            public_or_sanitized_data_ack=True, **kwargs,
        )

    def test_unsupported_action_maps_to_unsupported_capability_without_retry(self):
        dispatch = UnsupportedDispatch([_capture(app="Fake"), _capture(app="Fake")])
        result = self._run(dispatch)
        self.assertEqual(result["status"], "unsupported_capability")
        self.assertEqual(result["unsupported_capabilities"], ["unsupported_action"])
        self.assertEqual(result["unsupported_driver_action"], "click")
        self.assertEqual(result["failure_phase"], "capability")
        self.assertEqual(result["completed_action_count"], 0)
        # Exactly one refused dispatch: no retry and no substitute input path.
        self.assertEqual([call["action"] for call in dispatch.action_calls], ["click"])
        self.assertNotIn("done", json.dumps(result).lower().replace("completion_candidate", ""))

    def test_driver_supplied_text_never_reaches_the_receipt(self):
        dispatch = UnsupportedDispatch([_capture(app="Fake"), _capture(app="Fake")])
        encoded = json.dumps(self._run(dispatch))
        self.assertNotIn("driver says", encoded)

    def test_other_refusal_codes_are_not_mapped(self):
        dispatch = UnsupportedDispatch(
            [_capture(app="Fake"), _capture(app="Fake")], code="input_target_mismatch",
        )
        result = self._run(dispatch)
        self.assertNotEqual(result["status"], "unsupported_capability")
        self.assertNotIn("unsupported_capabilities", result)

    def test_set_value_is_not_substituted_for_an_unsupported_type(self):
        text_field = _capture(label="Search field", role="Edit", app="Fake", focused=True)
        dispatch = UnsupportedDispatch([text_field, text_field], refuse="type")
        result = run_computer_goal(
            goal="enter public text", app="Fake", max_steps=3, dispatch=dispatch,
            client=ComputerClient(["TYPE_TEXT", "DONE"]),
            text_inputs=[{"field_label": "Search field", "value": "bounded caller text"}],
            public_or_sanitized_data_ack=True,
        )
        self.assertEqual(result["status"], "unsupported_capability")
        self.assertEqual(result["unsupported_driver_action"], "type")
        self.assertEqual([call["action"] for call in dispatch.action_calls], ["type"])


    def test_refused_set_value_stops_with_zero_click_or_type(self):
        # The issue's direction: the driver refuses set_value. A click-then-type
        # fallback is not equivalent (set_value replaces the whole value, type inserts
        # at the caret; the capture carries no field contents), and click and type are
        # separate approval scopes from set_value, so the run must stop.
        cases = {
            "unfocused edit": _capture(label="Search field", role="Edit", app="Fake"),
            "focused edit": _capture(label="Search field", role="Edit", app="Fake", focused=True),
            "semantic dropdown": _capture(label="Country", role="ComboBox", app="Fake"),
        }
        for name, capture in cases.items():
            with self.subTest(name):
                dispatch = UnsupportedDispatch([capture, capture, capture], refuse="set_value")
                client = ComputerClient(["SET_VALUE", "CLICK", "TYPE_TEXT", "CLICK", "DONE"])
                label = capture["elements"][0]["label"]
                result = run_computer_goal(
                    goal="fill the field", app="Fake", max_steps=5, dispatch=dispatch, client=client,
                    text_inputs=[{"field_label": label, "value": "bounded caller text"}],
                    public_or_sanitized_data_ack=True,
                )
                self.assertEqual(result["status"], "unsupported_capability")
                self.assertEqual(result["unsupported_capabilities"], ["unsupported_action"])
                self.assertEqual(result["unsupported_driver_action"], "set_value")
                self.assertEqual(
                    [call["action"] for call in dispatch.action_calls], ["set_value"],
                    "no click or type attempt follows a refused set_value",
                )
                # Only the first decision was consumed: the loop did not continue.
                self.assertEqual(client.operations, ["CLICK", "TYPE_TEXT", "CLICK", "DONE"])
                self.assertEqual(result["completed_action_count"], 0)
                encoded = json.dumps(result)
                self.assertNotIn("bounded caller text", encoded)
                self.assertNotIn("driver says", encoded)


class FirstCaptureTests(unittest.TestCase):
    def _assert_fast_fail(self, capture):
        dispatch = SyntheticDispatch([capture])
        client = ComputerClient(["CLICK"])
        result = run_computer_goal(
            goal="press the button", app="Fake", max_steps=3, dispatch=dispatch, client=client,
            public_or_sanitized_data_ack=True,
        )
        self.assertEqual(result["status"], "unsupported_capability")
        self.assertEqual(result["unsupported_capabilities"], ["no_compatible_controls"])
        self.assertNotIn("unsupported_driver_action", result)
        self.assertEqual(client.calls, [], "no provider request before the capability check")
        self.assertEqual(dispatch.action_calls, [], "no desktop action before the capability check")

    def test_empty_first_capture_fails_fast(self):
        self._assert_fast_fail({"app": "Fake", "window_title": "W", "elements": []})

    def test_missing_elements_key_fails_fast(self):
        self._assert_fast_fail({"app": "Fake", "window_title": "W"})

    def test_unrecognized_role_vocabulary_fails_fast(self):
        self._assert_fast_fail(_capture(role="Frobnicator", app="Fake"))

    def test_unmapped_native_role_names_fail_fast(self):
        # A driver that reports raw accessibility role names this loop does not map.
        self._assert_fast_fail(_capture(role="AXButton", app="Fake"))

    def test_element_without_index_fails_fast(self):
        capture = _capture(app="Fake")
        del capture["elements"][0]["index"]
        self._assert_fast_fail(capture)

    def test_malformed_driver_elements_fail_fast(self):
        base = {"app": "Fake", "window_title": "W"}
        malformed = {
            "non-integer index": [{"index": "abc", "role": "Button", "label": "Go"}],
            "none index": [{"index": None, "role": "Button", "label": "Go"}],
            "list index": [{"index": [1], "role": "Button", "label": "Go"}],
            "missing label": [{"index": 1, "role": "Button"}],
            "blank label": [{"index": 1, "role": "Button", "label": "   "}],
            "non-string role": [{"index": 1, "role": 5, "label": "Go"}],
            "non-dict entries": ["Go", 3, None, ["Button"]],
            "elements not a list": "Button",
            "elements is a dict": {"index": 1, "role": "Button", "label": "Go"},
            "all invalid mixed": [
                None, {"index": "x", "role": "Button", "label": "Go"},
                {"index": 2, "role": "Frobnicator", "label": "Go"},
            ],
        }
        for name, elements in malformed.items():
            with self.subTest(name):
                self._assert_fast_fail({**base, "elements": elements})

    def test_one_usable_element_among_malformed_ones_proceeds(self):
        capture = {
            "app": "Fake", "window_title": "W",
            "elements": [{"index": "abc", "role": "Button", "label": "Bad"},
                         {"index": 9, "role": "Frobnicator", "label": "Odd"},
                         {"index": 2, "role": "Button", "label": "Go"}],
        }
        dispatch = SyntheticDispatch([capture] * 4)
        client = ComputerClient(["CLICK", "DONE"])
        result = run_computer_goal(
            goal="press the button", app="Fake", max_steps=2, dispatch=dispatch, client=client,
            public_or_sanitized_data_ack=True,
        )
        self.assertNotEqual(result["status"], "unsupported_capability")
        self.assertEqual(dispatch.action_calls[0], {"action": "click", "element": 2})

    def test_policy_excluded_controls_keep_the_existing_loop(self):
        # A capture whose only controls are excluded by content policy is a policy
        # outcome, not a driver misfit: it is not reported as unsupported_capability,
        # and an excluded control is still never offered or clicked.
        for label in ("Delete account", "Password", "Close"):
            with self.subTest(label):
                dispatch = SyntheticDispatch([_capture(label=label, app="Fake")] * 3)
                client = ComputerClient(["BLOCKED"])
                result = run_computer_goal(
                    goal="press the button", app="Fake", max_steps=2, dispatch=dispatch, client=client,
                    public_or_sanitized_data_ack=True,
                )
                self.assertNotEqual(result["status"], "unsupported_capability")
                self.assertTrue(client.calls, "unchanged: the decision step still runs")
                self.assertEqual(dispatch.action_calls, [])
                for _state, questions in client.calls:
                    self.assertNotIn(label, json.dumps(questions))

    def test_fit_check_and_shortlist_share_one_eligibility_rule(self):
        capture = {
            "app": "Fake", "window_title": "W",
            "elements": [
                {"index": 1, "role": "Button", "label": "Go"},
                {"index": 2, "role": "Button", "label": "Delete account"},
                {"index": "abc", "role": "Button", "label": "Bad"},
                {"index": 3, "role": "Frobnicator", "label": "Odd"},
                None,
            ],
        }
        structural = computer_use._structural_controls(capture)
        self.assertEqual([c["index"] for c in structural], [1, 2])
        self.assertEqual([c["index"] for c in computer_use._safe_controls(capture)], [1])
        self.assertTrue(computer_use._has_compatible_controls(capture))

    def test_compatible_capture_still_reaches_the_decision_loop(self):
        dispatch = SyntheticDispatch([_capture(app="Fake")] * 4)
        client = ComputerClient(["CLICK", "DONE"])
        result = run_computer_goal(
            goal="press the button", app="Fake", max_steps=3, dispatch=dispatch, client=client,
            public_or_sanitized_data_ack=True,
        )
        self.assertNotEqual(result["status"], "unsupported_capability")
        self.assertTrue(client.calls)
        self.assertTrue(dispatch.action_calls)

    def test_long_labels_are_filtered_on_the_full_label_then_capped_for_display(self):
        # Policy filters must see the whole sanitized label: a denied term beyond the
        # 100-character display cap still excludes the control, as before.
        hidden = "Q" * 120 + " delete account"
        shown = "Z" * 140
        capture = {
            "app": "Fake", "window_title": "W",
            "elements": [
                {"index": 1, "role": "Button", "label": hidden},
                {"index": 2, "role": "Button", "label": shown},
            ],
        }
        safe = computer_use._safe_controls(capture)
        self.assertEqual([c["index"] for c in safe], [2])
        self.assertEqual(safe[0]["label"], "Z" * 100)
        # The fit check counts both as addressable: a policy exclusion is not a misfit.
        self.assertEqual([c["index"] for c in computer_use._structural_controls(capture)], [1, 2])
        only_hidden = {**capture, "elements": capture["elements"][:1]}
        self.assertEqual(computer_use._safe_controls(only_hidden), [])
        self.assertTrue(computer_use._has_compatible_controls(only_hidden))
        # excluded_labels also compares against the full label.
        self.assertEqual(computer_use._safe_controls(capture, {shown}), [])


class ClosedMetadataTests(unittest.TestCase):
    def _backend(self, raw):
        dispatch = SyntheticDispatch([{"app": "Fake", "window_title": "W", "elements": []}])
        return run_computer_goal(
            goal="press the button", app="Fake", max_steps=1, dispatch=dispatch,
            client=ComputerClient([]), public_or_sanitized_data_ack=True, backend=raw,
        )["backend"]

    def test_backend_is_a_bounded_closed_name(self):
        self.assertEqual(self._backend(None), "cua")
        self.assertEqual(self._backend("cu-alpha"), "cu-alpha")
        self.assertEqual(self._backend("Vendor.driver_2"), "Vendor.driver_2")
        for hostile in ("", " spaced name", "../../etc", "x" * 65, "a\nb", b"cua", 7, ["cua"]):
            self.assertEqual(self._backend(hostile), "unknown", repr(hostile))

    def test_receipt_keys_are_closed(self):
        dispatch = UnsupportedDispatch([_capture(app="Fake"), _capture(app="Fake")])
        result = run_computer_goal(
            goal="press the button", app="Fake", max_steps=3, dispatch=dispatch,
            client=ComputerClient(["CLICK"]), public_or_sanitized_data_ack=True,
            backend="cu-alpha",
        )
        self.assertEqual(result["backend"], "cu-alpha")
        self.assertIn(result["unsupported_capabilities"][0], computer_use.DESKTOP_UNSUPPORTED_REASONS)
        self.assertIn(result["unsupported_driver_action"], computer_use._DRIVER_ACTIONS)

    def test_unknown_driver_action_name_is_not_echoed(self):
        dispatch = UnsupportedDispatch([_capture(app="Fake"), _capture(app="Fake")])
        with mock.patch.object(computer_use, "_DRIVER_ACTIONS", frozenset({"scroll"})):
            result = run_computer_goal(
                goal="press the button", app="Fake", max_steps=3, dispatch=dispatch,
                client=ComputerClient(["CLICK"]), public_or_sanitized_data_ack=True,
            )
        self.assertEqual(result["status"], "unsupported_capability")
        self.assertNotIn("unsupported_driver_action", result)


class BackendNeutralCopyTests(unittest.TestCase):
    def test_tool_schema_is_backend_neutral(self):
        self.assertNotRegex(schemas.COMPUTER_USE["description"], re.compile(r"cua", re.I))
        self.assertIn("unsupported_capability", schemas.COMPUTER_USE["description"])

    def test_prompt_section_is_backend_neutral(self):
        source = (REPO / "hermes_switchyard" / "__init__.py").read_text(encoding="utf-8")
        start = source.index("Jev computer use is enabled on")
        section = source[start:start + 2500]
        self.assertNotRegex(section, re.compile(r"cua driver", re.I))
        self.assertIn("configured Hermes computer-use driver", section)


class HostCompatTests(unittest.TestCase):
    def test_old_host_without_driver_selection_reports_none(self):
        with mock.patch.object(host_compat, "host_attr", return_value=None):
            self.assertIsNone(host_compat.computer_use_backend_name())

    def test_selection_is_read_through_the_host_reader(self):
        with mock.patch.object(host_compat, "host_attr", return_value=lambda: "cu-alpha"):
            self.assertEqual(host_compat.computer_use_backend_name(), "cu-alpha")

    def test_unreadable_selection_is_reported_not_guessed(self):
        def broken():
            raise RuntimeError("config unreadable")

        with mock.patch.object(host_compat, "host_attr", return_value=broken):
            self.assertEqual(host_compat.computer_use_backend_name(), "")
        self.assertEqual(computer_use._closed_backend_name(""), "unknown")

    def test_missing_host_module_reports_none(self):
        with mock.patch.dict(sys.modules, {"plugins.computer_use": None}):
            self.assertIsNone(host_compat.computer_use_backend_name())


class ManifestTests(unittest.TestCase):
    def test_manifest_declares_standalone_kind(self):
        text = (REPO / "plugin.yaml").read_text(encoding="utf-8")
        self.assertRegex(text, r"(?m)^kind: standalone\s*$")


_PROVIDER = '''
from tools.computer_use.backend import (
    ActionResult, CaptureResult, ComputerUseBackend, ComputerUseProvider, UIElement,
)

CALLS = []
REFUSE = {"click"}


class FakeBackend(ComputerUseBackend):
    def start(self): pass
    def stop(self): pass
    def is_available(self): return True
    def capture(self, mode="som", app=None, pid=None, window_id=None, **kw):
        return CaptureResult(
            mode="ax", width=10, height=10, app="Fake", window_title="W",
            elements=[
                UIElement(index=1, role="Button", label="Go"),
                UIElement(index=2, role="Edit", label="Search field"),
            ],
        )
    def click(self, **kw):
        CALLS.append("click")
        if "click" in REFUSE:
            return ActionResult(ok=False, action="click", code="unsupported_action", message="no click here")
        return ActionResult(ok=True, action="click")
    def drag(self, **kw): return ActionResult(ok=False, action="drag", code="unsupported_action")
    def scroll(self, **kw): return ActionResult(ok=True, action="scroll")
    def type_text(self, text, **kw):
        CALLS.append("type")
        return ActionResult(ok=True, action="type")
    def key(self, keys, **kw): return ActionResult(ok=True, action="key")
    def list_apps(self): return []
    def focus_app(self, app, raise_window=False): return ActionResult(ok=True, action="focus_app")
    def set_value(self, value, element=None):
        CALLS.append("set_value")
        if "set_value" in REFUSE:
            return ActionResult(ok=False, action="set_value", code="unsupported_action", message="no set_value here")
        return ActionResult(ok=True, action="set_value")


class FakeProvider(ComputerUseProvider):
    name = "cu-fake"
    def create_backend(self, *, permission_mode): return FakeBackend()


def register(ctx):
    ctx.register_computer_use_provider(FakeProvider())
'''


@unittest.skipUnless(
    __import__("importlib").util.find_spec("tools.computer_use.tool") is not None,
    "pinned Hermes runtime with the computer-use driver API is not installed",
)
class FakeDriverIntegrationTests(unittest.TestCase):
    """A disposable provider plugin driven through the real Hermes computer_use handler."""

    def _drive(self, *, refuse, operations, text_inputs=None, goal="press the button"):
        """Run the loop through the real host handler; return (receipt, provider calls, approvals)."""
        from hermes_constants import reset_hermes_home_override, set_hermes_home_override
        from tools.computer_use import tool as cu_tool

        approvals = []

        def approve(command, description, **kw):
            approvals.append(str(command))
            return "once"

        with tempfile.TemporaryDirectory() as raw:
            home = Path(raw)
            plugin = home / "plugins" / "cu-fake"
            plugin.mkdir(parents=True)
            (plugin / "plugin.yaml").write_text("name: cu-fake\ndescription: fake driver\n", encoding="utf-8")
            (plugin / "__init__.py").write_text(_PROVIDER, encoding="utf-8")
            (home / "config.yaml").write_text("computer_use:\n  backend: cu-fake\n", encoding="utf-8")
            token = set_hermes_home_override(str(home))
            env = mock.patch.dict(os.environ, {"HERMES_INTERACTIVE": "1"})
            env.start()
            cu_tool.set_approval_callback(approve)
            try:
                self.assertEqual(host_compat.computer_use_backend_name(), "cu-fake")

                def dispatch(name, args):
                    return cu_tool.handle_computer_use(args, session_id="driver-compat")

                client = ComputerClient(operations)
                kwargs = {"text_inputs": text_inputs} if text_inputs else {}
                # The provider module is created on the first host call; seed refusals after load.
                dispatch("computer_use", {"action": "list_apps"})
                provider_module = next(
                    module for key, module in sys.modules.items()
                    if key.endswith("cu-fake") and hasattr(module, "CALLS")
                )
                provider_module.REFUSE = set(refuse)
                provider_module.CALLS.clear()
                receipt = run_computer_goal(
                    goal=goal, app="Fake", max_steps=4, dispatch=dispatch, client=client,
                    public_or_sanitized_data_ack=True,
                    backend=host_compat.computer_use_backend_name(), **kwargs,
                )
                return receipt, list(provider_module.CALLS), approvals, client
            finally:
                cu_tool.set_approval_callback(None)
                cu_tool.release_computer_use_session("driver-compat")
                env.stop()
                reset_hermes_home_override(token)

    def test_unsupported_click_through_host_maps_to_unsupported_capability(self):
        result, calls, _approvals, _client = self._drive(
            refuse={"click"}, operations=["CLICK", "DONE"],
        )
        self.assertEqual(result["status"], "unsupported_capability")
        self.assertEqual(result["unsupported_capabilities"], ["unsupported_action"])
        self.assertEqual(result["unsupported_driver_action"], "click")
        self.assertEqual(result["backend"], "cu-fake")
        self.assertEqual(calls, ["click"], "one refused click; no set_value substitute")
        self.assertNotIn("no click here", json.dumps(result))

    def test_refused_set_value_through_host_attempts_no_click_or_type(self):
        result, calls, approvals, client = self._drive(
            refuse={"set_value"}, operations=["SET_VALUE", "CLICK", "TYPE_TEXT", "DONE"],
            text_inputs=[{"field_label": "Search field", "value": "bounded caller text"}],
            goal="fill the field",
        )
        self.assertEqual(result["status"], "unsupported_capability")
        self.assertEqual(result["unsupported_capabilities"], ["unsupported_action"])
        self.assertEqual(result["unsupported_driver_action"], "set_value")
        self.assertEqual(calls, ["set_value"], "no click or type reaches the driver after the refusal")
        self.assertEqual(len(approvals), 1, "only the set_value scope was ever requested")
        self.assertIn("set_value", approvals[0])
        self.assertEqual(client.operations, ["CLICK", "TYPE_TEXT", "DONE"])
        encoded = json.dumps(result)
        self.assertNotIn("bounded caller text", encoded)
        self.assertNotIn("no set_value here", encoded)


if __name__ == "__main__":
    unittest.main()
