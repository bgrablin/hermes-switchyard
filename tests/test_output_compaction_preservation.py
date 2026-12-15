"""Observable preservation contracts for opt-in terminal compaction."""
from __future__ import annotations

import importlib.util
import importlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

def result(**extra):
    return json.dumps({"output": "build checkpoint completed\n" * 300
                       + "artifact digest: REQUIRED_SYNTHETIC_VALUE\n"
                       + "build checkpoint completed\n" * 300,
                       "exit_code": 0, "stderr": "", **extra})


PROGRESS_LINE = "Waiting for fixture service checkpoint 07\n"
PROGRESS_FOOTER = "All tests ok."
PROGRESS_TEXT = PROGRESS_LINE * 120 + PROGRESS_FOOTER
CSV_TEXT = "1234567890\n" * 400 + "9876543210"
assert len(PROGRESS_LINE.rstrip("\n")) == 41 and len(PROGRESS_FOOTER) == 13
assert len(PROGRESS_TEXT) == 5053 and len(CSV_TEXT) == 4410


def envelope(text, **extra):
    return json.dumps({"output": text, "exit_code": 0, "error": None, **extra})


class PreservationTests(unittest.TestCase):
    def setUp(self):
        from hermes_switchyard.output_pruning import OutputCompactionGuard

        self.guard = OutputCompactionGuard()
        self.scope = {"session_id": "session", "task_id": "task", "turn_id": "turn"}
        self.raw = result()

    def capture(self, text="Report the artifact digest.", **extra):
        self.guard.capture(user_message=text, **{**self.scope, **extra})

    def prune(self, **extra):
        return self.guard.prune(tool_name="terminal", status="ok", result=self.raw,
                                **{**self.scope, **extra})

    def test_ordinary_request_keeps_digest_and_multiplicity(self):
        self.capture()
        out = self.prune()
        self.assertLess(len(out), len(self.raw))
        data = json.loads(out)
        self.assertIn("artifact digest: REQUIRED_SYNTHETIC_VALUE", data["output"])
        self.assertEqual(data["output"].count("299 additional times"), 2)
        self.assertEqual({k: v for k, v in data.items() if k != "output"},
                         {"exit_code": 0, "stderr": ""})

    def test_full_output_requests_preserve_original_bytes(self):
        for text in ("show full output", "keep the full dump", "show stdout verbatim",
                     "show full stdout", "please show the stdout in full",
                     "do not compact this", "show complete output", "show raw stdout",
                     "keep the exact output", "show untruncated output", "show me everything"):
            with self.subTest(text=text):
                self.capture(text)
                self.assertIsNone(self.prune())

    def test_cue_after_long_context_and_multimodal_text_is_preserved(self):
        self.capture([{"type": "text", "text": "context " * 3000},
                      {"type": "input_text", "text": "Show full output."}])
        self.assertIsNone(self.prune())

    def test_malformed_part_with_valid_text_preserves_output(self):
        ordinary = {"type": "text", "text": "Report the artifact digest."}
        for unknown in (None, 42, {}, {"type": "text"},
                        {"type": "text", "text": None},
                        {"type": [], "text": "show full output"},
                        {"type": "image", "text": "show full output"}):
            for message in ([ordinary, unknown], [unknown, ordinary]):
                with self.subTest(message=message):
                    self.capture(message)
                    self.assertIsNone(self.prune())

    def test_supported_multimodal_text_allows_ordinary_compaction(self):
        self.capture([{"type": "text", "text": "Report"},
                      {"type": "input_text", "text": "the artifact digest."}])
        self.assertIsNotNone(self.prune())

    def test_unknown_capture_preserves_output(self):
        for text in (None, "", " \t\n", {}, [{"type": "image", "text": "ordinary"}],
                     [{"type": [], "text": "full output"}],
                     [{"type": "text", "text": "   "}],
                     [{"type": "text", "text": ""}, {"type": "input_text", "text": "\t\n"}]):
            with self.subTest(text=text):
                self.capture(text)
                self.assertIsNone(self.prune())

    def test_next_turn_replaces_preservation_decision(self):
        self.capture("keep full output")
        self.capture("report digest", turn_id="next")
        self.assertIsNotNone(self.prune(turn_id="next"))
        self.assertIsNone(self.prune())

    def test_sibling_and_session_captures_cannot_override_full_request(self):
        self.capture("keep full output")
        self.capture("report digest", task_id="sibling")
        self.capture("report digest", task_id=None)
        self.assertIsNone(self.prune())
        self.assertIsNotNone(self.prune(task_id="sibling"))

    def test_equal_task_ids_in_different_sessions_are_isolated(self):
        self.capture("keep full output")
        self.capture("report digest", session_id="other")
        self.assertIsNone(self.prune())
        self.assertIsNotNone(self.prune(session_id="other"))

    def test_no_session_fallback_for_uncaptured_task(self):
        self.capture(task_id=None)
        self.assertIsNone(self.prune())

    def test_missing_identity_or_turn_capture_preserves_output(self):
        self.assertIsNone(self.prune())
        self.capture()
        self.assertIsNone(self.prune(turn_id=None))
        self.assertIsNone(self.prune(session_id=None, task_id=None))

    def test_command_preservation_cue_is_respected(self):
        self.capture()
        self.assertIsNone(self.prune(args={"command": "make # show full output"}))
        self.assertIsNone(self.prune(args={"command": "make # keep full stdout"}))

    def test_expiry_and_eviction_preserve_uncertain_scope(self):
        with patch("hermes_switchyard.output_pruning.time.monotonic", return_value=0):
            self.capture()
        with patch("hermes_switchyard.output_pruning.time.monotonic", return_value=601):
            self.assertIsNone(self.prune())
        self.capture("keep full output")
        for n in range(129):
            self.capture(task_id=f"sibling-{n}")
        self.assertIsNone(self.prune())

    def test_long_turn_id_up_to_256_is_accepted_and_over_256_ignored(self):
        local_session = "local-" + "a" * 64
        turn_150 = f"{local_session}:{local_session}:01234567"
        self.capture("report digest", session_id=local_session, task_id=local_session, turn_id=turn_150)
        self.assertIsNotNone(self.prune(session_id=local_session, task_id=local_session, turn_id=turn_150))
        turn_256 = "t" * 256
        self.capture("report digest", turn_id=turn_256)
        self.assertIsNotNone(self.prune(turn_id=turn_256))
        turn_257 = "t" * 257
        self.capture("report digest", turn_id=turn_257)
        self.assertIsNone(self.prune(turn_id=turn_257))
        self.capture("report digest", session_id="s" * 129, turn_id="t-ok")
        self.assertIsNone(self.prune(session_id="s" * 129, turn_id="t-ok"))
        self.capture("report digest", task_id="k" * 129, turn_id="t-ok")
        self.assertIsNone(self.prune(task_id="k" * 129, turn_id="t-ok"))


class TerminalRowFidelityTests(unittest.TestCase):
    """Exact lines and machine-readable rows survive, ordinary progress logs still shrink (#350)."""

    NEUTRAL = "Report the final status."

    def setUp(self):
        from hermes_switchyard.output_pruning import OutputCompactionGuard

        self.guard = OutputCompactionGuard()
        self.scope = {"session_id": "session", "task_id": "task", "turn_id": "turn"}

    def prune(self, text, request=NEUTRAL, args=None, **extra):
        self.guard.capture(user_message=request, **self.scope)
        return self.guard.prune(tool_name="terminal", status="ok", result=envelope(text, **extra),
                                args=args, **self.scope)

    def test_exact_line_request_keeps_every_progress_line(self):
        self.assertIsNone(self.prune(PROGRESS_TEXT, "Return every line exactly as emitted."))

    def test_csv_ready_request_keeps_every_row(self):
        self.assertIsNone(self.prune(CSV_TEXT, "Give me the rows in a CSV-ready format."))

    def test_unchanged_results_keep_exact_row_counts(self):
        for text, request, rows in ((PROGRESS_TEXT, "Return every line exactly as emitted.", 121),
                                    (CSV_TEXT, "Give me the rows in a CSV-ready format.", 401)):
            with self.subTest(rows=rows):
                raw = envelope(text)
                out = self.prune(text, request) or raw
                self.assertEqual(out, raw)
                self.assertEqual(len(json.loads(out)["output"].splitlines()), rows)

    def test_exactness_and_data_cues_in_user_request_preserve_output(self):
        for request in ("Show all lines.", "I need each row.", "Give me NDJSON.", "Output it as TSV.",
                        "Print it line by line.", "How many lines did it print?",
                        "What is the row count?", "Make it machine-readable.",
                        "Keep it byte-for-byte.", "Return it exactly as printed.",
                        "List every single record."):
            with self.subTest(request=request):
                self.assertIsNone(self.prune(PROGRESS_TEXT, request))

    def test_ordinary_requests_still_compact_progress_logs(self):
        for request in (self.NEUTRAL, "Summarize the build status.", "Did the tests pass?",
                        "Report the artifact digest."):
            with self.subTest(request=request):
                out = self.prune(PROGRESS_TEXT, request)
                self.assertIsNotNone(out)
                data = json.loads(out)
                self.assertEqual(data["output"].count("119 additional times"), 1)
                self.assertEqual(data["output"].count(PROGRESS_LINE.rstrip("\n")), 1)
                self.assertTrue(data["output"].endswith(PROGRESS_FOOTER))
                self.assertEqual({k: v for k, v in data.items() if k != "output"},
                                 {"exit_code": 0, "error": None})
                self.assertLess(len(out), len(envelope(PROGRESS_TEXT)) // 10)

    def test_command_text_can_request_exact_rows(self):
        for command in ("emit # return every line exactly as emitted", "export-data --format csv",
                        "report --rows", "dump | jq -c .  # ndjson", "gen  # keep it byte-for-byte"):
            with self.subTest(command=command):
                self.assertIsNone(self.prune(PROGRESS_TEXT, args={"command": command}))
        self.assertIsNotNone(self.prune(PROGRESS_TEXT, args={"command": "make build"}))

    def test_repeated_machine_data_is_not_progress_even_with_a_neutral_request(self):
        shapes = {
            "digits": "1234567890\n",
            "single_token_id": "e3b0c44298fc1c14\n",
            "address": "203.0.113.17\n",
            "csv_no_spaces": "alice,42,admin\n",
            "csv_with_name": "John Smith,42\n",
            "csv_spaced_fields": "id, name, role\n",
            "semicolon_rows": "alice;42;admin\n",
            "tab_rows": "alice\t42\tadmin\n",
            "json_object_lines": '{"event": "tick", "ok": true}\n',
            "json_array_lines": '["tick", 1, true]\n',
        }
        for name, line in shapes.items():
            with self.subTest(shape=name):
                text = line * 400 + "end of data rows"
                self.assertGreaterEqual(len(text), 4000)
                self.assertIsNone(self.prune(text))

    def test_progress_prose_with_numbers_and_commas_is_still_compacted(self):
        for line in ("Waiting for fixture service checkpoint 07\n",
                     "Retrying, attempt pending for the fixture service\n",
                     "downloading package archive 45% complete\n"):
            with self.subTest(line=line):
                self.assertIsNotNone(self.prune(line * 200 + "done and ok\n"))

    def test_native_spill_and_truncation_evidence_is_untouched(self):
        marker = "\n\n... [OUTPUT TRUNCATED - 9,000 chars omitted out of 14,000 total] ...\n\n"
        control = self.prune(PROGRESS_TEXT)
        self.assertIsNotNone(control)
        for name, text, extra in (
                ("spill_path_without_truncated_flag", PROGRESS_TEXT,
                 {"full_output_path": "cache/terminal-output/out-1.log"}),
                ("spill_path_with_false_flag", PROGRESS_TEXT,
                 {"full_output_path": "cache/terminal-output/out-1.log", "truncated": False}),
                ("spill_total_chars", PROGRESS_TEXT, {"output_total_chars": 9000}),
                ("host_truncation_notice", PROGRESS_LINE * 60 + marker + PROGRESS_LINE * 60, {}),
                ("spill_cap_notice", PROGRESS_TEXT + "\n... [spill capped at 5,000,000 chars] ...\n", {})):
            with self.subTest(name=name):
                self.assertIsNone(self.prune(text, **extra))

    def test_distinct_stderr_and_error_lines_survive_in_place(self):
        diagnostics = ["ERROR: disk quota exceeded for fixture volume\n",
                       "warning: retry budget low for fixture batch\n"]
        text = (PROGRESS_LINE * 60 + diagnostics[0] + PROGRESS_LINE * 60 + diagnostics[1]
                + PROGRESS_LINE * 60 + PROGRESS_FOOTER)
        out = json.loads(self.prune(text))["output"]
        self.assertEqual([line for line in out.splitlines() if line.startswith(("ERROR", "warning"))],
                         [line.rstrip("\n") for line in diagnostics])
        self.assertLess(out.index(diagnostics[0]), out.index(diagnostics[1]))
        self.assertTrue(out.endswith(PROGRESS_FOOTER))
        self.assertEqual(out.count("59 additional times"), 3)
        self.assertIsNone(self.prune(PROGRESS_TEXT, stderr="separate stream warning"))

    def test_combined_output_never_infers_stderr_from_text(self):
        # A backend may merge stderr into output. Without a separate field the plugin
        # does not guess: identical consecutive lines collapse with an exact count.
        line = "ERROR: repeated fixture warning from combined stream\n"
        out = json.loads(self.prune(line * 120 + PROGRESS_FOOTER))["output"]
        self.assertEqual(out.count(line.rstrip("\n")), 1)
        self.assertIn("119 additional times", out)


class EnvelopeTests(unittest.TestCase):
    def prune(self, raw, **extra):
        from hermes_switchyard.output_pruning import prune_terminal_result

        return prune_terminal_result(**{"tool_name": "terminal", "status": "ok", "result": raw, **extra})

    def test_stdout_envelope_retains_other_fields(self):
        data = json.loads(result())
        data["stdout"] = data.pop("output")
        data["duration"] = 2.0
        out = json.loads(self.prune(json.dumps(data)))
        self.assertEqual({k: v for k, v in out.items() if k != "stdout"},
                         {"exit_code": 0, "stderr": "", "duration": 2.0})
        self.assertIn("REQUIRED_SYNTHETIC_VALUE", out["stdout"])

    def test_ambiguous_unknown_and_failed_envelopes_are_preserved(self):
        for raw in (result(stdout=None), result(stdout="different"), result(exit_code=1),
                    result(status="failed"), result(status=None), result(status=[]), result(returncode=1),
                    result(exitcode="0"), result(stderr="warning"), result(truncated=True),
                    result(ok=False), result(ok=None), result(ok="true"),
                    result(success=False), result(success=None), result(success=1),
                    result(error_type="NativeFailure"), result(error_message="failed"),
                    json.dumps({"processes": [{"output": "x" * 9000}]}),
                    "{broken JSON}", "[" * 2000 + "]" * 2000):
            with self.subTest(raw=raw[:60]):
                self.assertIsNone(self.prune(raw))

    def test_duplicate_keys_are_preserved_without_reinterpretation(self):
        raw = result()[:-1] + ', "exit_code": 1}'
        self.assertIsNone(self.prune(raw))

    def test_explicit_true_success_fields_allow_ordinary_compaction(self):
        self.assertIsNotNone(self.prune(result(ok=True, success=True, error="", error_type="",
                                              error_message="", truncated=False)))

    def test_malformed_failure_and_truncation_field_types_preserve_output(self):
        for field in ("stderr", "error_type", "error_message"):
            for value in (None, False, 0, [], {}):
                with self.subTest(field=field, value=value):
                    self.assertIsNone(self.prune(result(**{field: value})))
        for value in (False, 0, [], {}):
            with self.subTest(field="error", value=value):
                self.assertIsNone(self.prune(result(error=value)))
        self.assertIsNotNone(self.prune(result(error=None)))
        for value in (None, 0, "", "false", [], {}):
            with self.subTest(truncated=value):
                self.assertIsNone(self.prune(result(truncated=value)))

    def test_observer_failure_fields_preserve_output(self):
        for fields in ({"error": "failed"}, {"error_type": "failure"},
                       {"error_message": "warning"}, {"ok": False}, {"ok": 0},
                       {"ok": "true"}, {"error": []}, {"error_type": False},
                       {"error_message": {}}, {"status": []}):
            with self.subTest(fields=fields):
                self.assertIsNone(self.prune(result(), **fields))

    def test_serialization_failure_leaves_original_envelope(self):
        raw = result()
        with patch("hermes_switchyard.output_pruning.json.dumps", side_effect=TypeError):
            self.assertIsNone(self.prune(raw))

    def test_nonfinite_numbers_and_unencodable_replacements_are_preserved(self):
        for raw in (result(duration=float("nan")), result(duration=float("inf")),
                    result(tail="\ud800")):
            with self.subTest(raw=raw[-60:]):
                self.assertIsNone(self.prune(raw))

    def test_unique_middle_evidence_is_never_truncated(self):
        original = "".join(f"build step {n}: exact artifact ID {n * n}\n" for n in range(1000))
        self.assertIsNone(self.prune(json.dumps({"output": original, "exit_code": 0})))


def _native_child(plugin: Path) -> None:
    # The test module imports the checkout for unit tests. Native replay must
    # load the installed package afresh, rather than reuse those imports.
    for name in list(sys.modules):
        if name == "hermes_switchyard" or name.startswith("hermes_switchyard."):
            sys.modules.pop(name)
    checkout = Path(__file__).resolve().parents[1]
    sys.path[:] = [value for value in sys.path
                   if not Path(value or os.getcwd()).resolve().is_relative_to(checkout)]
    from hermes_cli.plugins import get_plugin_manager, invoke_hook
    from model_tools import _apply_transform_tool_result_hook, _CallIds

    manager = get_plugin_manager()
    manager.discover_and_load(force=True)
    loaded = manager._plugins["hermes-switchyard"]
    assert loaded.enabled and loaded.error is None
    assert Path(loaded.module.__file__).resolve().is_relative_to(plugin.resolve())
    installed_output = importlib.import_module(loaded.module.register.__module__ + ".output_pruning")
    assert Path(installed_output.__file__).resolve().is_relative_to(plugin.resolve())
    assert len(manager._hooks["transform_tool_result"]) == 1
    raw = result()
    outputs = {}
    with patch("http.client.HTTPSConnection.request", side_effect=AssertionError("unexpected_request")) as wire:
        for task, message in (("full", "Show full stdout."),
                              ("blank_multimodal", [{"type": "text", "text": "   "}]),
                              ("mixed_multimodal", [
                                  {"type": "text", "text": "Report the artifact digest."},
                                  {"type": [], "text": "show full output"}]),
                              ("ordinary", "Report the artifact digest."),
                              ("every_line", "Return every line exactly as emitted."),
                              ("csv_rows", "Give me the rows in a CSV-ready format."),
                              ("neutral", "Report the final status.")):
            scope = {"session_id": "shared", "task_id": task, "turn_id": "turn"}
            invoke_hook("pre_llm_call", user_message=message, **scope)
        for task in ("full", "ordinary", "uncaptured", "blank_multimodal", "mixed_multimodal"):
            ids = _CallIds(task_id=task, session_id="shared", turn_id="turn", tool_call_id=task)
            out = _apply_transform_tool_result_hook("terminal", {"command": "build"}, raw, 1, ids)
            outputs[task] = {"chars": len(out), "unchanged": out == raw,
                             "digest_retained": "REQUIRED_SYNTHETIC_VALUE" in out}
        for name, fields in (("false_ok", {"ok": False}),
                             ("false_success", {"success": False}),
                             ("error_type", {"error_type": "NativeFailure"}),
                             ("error_message", {"error_message": "failed"}),
                             ("null_stderr", {"stderr": None}),
                             ("array_error", {"error": []}),
                             ("null_truncated", {"truncated": None})):
            failure = result(**fields)
            ids = _CallIds(task_id="ordinary", session_id="shared", turn_id="turn", tool_call_id=name)
            out = _apply_transform_tool_result_hook("terminal", {"command": "build"}, failure, 1, ids)
            assert out == failure
            outputs[name] = {"chars": len(out), "unchanged": out == failure,
                             "digest_retained": "REQUIRED_SYNTHETIC_VALUE" in out}
        progress = envelope(PROGRESS_TEXT)
        rows = envelope(CSV_TEXT)
        spill = envelope(PROGRESS_TEXT, full_output_path="cache/terminal-output/out-1.log")
        for name, task, raw_result, row_count in (
                ("every_line_rows", "every_line", progress, 121),
                ("csv_request_rows", "csv_rows", rows, 401),
                ("csv_shape_rows", "neutral", rows, 401),
                ("spill_evidence", "neutral", spill, 121)):
            ids = _CallIds(task_id=task, session_id="shared", turn_id="turn", tool_call_id=name)
            out = _apply_transform_tool_result_hook("terminal", {"command": "build"}, raw_result, 1, ids)
            assert out == raw_result, name
            assert len(json.loads(out)["output"].splitlines()) == row_count, name
            outputs[name] = {"chars": len(out), "unchanged": True, "rows": row_count}
        ids = _CallIds(task_id="neutral", session_id="shared", turn_id="turn", tool_call_id="progress")
        out = _apply_transform_tool_result_hook("terminal", {"command": "build"}, progress, 1, ids)
        assert out != progress, "neutral progress was not compacted"
        assert PROGRESS_FOOTER in json.loads(out)["output"]
        assert "119 additional times" in json.loads(out)["output"]
        outputs["neutral_progress"] = {"chars": len(out), "unchanged": False}
        assert wire.call_count == 0
    assert outputs["full"]["unchanged"] and outputs["uncaptured"]["unchanged"]
    assert outputs["blank_multimodal"]["unchanged"]
    assert outputs["mixed_multimodal"]["unchanged"]
    assert outputs["ordinary"]["chars"] < len(raw)
    assert all(item.get("digest_retained", True) for item in outputs.values())
    manager.unload()
    print(json.dumps({"installed_plugin": True, "installed_output_module": True,
                      "native_result_transform": True,
                      "https_request_attempts": wire.call_count, "outputs": outputs}))


class NativePreservationTests(unittest.TestCase):
    def test_installed_plugin_preserves_full_output_through_native_transform(self):
        from scripts.build_release import RELEASE_FILES

        try:
            available = importlib.util.find_spec("hermes_cli.plugins") is not None
        except ModuleNotFoundError as exc:
            if exc.name not in {"hermes_cli", "hermes_cli.plugins"}:
                raise
            available = False
        if not available:
            self.skipTest("Hermes is not installed")
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(prefix="switchyard-output-") as temporary:
            workspace = Path(temporary)
            home = workspace / "home"
            plugin = home / "plugins" / "hermes-switchyard"
            for relative in RELEASE_FILES:
                target = plugin / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(root / relative, target)
            (home / "config.yaml").write_text(
                "plugins:\n  enabled: [hermes-switchyard]\n  entries:\n    hermes-switchyard:\n"
                "      settings:\n        automatic_skill_recommendation: false\n"
                "        adaptive_reasoning_effort: false\n        repeated_output_compaction: true\n"
                "        cross_tool_stuck_detection: true\n", encoding="utf-8")
            bundled = workspace / "bundled"
            bundled.mkdir()
            env = {key: value for key, value in os.environ.items()
                   if key.upper() in {"PATH", "PYTHONPATH", "TMPDIR", "LANG", "SYSTEMROOT", "WINDIR"}}
            env.update({"HOME": str(workspace), "HERMES_HOME": str(home),
                        "HERMES_BUNDLED_PLUGINS": str(bundled)})
            child = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--child", str(plugin)],
                                   cwd=workspace, env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(child.returncode, 0, child.stderr[-3000:])
            proof = json.loads(child.stdout.splitlines()[-1])
            self.assertTrue(proof["installed_plugin"])
            self.assertTrue(proof["native_result_transform"])
            self.assertTrue(proof["installed_output_module"])
            self.assertEqual(proof["https_request_attempts"], 0)
            self.assertTrue(proof["outputs"]["full"]["unchanged"])
            for name in ("every_line_rows", "csv_request_rows", "csv_shape_rows", "spill_evidence"):
                self.assertTrue(proof["outputs"][name]["unchanged"], name)
            self.assertEqual(proof["outputs"]["every_line_rows"]["rows"], 121)
            self.assertEqual(proof["outputs"]["csv_shape_rows"]["rows"], 401)
            self.assertFalse(proof["outputs"]["neutral_progress"]["unchanged"])


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--child":
        _native_child(Path(sys.argv[2]))
    else:
        unittest.main()
