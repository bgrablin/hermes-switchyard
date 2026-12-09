"""Toolset exposure contracts: a registered tool is not necessarily callable in a session.

Part one drives the exposure report against a stand-in Hermes so every classification rule is
deterministic and runs anywhere. Part two loads the plugin through Hermes' real loader and real
command-line entry point in a disposable Hermes home, then compares the plugin's answers with
Hermes' own catalog builder. Part two skips, with the reason, when no Hermes runtime can be
imported; set SWITCHYARD_REQUIRE_HERMES=1 to make a missing runtime a failure instead.
"""
from __future__ import annotations

import copy
from contextlib import ExitStack

import argparse
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import hermes_switchyard
from hermes_switchyard import COMPUTER_USE_TOOLSET, PLUGIN_TOOLSET, TOOL_TOOLSETS

ROOT = Path(__file__).resolve().parents[1]
PROBE = Path(__file__).with_name("hermes_exposure_probe.py")
PLACEHOLDER_CREDENTIAL = "offline-only-placeholder"


def _manifest_tools() -> set[str]:
    text = (ROOT / "plugin.yaml").read_text(encoding="utf-8")
    block = re.search(r"(?ms)^provides_tools:\s*\n((?:[ \t]+-[^\n]*\n?)+)", text)
    assert block is not None, "plugin.yaml declares no provides_tools list"
    return {line.strip()[1:].strip() for line in block.group(1).splitlines() if line.strip()}


def _manifest_version() -> str:
    text = (ROOT / "plugin.yaml").read_text(encoding="utf-8")
    match = re.search(r"(?m)^version:\s*(\S+)", text)
    assert match is not None, "plugin.yaml declares no version"
    return match.group(1)


class _StandInHermes:
    """A minimal stand-in for the Hermes registry and catalog builder.

    It models the contract the exposure report relies on: the registry holds the entry a
    registration produced, a toolset resolves to the tools registered under it, and a session
    catalog is the union of the selected toolsets minus tools whose availability check fails.
    """

    STATIC_TOOLSETS = {"terminal": ["terminal", "process_manage"], "computer_use": ["computer_use"]}

    def __init__(self):
        self.entries = {}
        self.default_selection = ("platform_default", ["terminal", COMPUTER_USE_TOOLSET, PLUGIN_TOOLSET])
        self.disabled = []
        self.hidden = set()
        self.reject_tool_search_keyword = False
        self.catalog_calls = []

    def accept(self, name, toolset, handler, check_fn):
        self.entries[name] = SimpleNamespace(name=name, toolset=toolset, handler=handler, check_fn=check_fn)

    def _toolset_tools(self, toolset):
        registered = {name for name, entry in self.entries.items() if entry.toolset == toolset}
        return sorted(set(self.STATIC_TOOLSETS.get(toolset, [])) | registered)

    def _known(self, toolset):
        return toolset in self.STATIC_TOOLSETS or any(entry.toolset == toolset for entry in self.entries.values())

    def get_tool_definitions(self, enabled_toolsets=None, disabled_toolsets=None, quiet_mode=False, **keywords):
        if keywords.get("skip_tool_search_assembly") and self.reject_tool_search_keyword:
            raise TypeError("get_tool_definitions() got an unexpected keyword argument 'skip_tool_search_assembly'")
        self.catalog_calls.append({"enabled": list(enabled_toolsets or []), "disabled": list(disabled_toolsets or [])})
        names = set()
        for toolset in enabled_toolsets or []:
            names.update(self._toolset_tools(toolset))
        for toolset in disabled_toolsets or []:
            names.difference_update(self._toolset_tools(toolset))
        definitions = []
        for name in sorted(names):
            if name in self.hidden or not self._passes_check(self.entries.get(name)):
                continue
            definitions.append({"type": "function", "function": {"name": name}})
        return definitions

    @staticmethod
    def _passes_check(entry):
        """Hermes hides a tool whose availability check is false or raises."""
        if entry is None or entry.check_fn is None:
            return True
        try:
            return bool(entry.check_fn())
        except Exception:  # noqa: BLE001 -- mirrors Hermes: a raising check means unavailable
            return False

    def seams(self):
        return SimpleNamespace(
            registry=SimpleNamespace(get_entry=lambda name: self.entries.get(name)),
            get_tool_definitions=self.get_tool_definitions,
            resolve_toolset=self._toolset_tools,
            validate_toolset=self._known,
            default_selection=lambda: self.default_selection,
            disabled_toolsets=lambda: list(self.disabled),
        )


class _PluginContext:
    """Plugin context whose registrations land in the stand-in registry."""

    def __init__(self, stand_in, settings=None):
        self.stand_in = stand_in
        self.settings = dict(settings or {})
        self.toolsets = {}

    def get_config(self, key, default=None):
        return self.settings.get(key, default)

    def register_tool(self, *, name, toolset, schema, handler, check_fn=None, **_kwargs):
        self.toolsets[name] = toolset
        self.stand_in.accept(name, toolset, handler, check_fn)

    def register_auxiliary_task(self, *_args, **_kwargs):
        pass

    def register_skill(self, *_args, **_kwargs):
        pass

    def register_hook(self, *_args, **_kwargs):
        pass


class ToolsetExposureReportTests(unittest.TestCase):
    """The report must never call a tool available that the session catalog omits."""

    def setUp(self):
        hermes_switchyard.reset_runtime_status()
        self.addCleanup(hermes_switchyard.reset_runtime_status)
        secret_stub = mock.patch.object(hermes_switchyard, "_secret", return_value="")
        secret_stub.start()
        self.addCleanup(secret_stub.stop)
        self.hermes = _StandInHermes()
        self.context = _PluginContext(self.hermes, {"computer_use_enabled": True})
        hermes_switchyard.register(self.context)

    def report(self, pin=None):
        return hermes_switchyard._tool_exposure_report(pin, seams=self.hermes.seams())

    def status(self, report, *, credential=True):
        return hermes_switchyard._overall_status({"typesafe": credential, "openrouter": False}, report)

    def test_registered_tools_match_the_manifest_and_the_documented_toolsets(self):
        self.assertEqual(set(self.context.toolsets), _manifest_tools())
        self.assertEqual(self.context.toolsets, TOOL_TOOLSETS)
        for name, toolset in TOOL_TOOLSETS.items():
            self.assertEqual(toolset, PLUGIN_TOOLSET, name)
        self.assertEqual(hermes_switchyard.REQUIRED_SESSION_TOOLSETS, (PLUGIN_TOOLSET,))

    def test_computer_use_is_hidden_until_opted_in_and_never_blocks_readiness(self):
        hermes_switchyard.reset_runtime_status()
        self.hermes = _StandInHermes()
        hermes_switchyard.register(_PluginContext(self.hermes))
        report = self.report(PLUGIN_TOOLSET)
        state = report["tools"]["jev_computer_use"]
        self.assertIs(state["registered"], True)
        self.assertEqual(state["registry_toolset"], PLUGIN_TOOLSET)
        self.assertIs(state["callable"], False)
        self.assertEqual(state["reason"], "opt_in_disabled")
        for name, other in report["tools"].items():
            if name != "jev_computer_use":
                self.assertIs(other["callable"], True, name)
        self.assertEqual(self.status(report), "ready")
        self.assertEqual(self.status(report, credential=False), "credential_required")
        # Another tool problem still outranks the opted-out computer use tool.
        self.assertEqual(self.status(self.report("terminal")), "tools_not_callable")

    def test_a_computer_use_pin_alone_exposes_no_switchyard_tool(self):
        report = self.report(COMPUTER_USE_TOOLSET)
        for name, state in report["tools"].items():
            self.assertIs(state["callable"], False, name)
            self.assertEqual(state["reason"], "toolset_not_selected", name)
        self.assertEqual(self.status(report), "tools_not_callable")

    def test_selecting_both_toolsets_makes_every_tool_registered_and_callable(self):
        report = self.report(f"{COMPUTER_USE_TOOLSET},{PLUGIN_TOOLSET}")
        self.assertEqual(report["evidence"], "hermes_tool_definitions")
        self.assertIsNone(report["unavailable_reason"])
        for name, state in report["tools"].items():
            self.assertIs(state["registered"], True, name)
            self.assertIs(state["callable"], True, name)
            self.assertIsNone(state["reason"], name)
            self.assertEqual(state["registry_toolset"], TOOL_TOOLSETS[name], name)
        self.assertEqual(self.status(report), "ready")

    def test_a_tool_is_callable_exactly_when_its_toolset_is_selected(self):
        for pin in ("terminal", COMPUTER_USE_TOOLSET, PLUGIN_TOOLSET, f"terminal,{COMPUTER_USE_TOOLSET}"):
            selected = set(pin.split(","))
            with self.subTest(pin=pin):
                report = self.report(pin)
                for name, state in report["tools"].items():
                    reached = TOOL_TOOLSETS[name] in selected
                    self.assertIs(state["registered"], True, name)
                    self.assertIs(state["callable"], reached, name)
                    self.assertEqual(state["reason"], None if reached else "toolset_not_selected", name)

    def test_registered_but_not_callable_is_never_ready(self):
        report = self.report("terminal")
        self.assertTrue(all(state["registered"] is True for state in report["tools"].values()))
        self.assertTrue(all(state["callable"] is False for state in report["tools"].values()))
        self.assertEqual(self.status(report), "tools_not_callable")
        self.assertNotEqual(self.status(report, credential=False), "ready")

    def test_registration_failure_is_reported_apart_from_exposure_failure(self):
        exposure_only = self.report("terminal")
        self.assertEqual(self.status(exposure_only), "tools_not_callable")

        del self.hermes.entries["jev_computer_use"]
        missing = self.report(f"{COMPUTER_USE_TOOLSET},{PLUGIN_TOOLSET}")
        state = missing["tools"]["jev_computer_use"]
        self.assertIs(state["registered"], False)
        self.assertEqual(state["reason"], "not_registered")
        self.assertEqual(self.status(missing), "tools_not_registered")

        self.hermes.accept("jev_computer_use", "another_toolset", lambda *_a, **_k: "{}", None)
        owned = self.report(f"{COMPUTER_USE_TOOLSET},{PLUGIN_TOOLSET},another_toolset")
        state = owned["tools"]["jev_computer_use"]
        self.assertIs(state["registered"], False)
        self.assertEqual(state["reason"], "owned_by_another_registration")
        self.assertEqual(state["registry_toolset"], "another_toolset")
        self.assertEqual(self.status(owned), "tools_not_registered")
        self.assertNotEqual(self.status(exposure_only), self.status(owned))

    def test_a_process_that_never_registered_does_not_claim_the_registry_entry(self):
        hermes_switchyard.reset_runtime_status()
        report = self.report(f"{COMPUTER_USE_TOOLSET},{PLUGIN_TOOLSET}")
        for name, state in report["tools"].items():
            self.assertIs(state["registered"], False, name)
            self.assertEqual(state["reason"], "owned_by_another_registration", name)

    def test_a_failed_availability_check_is_reported_even_when_the_toolset_is_selected(self):
        pin = f"{COMPUTER_USE_TOOLSET},{PLUGIN_TOOLSET}"
        for check in (lambda: False, mock.Mock(side_effect=RuntimeError("probe failed"))):
            with self.subTest(check=check):
                self.hermes.entries["jev_computer_use"].check_fn = check
                state = self.report(pin)["tools"]["jev_computer_use"]
                self.assertIs(state["registered"], True)
                self.assertIs(state["callable"], False)
                self.assertEqual(state["reason"], "availability_check_failed")

    def test_an_unexplained_absence_is_reported_rather_than_hidden(self):
        self.hermes.hidden.add("jev_assess")
        report = self.report(f"{COMPUTER_USE_TOOLSET},{PLUGIN_TOOLSET}")
        state = report["tools"]["jev_assess"]
        self.assertIs(state["callable"], False)
        self.assertEqual(state["reason"], "not_in_catalog")
        self.assertEqual(self.status(report), "tools_not_callable")

    def test_status_is_ready_only_when_every_tool_is_callable_and_a_credential_exists(self):
        healthy = self.report(f"{COMPUTER_USE_TOOLSET},{PLUGIN_TOOLSET}")
        self.assertEqual(self.status(healthy, credential=True), "ready")
        self.assertEqual(self.status(healthy, credential=False), "credential_required")
        # A tool problem outranks a missing credential: fixing the credential alone would not help.
        self.assertEqual(self.status(self.report("terminal"), credential=False), "tools_not_callable")

    def test_missing_evidence_is_unverified_and_never_ready(self):
        no_registry = SimpleNamespace(
            registry=None, get_tool_definitions=None, resolve_toolset=None, validate_toolset=None, default_selection=None
        )
        report = hermes_switchyard._tool_exposure_report(None, seams=no_registry)
        self.assertEqual(report["evidence"], "unavailable")
        self.assertEqual(report["unavailable_reason"], "hermes_registry_unavailable")
        for state in report["tools"].values():
            self.assertIsNone(state["registered"])
            self.assertIsNone(state["callable"])
        self.assertEqual(self.status(report, credential=True), "exposure_unverified")
        self.assertEqual(self.status(report, credential=False), "credential_required")

        seams = self.hermes.seams()
        seams.get_tool_definitions = None
        registry_only = hermes_switchyard._tool_exposure_report("terminal", seams=seams)
        self.assertEqual(registry_only["evidence"], "registry_only")
        self.assertEqual(registry_only["unavailable_reason"], "hermes_catalog_unavailable")
        self.assertTrue(all(state["registered"] is True for state in registry_only["tools"].values()))
        self.assertTrue(all(state["callable"] is None for state in registry_only["tools"].values()))
        self.assertEqual(self.status(registry_only), "exposure_unverified")

        seams = self.hermes.seams()
        seams.default_selection = mock.Mock(side_effect=RuntimeError("resolver moved"))
        self.assertEqual(
            hermes_switchyard._tool_exposure_report(None, seams=seams)["unavailable_reason"], "selection_unresolved"
        )
        seams = self.hermes.seams()
        seams.get_tool_definitions = mock.Mock(side_effect=RuntimeError("builder failed"))
        failed = hermes_switchyard._tool_exposure_report("terminal", seams=seams)
        self.assertEqual(failed["unavailable_reason"], "catalog_query_failed")
        self.assertEqual(self.status(failed), "exposure_unverified")

    def test_a_missing_hermes_runtime_degrades_to_unverified(self):
        blocked = {name: None for name in ("tools", "tools.registry", "model_tools", "toolsets")}
        with mock.patch.dict(sys.modules, blocked):
            report = hermes_switchyard._tool_exposure_report("terminal")
        self.assertEqual(report["evidence"], "unavailable")
        self.assertEqual(report["unavailable_reason"], "hermes_registry_unavailable")

    def test_a_hermes_without_the_tool_search_keyword_still_answers(self):
        self.hermes.reject_tool_search_keyword = True
        report = self.report(f"{COMPUTER_USE_TOOLSET},{PLUGIN_TOOLSET}")
        self.assertEqual(report["evidence"], "hermes_tool_definitions")
        self.assertTrue(all(state["callable"] is True for state in report["tools"].values()))

    def test_explicit_pins_are_parsed_and_typos_are_named(self):
        report = self.report(" computer_use , terminal ,, ")
        self.assertEqual(report["selection"]["source"], "explicit_toolsets")
        self.assertEqual(report["selection"]["enabled_toolsets"], ["computer_use", "terminal"])
        self.assertEqual(report["selection"]["unknown_toolsets"], [])
        typo = self.report("computer-use")
        self.assertEqual(typo["selection"]["unknown_toolsets"], ["computer-use"])
        self.assertTrue(all(state["callable"] is False for state in typo["tools"].values()))

    def test_without_a_pin_the_hermes_default_selection_is_evaluated_and_labelled(self):
        for blank in (None, "", "   "):
            report = self.report(blank)
            self.assertEqual(report["selection"]["source"], "platform_default")
            self.assertEqual(report["selection"]["enabled_toolsets"], self.hermes.default_selection[1])
        self.hermes.default_selection = ("coding_posture", ["terminal"])
        report = self.report(None)
        self.assertEqual(report["selection"]["source"], "coding_posture")
        self.assertTrue(all(state["callable"] is False for state in report["tools"].values()))


    def test_a_globally_disabled_toolset_is_not_callable_even_when_it_is_pinned(self):
        self.hermes.disabled = [PLUGIN_TOOLSET]
        report = self.report(f"{COMPUTER_USE_TOOLSET},{PLUGIN_TOOLSET}")
        for name, state in report["tools"].items():
            self.assertIs(state["registered"], True, name)
            self.assertIs(state["callable"], False, name)
            self.assertEqual(state["reason"], "toolset_disabled", name)
        self.assertEqual(report["selection"]["disabled_toolsets"], [PLUGIN_TOOLSET])
        self.assertEqual(self.status(report), "tools_not_callable")

    def test_disabling_hermes_computer_use_toolset_leaves_jev_computer_use_callable(self):
        self.hermes.disabled = [COMPUTER_USE_TOOLSET]
        report = self.report(f"{COMPUTER_USE_TOOLSET},{PLUGIN_TOOLSET}")
        self.assertTrue(all(state["callable"] is True for state in report["tools"].values()))
        self.assertEqual(self.status(report), "ready")

    def test_suppression_outranks_a_missing_selection(self):
        # Adding the toolset to the pin cannot help while the configured list names it.
        self.hermes.disabled = [PLUGIN_TOOLSET]
        report = self.report("terminal")
        self.assertEqual(report["tools"]["jev_assess"]["reason"], "toolset_disabled")
        self.assertEqual(report["tools"]["jev_computer_use"]["reason"], "toolset_disabled")

    def test_the_default_selection_honors_the_disabled_list_too(self):
        self.hermes.disabled = [PLUGIN_TOOLSET]
        state = self.report(None)["tools"]["jev_computer_use"]
        self.assertIs(state["callable"], False)
        self.assertEqual(state["reason"], "toolset_disabled")

    def test_the_catalog_builder_receives_the_configured_disabled_list(self):
        self.hermes.disabled = ["memory", COMPUTER_USE_TOOLSET]
        self.report("terminal")
        self.assertEqual(self.hermes.catalog_calls[-1]["disabled"], ["memory", COMPUTER_USE_TOOLSET])

    def test_an_unreadable_disabled_list_is_never_assumed_empty(self):
        seams = self.hermes.seams()
        seams.disabled_toolsets = mock.Mock(side_effect=RuntimeError("config unreadable"))
        report = hermes_switchyard._tool_exposure_report("terminal", seams=seams)
        self.assertEqual(report["unavailable_reason"], "selection_unresolved")
        self.assertTrue(all(state["callable"] is None for state in report["tools"].values()))
        self.assertEqual(self.status(report), "exposure_unverified")


class StatusCommandTests(unittest.TestCase):
    """The operator-facing command must carry the registered-versus-callable distinction."""

    def setUp(self):
        hermes_switchyard.reset_runtime_status()
        self.addCleanup(hermes_switchyard.reset_runtime_status)
        self.hermes = _StandInHermes()
        with mock.patch.object(hermes_switchyard, "_secret", return_value=""):
            hermes_switchyard.register(_PluginContext(self.hermes))

    def run_status(self, *, json_output, toolsets=None, credential=True, check=False,
                   browser=False, diagnostic=None, browser_error=False, present=None):
        args = SimpleNamespace(
            switchyard_command="status", json_output=json_output, toolsets=toolsets,
            check=check, browser=browser,
        )
        stored_value = PLACEHOLDER_CREDENTIAL if credential else ""
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(
                hermes_switchyard, "_secret", return_value=stored_value,
                side_effect=self.keys(*present) if present is not None else None,
            ))
            stack.enter_context(mock.patch.object(hermes_switchyard, "_load_hermes_seams", return_value=self.hermes.seams()))
            stack.enter_context(mock.patch.object(
                hermes_switchyard.legacy_cleanup, "status_warnings", return_value=["Synthetic legacy warning."]
            ))
            guards = [stack.enter_context(mock.patch(target, side_effect=AssertionError("unexpected side effect")))
                      for target in (
                          "hermes_switchyard.DecisionClient", "socket.create_connection", "socket.socket.connect",
                          "socket.socket.connect_ex", "hermes_switchyard.ensure_platform_toolsets",
                          "pathlib.Path.write_text", "pathlib.Path.write_bytes",
                      )]
            writes = []

            def read_only_open(original):
                def guarded(file, mode="r", *args, **kwargs):
                    if any(flag in mode for flag in "wax+"):
                        writes.append(str(file))
                        raise AssertionError("status must not write configuration")
                    return original(file, mode, *args, **kwargs)
                return guarded

            import builtins
            stack.enter_context(mock.patch("builtins.open", side_effect=read_only_open(builtins.open)))
            stack.enter_context(mock.patch("io.open", side_effect=read_only_open(io.open)))
            probe = stack.enter_context(mock.patch.object(
                hermes_switchyard.browser_use, "probe_browser_startup", return_value=diagnostic,
                side_effect=RuntimeError("private probe exception") if browser_error else None,
            ))
            stdout = stack.enter_context(mock.patch("sys.stdout", new_callable=io.StringIO))
            code = hermes_switchyard._cli_handler(args)
            for guard in guards:
                guard.assert_not_called()
            self.assertEqual(writes, [])
            self.assertEqual(probe.call_count, int(browser))
        return code, stdout.getvalue()

    def test_check_matrix_preserves_default_exits_and_output(self):
        cases = (
            ("ready", "ready"), ("unregistered", "tools_not_registered"),
            ("pin", "tools_not_callable"), ("disabled", "tools_not_callable"),
            ("keyless", "credential_required"), ("wrong_key", "credential_required"),
            ("invalid_provider", "tools_not_callable"), ("no_catalog", "exposure_unverified"),
            ("report_error", "exposure_unverified"),
        )
        for scenario, expected in cases:
            for json_output in (False, True):
                with self.subTest(scenario=scenario, json_output=json_output), ExitStack() as stack:
                    settings = {"jev_provider": "not-a-provider"} if scenario == "invalid_provider" else (
                        {"jev_provider": "openrouter"} if scenario == "wrong_key" else {}
                    )
                    self.register_with(settings)
                    if scenario == "unregistered":
                        del self.hermes.entries["jev_assess"]
                    if scenario == "disabled":
                        self.hermes.disabled = [PLUGIN_TOOLSET]
                    if scenario == "no_catalog":
                        stack.enter_context(mock.patch.object(self.hermes, "get_tool_definitions", None))
                    if scenario == "report_error":
                        stack.enter_context(mock.patch.object(
                            hermes_switchyard, "_tool_exposure_report", side_effect=RuntimeError("private report exception")
                        ))
                    def run(check):
                        return self.run_status(
                            json_output=json_output, toolsets="terminal" if scenario == "pin" else None,
                            credential=scenario != "keyless", check=check,
                            present=("typesafe",) if scenario == "wrong_key" else None,
                        )
                    default_code, default_output = run(False)
                    code, output = run(True)
                    self.assertEqual(default_code, 0)
                    self.assertEqual(code, 0 if expected == "ready" else 1)
                    self.assertEqual(output, default_output)
                    self.assertEqual(json.loads(output)["status"] if json_output else output.split()[2], expected)
                    self.assertNotIn(PLACEHOLDER_CREDENTIAL, output)
                    self.assertNotIn("private report exception", output)

    def test_check_fails_closed_for_missing_or_unknown_status(self):
        for status in (None, "", "future_status"):
            for json_output in (False, True):
                with self.subTest(status=status, json_output=json_output), mock.patch.object(
                    hermes_switchyard, "_overall_status", return_value=status
                ):
                    default_code, default_output = self.run_status(json_output=json_output)
                    code, output = self.run_status(json_output=json_output, check=True)
                    self.assertEqual((default_code, code), (0, 1))
                    self.assertEqual(output, default_output)

    def test_check_requested_browser_matrix_and_output_equality(self):
        cases = (
            ({"outcome": "started"}, False, True, 0),
            ({"outcome": "started", "fallback_used": True}, False, True, 0),
            ({"outcome": "failed"}, False, True, 1),
            (None, True, True, 1), (None, False, True, 1),
            ({}, False, True, 1), ({"outcome": "unknown"}, False, True, 1),
            ({"outcome": "started"}, False, False, 1),
        )
        for diagnostic, error, credential, expected in cases:
            for json_output in (False, True):
                with self.subTest(diagnostic=diagnostic, error=error, credential=credential, json_output=json_output):
                    def run(check):
                        return self.run_status(
                            json_output=json_output, browser=True, diagnostic=diagnostic,
                            browser_error=error, credential=credential, check=check,
                        )
                    default_code, default_output = run(False)
                    code, output = run(True)
                    self.assertEqual((default_code, code), (0, expected))
                    self.assertEqual(output, default_output)
                    self.assertNotIn("private probe exception", output)

    def test_check_parser_and_invalid_usage(self):
        parser = argparse.ArgumentParser()
        hermes_switchyard._setup_cli(parser)
        for flags in ([], ["--json"], ["--toolsets", "computer_use,hermes_switchyard"],
                      ["--json", "--toolsets", "computer_use,hermes_switchyard", "--browser"]):
            with self.subTest(flags=flags):
                self.assertTrue(parser.parse_args(["status", "--check", *flags]).check)
                self.assertFalse(parser.parse_args(["status", *flags]).check)
        for flags in (["--unknown"], ["--check", "--unknown"], ["--check", "--toolsets"]):
            with self.subTest(flags=flags), mock.patch("sys.stderr", new_callable=io.StringIO):
                with self.assertRaises(SystemExit) as caught:
                    parser.parse_args(["status", *flags])
                self.assertEqual(caught.exception.code, 2)

    def test_json_status_reports_registration_and_exposure_per_tool(self):
        code, output = self.run_status(json_output=True, toolsets="terminal")
        self.assertEqual(code, 0)
        payload = json.loads(output)
        self.assertEqual(payload["status"], "tools_not_callable")
        self.assertEqual(payload["plugin_version"], _manifest_version())
        exposure = payload["tool_exposure"]
        self.assertEqual(exposure["selection"]["enabled_toolsets"], ["terminal"])
        self.assertEqual(set(exposure["tools"]), set(TOOL_TOOLSETS))
        for name, state in exposure["tools"].items():
            self.assertIs(state["registered"], True, name)
            self.assertIs(state["callable"], False, name)
            self.assertEqual(state["expected_toolset"], TOOL_TOOLSETS[name], name)

    def test_json_status_is_ready_for_the_documented_composition(self):
        for settings in ({}, {"computer_use_enabled": True}):
            with self.subTest(settings=settings):
                self.register_with(settings)
                code, output = self.run_status(json_output=True, toolsets=PLUGIN_TOOLSET)
                self.assertEqual(code, 0)
                payload = json.loads(output)
                self.assertEqual(payload["status"], "ready")
                self.assertIs(
                    payload["tool_exposure"]["tools"]["jev_computer_use"]["callable"], bool(settings)
                )

    def test_text_status_names_each_failing_tool_and_its_reason(self):
        code, output = self.run_status(json_output=False, toolsets="terminal")
        self.assertEqual(code, 0)
        self.assertNotIn("Hermes Switchyard: ready", output)
        for name in TOOL_TOOLSETS:
            self.assertRegex(
                output, rf"{name}: registered but NOT in the session's callable catalog \(toolset_not_selected\)"
            )
        self.assertIn("computer_use_enabled", output)
        self.assertIn(PLUGIN_TOOLSET, output)

    def test_text_status_keeps_the_credential_hint_alongside_a_tool_problem(self):
        _code, output = self.run_status(json_output=False, toolsets="terminal", credential=False)
        self.assertIn("tools_not_callable", output)
        self.assertIn("hermes switchyard setup --provider typesafe", output)

    def test_text_status_reports_registration_failures_distinctly(self):
        del self.hermes.entries["jev_assess"]
        _code, output = self.run_status(json_output=False, toolsets=PLUGIN_TOOLSET)
        self.assertIn("tools_not_registered", output)
        self.assertIn("jev_assess: NOT registered by this plugin (not_registered)", output)

    def test_a_fault_while_building_the_report_does_not_hide_the_rest_of_status(self):
        with mock.patch.object(hermes_switchyard, "_tool_exposure_report", side_effect=RuntimeError("bug")):
            code, output = self.run_status(json_output=True)
        self.assertEqual(code, 0)
        payload = json.loads(output)
        self.assertEqual(payload["tool_exposure"]["unavailable_reason"], "exposure_report_failed")
        self.assertEqual(payload["status"], "exposure_unverified")
        self.assertIs(payload["network"], False)

    def test_the_status_command_accepts_a_toolsets_pin_like_hermes_chat(self):
        parser = argparse.ArgumentParser()
        hermes_switchyard._setup_cli(parser)
        pinned = parser.parse_args(["status", "--json", "--toolsets", "computer_use,hermes_switchyard"])
        self.assertEqual(pinned.toolsets, "computer_use,hermes_switchyard")
        self.assertTrue(pinned.json_output)
        self.assertIsNone(parser.parse_args(["status"]).toolsets)


    def register_with(self, settings):
        hermes_switchyard.reset_runtime_status()
        self.hermes = _StandInHermes()
        with mock.patch.object(hermes_switchyard, "_secret", return_value=""):
            hermes_switchyard.register(_PluginContext(self.hermes, settings))

    @staticmethod
    def keys(*present):
        """Return a stand-in for the secret lookup that only knows the named providers' keys."""
        def lookup(provider="auto"):
            order = {"typesafe": ("typesafe",), "openrouter": ("openrouter",), "auto": ("typesafe", "openrouter")}[provider]
            return PLACEHOLDER_CREDENTIAL if any(name in present for name in order) else ""
        return lookup

    def status_output(self, present, *, json_output=True):
        args = SimpleNamespace(
            switchyard_command="status", json_output=json_output, toolsets=f"{COMPUTER_USE_TOOLSET},{PLUGIN_TOOLSET}"
        )
        with mock.patch.object(hermes_switchyard, "_secret", side_effect=self.keys(*present)), \
             mock.patch.object(hermes_switchyard, "_load_hermes_seams", return_value=self.hermes.seams()), \
             mock.patch("sys.stdout", new_callable=io.StringIO) as stdout:
            self.assertEqual(hermes_switchyard._cli_handler(args), 0)
        return json.loads(stdout.getvalue()) if json_output else stdout.getvalue()

    def test_readiness_follows_the_key_of_the_provider_the_route_uses(self):
        cases = (
            ({"jev_provider": "openrouter"}, ("typesafe",), "credential_required", "openrouter"),
            ({"jev_provider": "openrouter"}, ("openrouter",), "ready", "openrouter"),
            ({"jev_provider": "typesafe"}, ("openrouter",), "credential_required", "typesafe"),
            ({"jev_provider": "typesafe"}, ("typesafe",), "ready", "typesafe"),
            ({}, ("openrouter",), "ready", "openrouter"),
            ({}, ("typesafe", "openrouter"), "ready", "typesafe"),
            ({}, (), "credential_required", "openrouter"),
        )
        for settings, present, expected_status, expected_provider in cases:
            with self.subTest(settings=settings, present=present):
                self.register_with(settings)
                payload = self.status_output(present)
                self.assertEqual(payload["status"], expected_status)
                self.assertEqual(payload["effective_provider"], expected_provider)
                self.assertEqual(
                    payload["credential_presence"], {name: name in present for name in ("typesafe", "openrouter")}
                )

    def test_the_setup_hint_names_the_provider_whose_key_is_missing(self):
        self.register_with({"jev_provider": "openrouter"})
        text = self.status_output(("typesafe",), json_output=False)
        self.assertIn("credential_required", text)
        self.assertIn("hermes switchyard setup --provider openrouter", text)
        self.assertNotIn("Hermes Switchyard: ready", text)

    def test_with_no_key_at_all_the_setup_hint_keeps_the_default_provider(self):
        self.register_with({})
        self.assertIn("hermes switchyard setup --provider typesafe", self.status_output((), json_output=False))

    def test_an_invalid_route_leaves_the_effective_provider_unknown(self):
        self.register_with({"jev_provider": "not-a-provider"})
        payload = self.status_output(("typesafe",))
        self.assertIsNone(payload["effective_provider"])
        self.assertEqual(payload["status"], "tools_not_callable")
        state = payload["tool_exposure"]["tools"]["jev_assess"]
        self.assertEqual(state["reason"], "availability_check_failed")


def _hermes_environment(home: Path) -> dict[str, str]:
    """Return an environment that points Hermes at a disposable home and nothing else."""
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("HERMES_") and key not in {"OPENROUTER_API_KEY", "TYPESAFE_API_KEY", "PYTHONHOME"}
    }
    environment.update(
        HERMES_HOME=str(home),
        HERMES_BUNDLED_PLUGINS=str(home / "bundled-plugins"),
        HERMES_ENABLE_PROJECT_PLUGINS="0",
        HERMES_DISABLE_LAZY_INSTALLS="1",
        HERMES_SKIP_UPDATE_CHECK="1",
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONUTF8="1",
        PYTHONIOENCODING="utf-8",
    )
    return environment


_HERMES_IMPORT_PROBE = ("hermes_cli.main", "model_tools", "toolsets", "tools.registry")


def _can_import_hermes(python: str, extra_environment: dict[str, str]) -> str | None:
    """Return None when the interpreter imports Hermes, otherwise a short reason."""
    if python == sys.executable and not extra_environment and all(
        name in sys.modules for name in _HERMES_IMPORT_PROBE
    ):
        # This interpreter has already imported every probed module, so a cold child that
        # repeats the same imports would prove nothing new.
        return None
    with tempfile.TemporaryDirectory(prefix="switchyard-import-", ignore_cleanup_errors=True) as scratch:
        home = Path(scratch)
        environment = _hermes_environment(home)
        environment.update(extra_environment)
        try:
            completed = subprocess.run(
                [python, "-c", "import " + ", ".join(_HERMES_IMPORT_PROBE)],
                env=environment,
                cwd=scratch,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return f"{type(exc).__name__} while starting the interpreter"
    if completed.returncode != 0:
        lines = completed.stderr.strip().splitlines()
        return f"import failed ({lines[-1] if lines else 'no error output'})"
    return None


def _hermes_source_roots() -> list[Path]:
    """Return candidate Hermes source checkouts: an explicit one, then the default install location."""
    roots = []
    configured = os.environ.get("SWITCHYARD_HERMES_ROOT")
    if configured:
        roots.append(Path(configured))
    home = os.environ.get("HERMES_HOME")
    roots.append((Path(home) if home else Path.home() / ".hermes") / "hermes-agent")
    return roots


def _hermes_runner() -> tuple[str, dict[str, str]] | str:
    """Return (python, extra environment) that can import Hermes, or the reason none can."""
    reasons = []
    problem = _can_import_hermes(sys.executable, {})
    if problem is None:
        return sys.executable, {}
    reasons.append(f"the current interpreter cannot import it: {problem}")
    for root in _hermes_source_roots():
        if not root.is_dir():
            reasons.append("a candidate Hermes source checkout does not exist")
            continue
        for folder in (".venv", "venv"):
            for relative in ("bin/python", "Scripts/python.exe"):
                candidate = root / folder / relative
                if not candidate.is_file():
                    continue
                problem = _can_import_hermes(str(candidate), {"PYTHONPATH": str(root)})
                if problem is None:
                    return str(candidate), {"PYTHONPATH": str(root)}
                reasons.append(f"a Hermes checkout interpreter cannot import it: {problem}")
    reasons.append("set SWITCHYARD_HERMES_ROOT to a Hermes source checkout with its own virtual environment")
    return "; ".join(reasons)


class HermesRunnerDiscoveryTests(unittest.TestCase):
    def test_a_missing_runtime_yields_an_explicit_reason_not_a_silent_pass(self):
        with mock.patch(f"{__name__}._can_import_hermes", return_value="import failed (nothing installed)"), \
             mock.patch(f"{__name__}._hermes_source_roots", return_value=[]):
            outcome = _hermes_runner()
        self.assertIsInstance(outcome, str)
        self.assertIn("current interpreter", outcome)
        self.assertIn("SWITCHYARD_HERMES_ROOT", outcome)


class RealHermesExposureTests(unittest.TestCase):
    """Load the plugin through Hermes' real loader and CLI, then compare with Hermes' own catalog."""

    runner: tuple[str, dict[str, str]]

    # Read-only ``status`` commands that run against the unmodified default profile (opt-in
    # computer use only, no extra configuration, no shadows, no catalog fault) share one cold
    # Hermes process per credential value. Each tuple is one ``hermes switchyard`` command;
    # ``_default_command`` builds the exact argument list, so a test finds its answer by the
    # arguments it would otherwise have launched with.
    _DEFAULT_PIN = f"{COMPUTER_USE_TOOLSET},{PLUGIN_TOOLSET}"
    _DEFAULT_PROBES = {
        False: {
            "pins": ("terminal", PLUGIN_TOOLSET, f"{COMPUTER_USE_TOOLSET},terminal", _DEFAULT_PIN, "computer-use"),
            "checked_pins": (_DEFAULT_PIN,),
            "unpinned": True,
            "default_catalog": False,
        },
        True: {
            "pins": ("terminal", _DEFAULT_PIN),
            "checked_pins": ("terminal", _DEFAULT_PIN),
            "unpinned": True,
            "default_catalog": True,
        },
    }
    _default_probes: dict

    @staticmethod
    def _default_command(pin=None, *, check=False):
        return ("status", "--json", *(("--check",) if check else ()), *(("--toolsets", pin) if pin else ()))

    @classmethod
    def _default_commands(cls, credential):
        spec = cls._DEFAULT_PROBES[credential]
        commands = [cls._default_command()] if spec["unpinned"] else []
        commands += [cls._default_command(pin) for pin in spec["pins"]]
        commands += [cls._default_command(pin, check=True) for pin in spec["checked_pins"]]
        return list(dict.fromkeys(commands))

    @classmethod
    def _shared_default_probe(cls, *, credential):
        """Launch each default-profile probe once per class run and reuse its answers.

        One cold Hermes process runs every read-only status command and builds every catalog
        that the default profile with this ``credential`` value needs. Stateful scenarios
        (``ensure-toolsets``), custom configuration, shadows, settings, a disabled computer
        use opt-in, and the injected catalog fault never come through here.
        """
        if credential not in cls._default_probes:
            spec = cls._DEFAULT_PROBES[credential]
            commands = cls._default_commands(credential)
            launch = cls._launch_hermes(
                credential=credential, catalog_pins=spec["pins"], catalog_default=spec["default_catalog"],
                commands=[list(command) for command in commands],
            )
            cls._default_probes[credential] = (launch, commands)
        return cls._default_probes[credential]

    def run_default_hermes(self, pin=None, *, credential=False, check=False, expect_exit=0):
        """Answer one read-only default-profile status command from the shared probe."""
        launch, commands = self._shared_default_probe(credential=credential)
        index = commands.index(self._default_command(pin, check=check))
        return self._finish_hermes(launch, expect_exit=expect_exit, index=index)

    @classmethod
    def setUpClass(cls):
        cls._default_probes = {}
        outcome = _hermes_runner()
        if isinstance(outcome, str):
            message = f"Hermes runtime is not importable, so the real-loader exposure checks did not run: {outcome}"
            if os.environ.get("SWITCHYARD_REQUIRE_HERMES") == "1":
                raise AssertionError(message)
            raise unittest.SkipTest(message)
        cls.runner = outcome

    @classmethod
    def tearDownClass(cls):
        cls._default_probes.clear()

    def run_hermes(self, *, expect_exit=0, parse_status=True, **launch):
        """Run a hermes switchyard command for real and return plugin/Hermes answers.

        ``computer_use`` opts in to ``jev_computer_use`` so every tool can reach the catalog;
        pass False to check a default install.

        When ``retain_home`` is true, the disposable HERMES_HOME is retained until test cleanup and returned as ``.home`` so a follow-up call can pass ``home=`` and reuse it.
        When ``home`` is provided, the existing profile is reused (plugin files not rewritten).
        """
        return self._finish_hermes(self._launch_hermes(**launch), expect_exit=expect_exit,
                                   parse_status=parse_status)

    def run_hermes_concurrently(self, calls):
        """Start independent ``run_hermes`` calls together; return launches in input order.

        Each call keeps its own disposable HERMES_HOME, scenario, and process, exactly as a
        sequential ``run_hermes`` would. Only the cold process starts overlap: every assertion
        runs afterwards on the test thread through ``_finish_hermes``.

        Every retained home is registered for cleanup before this returns or raises, so a
        failing sibling launch or an early assertion on another launch cannot leak one.
        """
        # Under the parallel runner every worker already owns a core, so nested launches run
        # one at a time there; a standalone run overlaps up to four cold Hermes starts.
        try:
            outer = int(os.environ.get("SWITCHYARD_PARALLEL_WORKERS") or 0)
        except ValueError:
            outer = 0
        cap = 1 if outer > 1 else 4
        workers = max(1, min(len(calls), cap, os.cpu_count() or 2))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(self._launch_hermes, **call) for call in calls]
        # Leaving the executor waits for every future, so each result is final here.
        launches, first_error = [], None
        for future in futures:
            error = future.exception()
            if error is not None:
                first_error = first_error or error
                continue
            launch = future.result()
            self._adopt_retained_home(launch)
            launches.append(launch)
        if first_error is not None:
            raise first_error
        return launches

    def _adopt_retained_home(self, launch):
        """Register a launch's retained home for test cleanup once (test thread only)."""
        if launch.retained is not None:
            self.addCleanup(launch.retained.cleanup)
            launch.retained = None

    @classmethod
    def _launch_hermes(cls, *, pin=None, catalog_pins=(), catalog_default=False, credential=False,
                       settings=None, extra_config="", shadows=(), command=None, home=None,
                       retain_home=False, catalog_error=False, computer_use=True, commands=None):
        """Run the probe in a disposable Hermes home and return its raw answer without asserting.

        ``commands`` lists several read-only ``hermes switchyard`` argument lists to run in
        order inside the same probe process; read each answer with ``_finish_hermes(index=)``.

        This is safe to call from a worker thread: it touches no test state, and a retained
        home is handed back for ``_finish_hermes`` to register for cleanup.
        """
        python, extra_environment = cls.runner
        owns_temp = home is None
        scratch_ctx = tempfile.TemporaryDirectory(prefix="switchyard-exposure-", ignore_cleanup_errors=True) if owns_temp else None
        retained = None
        try:
            if owns_temp:
                scratch = scratch_ctx.__enter__()
                base = Path(scratch)
                home = base / "home"
                plugin = home / "plugins" / "hermes-switchyard"
                plugin.mkdir(parents=True)
                (home / "bundled-plugins").mkdir()
                for name in ("plugin.yaml", "__init__.py", "after-install.md"):
                    shutil.copy2(ROOT / name, plugin / name)
                shutil.copytree(
                    ROOT / "hermes_switchyard", plugin / "hermes_switchyard",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
                )
                config = "plugins:\n  enabled:\n    - hermes-switchyard\n"
                settings = {**({"computer_use_enabled": "true"} if computer_use else {}), **(settings or {})}
                if settings:
                    config += "  entries:\n    hermes-switchyard:\n      settings:\n"
                    config += "".join(f"        {key}: {value}\n" for key, value in settings.items())
                (home / "config.yaml").write_text(config + extra_config, encoding="utf-8")
            else:
                home = Path(home)
                base = home.parent
            if command is None:
                argv = ["switchyard", "status", "--json"] + (["--toolsets", pin] if pin else [])
            else:
                argv = ["switchyard", *command]
                if pin is not None:
                    argv.extend(["--toolsets", pin])
            scenario = {
                "argv": argv,
                **({"commands": [["switchyard", *entry] for entry in commands]} if commands else {}),
                "credential_present": credential,
                "shadow_registrations": [{"name": name, "toolset": toolset} for name, toolset in shadows],
                "catalog_selections": {pin_name: pin_name.split(",") for pin_name in catalog_pins},
                "catalog_default": catalog_default,
                "tool_names": sorted(TOOL_TOOLSETS),
                "result_path": str(base / "result.json"),
            }
            scenario_path = base / "scenario.json"
            scenario_path.write_text(json.dumps(scenario), encoding="utf-8")
            environment = _hermes_environment(home)
            environment.update(extra_environment)
            probe_command = [python, str(PROBE), str(scenario_path)]
            if catalog_error:
                # Keep the real loader and CLI: fail only the catalog builder used by status.
                # Deny networking before patch() imports model_tools and discovers plugins.
                wrapper = (
                    "import runpy, socket, sys; from unittest.mock import patch; "
                    "sys.argv = sys.argv[1:]; probe = runpy.run_path(sys.argv[0]); "
                    "socket.create_connection = probe['_deny_network']; "
                    "socket.socket.connect = probe['_deny_network']; "
                    "socket.socket.connect_ex = probe['_deny_network']; "
                    "\nwith patch('model_tools.get_tool_definitions', side_effect=RuntimeError('synthetic catalog failure')):"
                    "\n    raise SystemExit(probe['main']())\n"
                )
                probe_command = [python, "-c", wrapper, str(PROBE), str(scenario_path)]
            completed = subprocess.run(
                probe_command,
                env=environment, cwd=str(base), capture_output=True, encoding="utf-8", errors="replace",
                timeout=300,
            )
            result = None
            if completed.returncode == 0:
                result = json.loads((base / "result.json").read_text(encoding="utf-8"))
            if scratch_ctx is not None and retain_home:
                retained, scratch_ctx = scratch_ctx, None
        finally:
            if scratch_ctx is not None:
                scratch_ctx.cleanup()
        return SimpleNamespace(completed=completed, result=result, home=home, retained=retained)

    def _finish_hermes(self, launch, *, expect_exit=0, parse_status=True, index=None):
        """Assert on one launched probe and return plugin/Hermes answers (test thread only).

        ``index`` selects one answer of a multi-command launch; the catalogs, registry, and
        configuration answers are shared by every command of that launch.
        """
        self._adopt_retained_home(launch)
        completed = launch.completed
        if completed.returncode != 0:
            self.fail(f"probe failed with {completed.returncode}: {completed.stderr.strip()[-1500:]}")
        result = launch.result
        home = launch.home
        answer = result if index is None else result["commands"][index]
        self.assertEqual(answer["exit_code"], expect_exit, answer["stdout"])
        lines = answer["stdout"].strip().splitlines()
        status = None
        payload = None
        if parse_status:
            self.assertTrue(lines, "hermes switchyard status printed nothing")
            status = json.loads(lines[-1])
        elif lines:
            try:
                payload = json.loads(lines[-1])
            except json.JSONDecodeError:
                payload = None
        return SimpleNamespace(
            status=status,
            payload=payload,
            stdout=answer["stdout"],
            catalogs=result["catalogs"],
            registry=result["registry"],
            disabled=result["disabled_toolsets"],
            platform_toolsets=result.get("platform_toolsets"),
            exit_code=answer["exit_code"],
            home=home,
        )

    def assert_status_agrees_with_hermes(self, status, catalog_tools):
        exposure = status["tool_exposure"]
        self.assertEqual(exposure["evidence"], "hermes_tool_definitions", exposure)
        self.assertTrue(catalog_tools, "Hermes built an empty catalog, so the comparison would prove nothing")
        for name, state in exposure["tools"].items():
            self.assertIs(state["callable"], name in catalog_tools, f"{name}: status disagrees with Hermes' catalog")

    def test_the_real_loader_registers_every_declared_tool_under_its_documented_toolset(self):
        outcome = self.run_default_hermes()
        self.assertEqual(outcome.status["plugin_version"], _manifest_version())
        self.assertIs(outcome.status["plugin_loaded"], True)
        for name, toolset in TOOL_TOOLSETS.items():
            self.assertEqual(outcome.registry[name], {"toolset": toolset}, name)
            state = outcome.status["tool_exposure"]["tools"][name]
            self.assertIs(state["registered"], True, name)
            self.assertEqual(state["registry_toolset"], toolset, name)
        self.assertEqual(set(outcome.registry), _manifest_tools())

    def test_a_default_install_hides_jev_computer_use_and_is_ready(self):
        outcome = self.run_hermes(pin=PLUGIN_TOOLSET, catalog_pins=(PLUGIN_TOOLSET,), credential=True,
                                  computer_use=False)
        catalog = set(outcome.catalogs[PLUGIN_TOOLSET]["tools"])
        self.assert_status_agrees_with_hermes(outcome.status, catalog)
        self.assertNotIn("jev_computer_use", catalog)
        self.assertEqual(outcome.registry["jev_computer_use"], {"toolset": PLUGIN_TOOLSET})
        state = outcome.status["tool_exposure"]["tools"]["jev_computer_use"]
        self.assertIs(state["registered"], True)
        self.assertEqual(state["reason"], "opt_in_disabled")
        self.assertEqual(outcome.status["status"], "ready")

    def test_check_exit_codes_propagate_through_the_native_cli(self):
        pin = f"{COMPUTER_USE_TOOLSET},{PLUGIN_TOOLSET}"
        cases = (
            (pin, True, False, "ready", 0),
            (pin, False, False, "credential_required", 1),
            ("terminal", True, False, "tools_not_callable", 1),
            (pin, True, True, "exposure_unverified", 1),
        )
        checks = (False, True)
        # The cases on the unmodified default profile read their answers from the shared
        # default probes; only the injected catalog fault needs its own cold Hermes process,
        # which runs the status command without and then with --check. Every assertion stays
        # on the test thread in the original case and check order.
        launches = [
            self._launch_hermes(
                credential=credential, catalog_error=True,
                commands=[["status", "--json", *(["--check"] if check else []), "--toolsets", selected]
                          for check in checks],
            ) if catalog_error else None
            for selected, credential, catalog_error, _status, _exit in cases
        ]
        for (selected, credential, _error, expected_status, expected_exit), launch in zip(cases, launches):
            for index, check in enumerate(checks):
                with self.subTest(status=expected_status, check=check):
                    if launch is None:
                        outcome = self.run_default_hermes(
                            selected, credential=credential, check=check,
                            expect_exit=expected_exit if check else 0)
                    else:
                        outcome = self._finish_hermes(launch, expect_exit=expected_exit if check else 0, index=index)
                    self.assertEqual(outcome.status["status"], expected_status)
                    self.assertNotIn(PLACEHOLDER_CREDENTIAL, outcome.stdout)
                    self.assertNotIn("synthetic catalog failure", outcome.stdout)

    def test_explicit_toolset_pins_match_hermes_own_catalog(self):
        pins = (
            "terminal",
            PLUGIN_TOOLSET,
            f"{COMPUTER_USE_TOOLSET},terminal",
            f"{COMPUTER_USE_TOOLSET},{PLUGIN_TOOLSET}",
        )
        # The shared default probe answers every read-only pinned status and every catalog.
        for pin in pins:
            with self.subTest(pin=pin):
                outcome = self.run_default_hermes(pin)
                catalog = set(outcome.catalogs[pin]["tools"])
                self.assert_status_agrees_with_hermes(outcome.status, catalog)
                selected = set(pin.split(","))
                for name, state in outcome.status["tool_exposure"]["tools"].items():
                    self.assertIs(state["registered"], True, name)
                    self.assertIs(state["callable"], TOOL_TOOLSETS[name] in selected, name)
                    if not state["callable"]:
                        self.assertEqual(state["reason"], "toolset_not_selected", name)

    def test_registered_tools_that_a_pin_leaves_out_are_not_reported_ready(self):
        outcome = self.run_default_hermes("terminal", credential=True)
        catalog = set(outcome.catalogs["terminal"]["tools"])
        self.assertFalse(catalog & set(TOOL_TOOLSETS), "the pin was expected to leave every plugin tool out")
        self.assertEqual(set(outcome.registry), set(TOOL_TOOLSETS))
        self.assertTrue(all(entry is not None for entry in outcome.registry.values()))
        self.assertEqual(outcome.status["status"], "tools_not_callable")

    def test_the_documented_composition_is_ready_with_a_credential_and_needs_one(self):
        pin = f"{COMPUTER_USE_TOOLSET},{PLUGIN_TOOLSET}"
        ready = self.run_default_hermes(pin, credential=True)
        self.assertLessEqual(set(TOOL_TOOLSETS), set(ready.catalogs[pin]["tools"]))
        self.assertEqual(ready.status["status"], "ready")
        keyless = self.run_default_hermes(pin, credential=False)
        self.assertEqual(keyless.status["status"], "credential_required")
        self.assert_status_agrees_with_hermes(keyless.status, set(keyless.catalogs[pin]["tools"]))

    def test_the_default_selection_matches_hermes_own_catalog(self):
        outcome = self.run_default_hermes(credential=True)
        selection = outcome.status["tool_exposure"]["selection"]
        self.assertEqual(selection["source"], "platform_default")
        self.assertEqual(selection["enabled_toolsets"], outcome.catalogs["default"]["toolsets"])
        self.assert_status_agrees_with_hermes(outcome.status, set(outcome.catalogs["default"]["tools"]))

    def test_a_saved_toolset_list_that_declined_the_plugin_toolset_is_reported(self):
        offered = "browser, clarify, code_execution, computer_use, connections, cronjob, delegation, file, " \
                  "image_gen, memory, session_search, skills, terminal, todo, tts, vision, web"
        saved = offered
        extra = (
            f"platform_toolsets:\n  cli: [{saved}]\n"
            f"known_builtin_toolsets:\n  cli: [{offered}]\n"
            "known_plugin_toolsets:\n  cli: [computer_use, hermes_switchyard]\n"
        )
        outcome = self.run_hermes(catalog_default=True, credential=True, extra_config=extra)
        catalog = set(outcome.catalogs["default"]["tools"])
        self.assert_status_agrees_with_hermes(outcome.status, catalog)
        if catalog & set(TOOL_TOOLSETS):
            self.skipTest("this Hermes build keeps hermes_switchyard enabled for a saved list that declined it")
        tools = outcome.status["tool_exposure"]["tools"]
        for name in TOOL_TOOLSETS:
            self.assertIs(tools[name]["registered"], True, name)
            self.assertIs(tools[name]["callable"], False, name)
            self.assertEqual(tools[name]["reason"], "toolset_not_selected", name)
        self.assertEqual(outcome.status["status"], "tools_not_callable")

    def test_a_registration_another_owner_already_holds_is_a_registration_failure(self):
        outcome = self.run_hermes(credential=True, catalog_default=True, shadows=[("jev_computer_use", "stand_in_toolset")])
        owner_toolset = (outcome.registry["jev_computer_use"] or {}).get("toolset")
        state = outcome.status["tool_exposure"]["tools"]["jev_computer_use"]
        self.assertIs(state["registered"], owner_toolset == TOOL_TOOLSETS["jev_computer_use"])
        self.assert_status_agrees_with_hermes(outcome.status, set(outcome.catalogs["default"]["tools"]))
        if owner_toolset != "stand_in_toolset":
            self.skipTest("this Hermes build lets the plugin replace a tool another registration owns")
        self.assertEqual(state["reason"], "owned_by_another_registration")
        self.assertEqual(state["registry_toolset"], "stand_in_toolset")
        self.assertEqual(outcome.status["status"], "tools_not_registered")

    def test_a_failed_availability_check_is_reported_with_its_own_reason(self):
        pin = f"{COMPUTER_USE_TOOLSET},{PLUGIN_TOOLSET}"
        outcome = self.run_hermes(pin=pin, catalog_pins=(pin,), credential=True, settings={"jev_provider": "not-a-provider"})
        catalog = set(outcome.catalogs[pin]["tools"])
        self.assert_status_agrees_with_hermes(outcome.status, catalog)
        decision_tools = [name for name in TOOL_TOOLSETS if name != "jev_computer_use"]
        if catalog & set(decision_tools):
            self.skipTest("the invalid provider setting did not hide the decision tools in this Hermes build")
        tools = outcome.status["tool_exposure"]["tools"]
        for name in decision_tools:
            self.assertIs(tools[name]["registered"], True, name)
            self.assertEqual(tools[name]["reason"], "availability_check_failed", name)
        self.assertIs(tools["jev_computer_use"]["callable"], True)
        self.assertEqual(outcome.status["status"], "tools_not_callable")

    def test_a_misspelled_toolset_in_a_pin_is_named(self):
        outcome = self.run_default_hermes("computer-use")
        selection = outcome.status["tool_exposure"]["selection"]
        self.assertEqual(selection["unknown_toolsets"], ["computer-use"])
        self.assertTrue(all(not state["callable"] for state in outcome.status["tool_exposure"]["tools"].values()))
        self.assertFalse(set(outcome.catalogs["computer-use"]["tools"]) & set(TOOL_TOOLSETS))


    def test_a_globally_disabled_toolset_is_not_reported_callable_even_when_pinned(self):
        pin = f"terminal,{PLUGIN_TOOLSET}"
        extra = f"agent:\n  disabled_toolsets: [{PLUGIN_TOOLSET}]\n"
        outcome = self.run_hermes(pin=pin, catalog_pins=(pin,), credential=True, extra_config=extra)
        self.assertEqual(outcome.disabled, [PLUGIN_TOOLSET], "Hermes did not read the configured suppression list")
        catalog = set(outcome.catalogs[pin]["tools"])
        self.assert_status_agrees_with_hermes(outcome.status, catalog)
        if catalog & set(TOOL_TOOLSETS):
            self.skipTest("this Hermes build does not subtract agent.disabled_toolsets from a pinned selection")
        exposure = outcome.status["tool_exposure"]
        self.assertEqual(exposure["selection"]["disabled_toolsets"], [PLUGIN_TOOLSET])
        for name in TOOL_TOOLSETS:
            state = exposure["tools"][name]
            self.assertIs(state["registered"], True, name)
            self.assertIs(state["callable"], False, name)
            self.assertEqual(state["reason"], "toolset_disabled", name)
        self.assertEqual(outcome.status["status"], "tools_not_callable")

    def test_readiness_follows_the_key_of_the_provider_the_configured_route_uses(self):
        pin = f"{COMPUTER_USE_TOOLSET},{PLUGIN_TOOLSET}"
        # The probe supplies a TypeSafe key only, so an OpenRouter route has no key to use.
        mismatched_launch, matched_launch = self.run_hermes_concurrently([
            {"pin": pin, "catalog_pins": (pin,), "credential": True, "settings": {"jev_provider": "openrouter"}},
            {"pin": pin, "catalog_pins": (pin,), "credential": True, "settings": {"jev_provider": "typesafe"}},
        ])
        mismatched = self._finish_hermes(mismatched_launch)
        self.assert_status_agrees_with_hermes(mismatched.status, set(mismatched.catalogs[pin]["tools"]))
        self.assertEqual(mismatched.status["effective_provider"], "openrouter")
        self.assertEqual(mismatched.status["credential_presence"], {"typesafe": True, "openrouter": False})
        self.assertEqual(mismatched.status["status"], "credential_required")
        matched = self._finish_hermes(matched_launch)
        self.assertEqual(matched.status["effective_provider"], "typesafe")
        self.assertEqual(matched.status["status"], "ready")


    def test_ensure_toolsets_cli_seeds_defaults_and_exposes_required_toolsets(self):
        """Disposable HERMES_HOME: ensure-toolsets via real CLI, then status in the same home."""
        ensure = self.run_hermes(
            command=("ensure-toolsets", "--json"),
            catalog_default=True,
            credential=True,
            parse_status=False,
            expect_exit=0,
            retain_home=True,
        )
        self.assertIsInstance(ensure.payload, dict)
        self.assertTrue(ensure.payload.get("ok"), ensure.payload)
        cli = (ensure.platform_toolsets or {}).get("cli") or []
        self.assertIn(PLUGIN_TOOLSET, cli)
        # Seeded composite must keep ordinary CLI capabilities, not only the two required names.
        self.assertGreaterEqual(len(cli), 3, cli)
        default = ensure.catalogs["default"]["toolsets"]
        self.assertIn(PLUGIN_TOOLSET, default)
        # Reuse the same profile so status observes the persisted composition.
        status = self.run_hermes(
            catalog_default=True,
            credential=True,
            home=ensure.home,
        )
        selection = status.status["tool_exposure"]["selection"]
        self.assertEqual(selection["source"], "platform_default")
        for name in TOOL_TOOLSETS:
            self.assertIs(status.status["tool_exposure"]["tools"][name]["callable"], True, name)




class ConcurrentLaunchCleanupTests(unittest.TestCase):
    """``run_hermes_concurrently`` must hand every retained home to test cleanup."""

    def _case(self, outcomes):
        case = RealHermesExposureTests("run_hermes")

        def launch(*, index):
            outcome = outcomes[index]
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        case._launch_hermes = launch
        return case

    @staticmethod
    def _retained_launch():
        holder = tempfile.TemporaryDirectory(prefix="switchyard-exposure-test-")
        return SimpleNamespace(completed=None, result=None, home=Path(holder.name), retained=holder)

    def test_retained_homes_are_registered_when_a_sibling_launch_raises(self):
        first, last = self._retained_launch(), self._retained_launch()
        homes = [first.home, last.home]
        case = self._case([first, RuntimeError("synthetic launch failure"), last])
        with self.assertRaisesRegex(RuntimeError, "synthetic launch failure"):
            case.run_hermes_concurrently([{"index": index} for index in range(3)])
        self.assertIsNone(first.retained)
        self.assertIsNone(last.retained)
        self.assertTrue(all(home.is_dir() for home in homes))
        case.doCleanups()
        self.assertFalse(any(home.exists() for home in homes))

    def test_retained_homes_are_registered_before_any_assertion_runs(self):
        launches = [self._retained_launch(), self._retained_launch()]
        homes = [launch.home for launch in launches]
        case = self._case(launches)
        returned = case.run_hermes_concurrently([{"index": index} for index in range(2)])
        self.assertEqual(returned, launches)
        self.assertEqual(len(case._cleanups), 2)
        # Finishing a launch must not register its home a second time.
        case._adopt_retained_home(returned[0])
        self.assertEqual(len(case._cleanups), 2)
        case.doCleanups()
        self.assertFalse(any(home.exists() for home in homes))


class ToolsetCompositionTests(unittest.TestCase):
    """Issue #21: composition diagnostics and ensure-toolsets without widening."""

    def test_toolset_composition_names_required_toolsets_and_doctor_boundary(self):
        info = hermes_switchyard._toolset_composition()
        self.assertEqual(
            info["required_for_full_surface"],
            [PLUGIN_TOOLSET],
        )
        self.assertEqual(info["jev_computer_use_requires"], [PLUGIN_TOOLSET])
        self.assertEqual(info["decision_tools_require"], [PLUGIN_TOOLSET])
        self.assertIn("Plugin Doctor", info["plugin_doctor"])
        self.assertIn("callable exposure", info["plugin_doctor"])
        self.assertIn("powershell", info["windows_pin_example"].lower())

    def test_ensure_platform_toolsets_adds_only_required_names(self):
        holder = {"config": {"platform_toolsets": {"cli": ["terminal", "browser"]}}}

        def load_config():
            return copy.deepcopy(holder["config"])

        def save_config(config):
            holder["config"] = copy.deepcopy(config)

        fake_config = mock.Mock()
        fake_config.load_config = load_config
        fake_config.save_config = save_config
        with mock.patch.dict(
            "sys.modules",
            {"hermes_cli.config": fake_config, "hermes_cli": mock.Mock(config=fake_config)},
        ):
            result = hermes_switchyard.ensure_platform_toolsets()
        self.assertTrue(result["ok"])
        self.assertEqual(sorted(result["added"]), ["cli:hermes_switchyard"])
        self.assertEqual(
            holder["config"]["platform_toolsets"]["cli"],
            ["terminal", "browser", "hermes_switchyard"],
        )
        with mock.patch.dict(
            "sys.modules",
            {"hermes_cli.config": fake_config, "hermes_cli": mock.Mock(config=fake_config)},
        ):
            again = hermes_switchyard.ensure_platform_toolsets()
        self.assertTrue(again["ok"])
        self.assertEqual(again["added"], [])
        self.assertEqual(
            holder["config"]["platform_toolsets"]["cli"],
            ["terminal", "browser", "hermes_switchyard"],
        )

    def test_ensure_seeds_platform_default_when_cli_key_absent(self):
        holder = {"config": {}}

        def load_config():
            return copy.deepcopy(holder["config"])

        def save_config(config):
            holder["config"] = copy.deepcopy(config)

        fake_config = mock.Mock()
        fake_config.load_config = load_config
        fake_config.save_config = save_config
        fake_tools = mock.Mock()
        fake_tools._get_platform_tools = lambda config, platform: ["terminal", "file", "web"]
        with mock.patch.dict(
            "sys.modules",
            {
                "hermes_cli.config": fake_config,
                "hermes_cli": mock.Mock(config=fake_config, tools_config=fake_tools),
                "hermes_cli.tools_config": fake_tools,
            },
        ):
            result = hermes_switchyard.ensure_platform_toolsets()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["seeded_platforms"], ["cli"])
        self.assertEqual(
            holder["config"]["platform_toolsets"]["cli"],
            ["terminal", "file", "web", "hermes_switchyard"],
        )


    def test_ensure_seed_probe_ignores_disabled_toolsets(self):
        holder = {
            "config": {
                "agent": {"disabled_toolsets": ["web", "hermes_switchyard"]},
            }
        }
        probed = {}

        def load_config():
            return copy.deepcopy(holder["config"])

        def save_config(config):
            holder["config"] = copy.deepcopy(config)

        def get_platform_tools(config, platform):
            probed["disabled"] = copy.deepcopy((config.get("agent") or {}).get("disabled_toolsets"))
            return ["terminal", "file", "web"]

        fake_config = mock.Mock()
        fake_config.load_config = load_config
        fake_config.save_config = save_config
        fake_tools = mock.Mock()
        fake_tools._get_platform_tools = get_platform_tools
        with mock.patch.dict(
            "sys.modules",
            {
                "hermes_cli.config": fake_config,
                "hermes_cli": mock.Mock(config=fake_config, tools_config=fake_tools),
                "hermes_cli.tools_config": fake_tools,
            },
        ):
            result = hermes_switchyard.ensure_platform_toolsets()
        self.assertTrue(result["ok"], result)
        self.assertIsNone(probed.get("disabled"))
        self.assertEqual(
            holder["config"]["platform_toolsets"]["cli"],
            ["terminal", "file", "web", "hermes_switchyard"],
        )
        self.assertEqual(holder["config"]["agent"]["disabled_toolsets"], ["web"])
        self.assertEqual(result["cleared_suppressions"], ["hermes_switchyard"])


    def test_ensure_fails_when_broad_suppression_remains(self):
        holder = {
            "config": {
                "platform_toolsets": {"cli": ["terminal", "computer_use", "hermes_switchyard"]},
                "agent": {"disabled_toolsets": ["all"]},
            }
        }

        def load_config():
            return copy.deepcopy(holder["config"])

        fake_config = mock.Mock()
        fake_config.load_config = load_config
        fake_config.save_config = mock.Mock()
        with mock.patch.dict(
            "sys.modules",
            {"hermes_cli.config": fake_config, "hermes_cli": mock.Mock(config=fake_config)},
        ):
            result = hermes_switchyard.ensure_platform_toolsets()
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "required_toolsets_suppressed")
        self.assertEqual(result["suppressed_required_toolsets"], ["hermes_switchyard"])
        self.assertEqual(result["suppression_entries"], ["all"])
        self.assertEqual(result["detail"], "disabled_by:all")
        fake_config.save_config.assert_not_called()

    def test_ensure_rejects_malformed_non_list_platform_toolsets(self):
        for value in ("computer_use,terminal", None):
            with self.subTest(value=value):
                holder = {"config": {"platform_toolsets": {"cli": value}}}

                def load_config():
                    return copy.deepcopy(holder["config"])

                fake_config = mock.Mock()
                fake_config.load_config = load_config
                fake_config.save_config = mock.Mock()
                with mock.patch.dict(
                    "sys.modules",
                    {"hermes_cli.config": fake_config, "hermes_cli": mock.Mock(config=fake_config)},
                ):
                    result = hermes_switchyard.ensure_platform_toolsets()
                self.assertFalse(result["ok"])
                self.assertEqual(result["reason"], "config_invalid")
                self.assertEqual(result["detail"], "cli_toolsets_not_list")
                fake_config.save_config.assert_not_called()

    def test_ensure_fails_when_save_does_not_persist_toolsets(self):
        holder = {"config": {"platform_toolsets": {"cli": ["terminal"]}}}

        def load_config():
            return copy.deepcopy(holder["config"])

        def save_config(config):
            # Managed install: pretend save succeeded but stripped platform_toolsets.
            holder["config"] = {"other": True}

        fake_config = mock.Mock()
        fake_config.load_config = load_config
        fake_config.save_config = save_config
        with mock.patch.dict(
            "sys.modules",
            {"hermes_cli.config": fake_config, "hermes_cli": mock.Mock(config=fake_config)},
        ):
            result = hermes_switchyard.ensure_platform_toolsets()
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "config_not_persisted")

    def test_ensure_fails_when_save_strips_existing_cli_entries(self):
        holder = {
            "config": {
                "platform_toolsets": {"cli": ["terminal", "file"]},
            }
        }

        def load_config():
            return copy.deepcopy(holder["config"])

        def save_config(config):
            saved = copy.deepcopy(config)
            saved["platform_toolsets"]["cli"] = [
                name for name in saved["platform_toolsets"]["cli"] if name != "terminal"
            ]
            holder["config"] = saved

        fake_config = mock.Mock()
        fake_config.load_config = load_config
        fake_config.save_config = save_config
        with mock.patch.dict(
            "sys.modules",
            {"hermes_cli.config": fake_config, "hermes_cli": mock.Mock(config=fake_config)},
        ):
            result = hermes_switchyard.ensure_platform_toolsets()
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "config_not_persisted")
        self.assertEqual(result["detail"], "cli_entries_missing_after_save:terminal")

    def test_ensure_reports_coding_focus_override(self):
        holder = {"config": {"platform_toolsets": {"cli": ["terminal", "computer_use", "hermes_switchyard"]}}}

        def load_config():
            return copy.deepcopy(holder["config"])

        fake_config = mock.Mock()
        fake_config.load_config = load_config
        fake_config.save_config = mock.Mock()
        fake_coding = mock.Mock()
        fake_coding.coding_selection = lambda platform, config: ["code_execution", "file"]
        with mock.patch.dict(
            "sys.modules",
            {
                "hermes_cli.config": fake_config,
                "hermes_cli": mock.Mock(config=fake_config),
                "agent": mock.Mock(coding_context=fake_coding),
                "agent.coding_context": fake_coding,
            },
        ):
            result = hermes_switchyard.ensure_platform_toolsets()
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["focus_override"]["active"])
        self.assertEqual(result["focus_override"]["source"], "coding_posture")
        self.assertIn("focus", result["focus_override"]["note"].lower())

    def test_plugin_pin_exposes_jev_computer_use_only_when_opted_in(self):
        for enabled in (False, True):
            with self.subTest(computer_use_enabled=enabled):
                hermes_switchyard.reset_runtime_status()
                hermes = _StandInHermes()
                ctx = _PluginContext(hermes, {"computer_use_enabled": enabled})
                with mock.patch.object(hermes_switchyard, "_secret", return_value=""):
                    hermes_switchyard.register(ctx)
                report = hermes_switchyard._tool_exposure_report(PLUGIN_TOOLSET, seams=hermes.seams())
                state = report["tools"]["jev_computer_use"]
                self.assertIs(state["registered"], True)
                self.assertIs(state["callable"], enabled)
                self.assertEqual(state["reason"], None if enabled else "opt_in_disabled")
                self.assertIs(report["tools"]["jev_assess"]["callable"], True)
                hermes_switchyard.reset_runtime_status()

    def test_ensure_toolsets_json_failure_returns_nonzero(self):
        args = SimpleNamespace(switchyard_command="ensure-toolsets", json_output=True)
        result = {"ok": False, "reason": "config_unavailable", "added": [], "already_present": []}
        with mock.patch.object(hermes_switchyard, "ensure_platform_toolsets", return_value=result), \
             mock.patch("sys.stdout", new_callable=io.StringIO) as stdout:
            code = hermes_switchyard._cli_handler(args)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(stdout.getvalue()), result)

    def test_setup_reports_ensure_failure_without_claiming_success(self):
        args = SimpleNamespace(switchyard_command="setup", provider="typesafe", json_output=False)
        ensure_result = {
            "ok": False,
            "reason": "config_not_persisted",
            "added": ["cli:computer_use"],
            "focus_override": {"active": False},
        }
        fake_config = mock.Mock()
        fake_config.save_env_value = mock.Mock()
        fake_prompt = mock.Mock()
        fake_prompt.masked_secret_prompt = mock.Mock(return_value="offline-key")
        with mock.patch.dict(
            "sys.modules",
            {
                "hermes_cli": mock.Mock(config=fake_config, secret_prompt=fake_prompt),
                "hermes_cli.config": fake_config,
                "hermes_cli.secret_prompt": fake_prompt,
            },
        ), mock.patch.object(
            hermes_switchyard, "ensure_platform_toolsets", return_value=ensure_result
        ), mock.patch("sys.stdout", new_callable=io.StringIO) as stdout:
            code = hermes_switchyard._cli_handler(args)
        self.assertEqual(code, 0)
        out = stdout.getvalue()
        self.assertIn("Could not auto-ensure toolsets", out)
        self.assertNotIn("Also ensured toolsets", out)
        fake_config.save_env_value.assert_called_once()






if __name__ == "__main__":
    unittest.main()
