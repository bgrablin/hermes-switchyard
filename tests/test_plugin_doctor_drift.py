"""Offline and pinned-Hermes regression tests for Plugin Doctor drift checking."""
from __future__ import annotations

from collections import Counter
import importlib.util
import io
import json
import logging
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest import mock

from scripts.ci import check_native_hermes, check_plugin_doctor
from tests.test_readme_capabilities import _manifest_list
from tests.test_safe_defaults import DEFAULT_HOOKS

ROOT = Path(__file__).resolve().parents[1]
DECLARED_HOOKS = tuple(_manifest_list("provides_hooks"))
DECLARED_TOOLS = tuple(sorted(check_native_hermes.EXPECTED_TOOLS))

ALLOWED_SHAREABLE_STRINGS: frozenset[str] = (
    {check_native_hermes.EXPECTED_PLUGIN, check_plugin_doctor.PINNED_HERMES_SHA}
    | set(check_native_hermes.EXPECTED_TOOLS)
    | set(check_plugin_doctor.KNOWN_ALLOWED_HOOKS)
    | set(check_plugin_doctor.expected_warning_messages())
    | set(check_plugin_doctor.FAILURE_CODES)
)


def _walk_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        found: list[str] = []
        for item in value:
            found.extend(_walk_strings(item))
        return found
    if isinstance(value, dict):
        found = []
        for key, item in value.items():
            if isinstance(key, str):
                found.append(key)
            found.extend(_walk_strings(item))
        return found
    return []


@dataclass(frozen=True)
class _FakeFinding:
    level: Any
    message: Any


@dataclass
class _FakeManifest:
    name: Any = check_native_hermes.EXPECTED_PLUGIN
    version: str = "0.7.0"
    kind: str = "standalone"
    manifest_version: Any = check_native_hermes.EXPECTED_MANIFEST_VERSION
    provides_tools: Any = field(default_factory=lambda: list(DECLARED_TOOLS))
    provides_hooks: Any = field(default_factory=lambda: list(DECLARED_HOOKS))


@dataclass
class _FakeReport:
    ok: Any = True
    manifest: Any = field(default_factory=_FakeManifest)
    findings: Any = field(default_factory=lambda: [
        _FakeFinding("warning", message)
        for message in check_plugin_doctor.expected_warning_messages()
    ])
    registered_tools: Any = field(default_factory=lambda: tuple(DECLARED_TOOLS))
    registered_hooks: Any = field(default_factory=lambda: tuple(DEFAULT_HOOKS))
    raw_text: Any = None

    def format_text(self) -> Any:
        if self.raw_text is not None:
            return self.raw_text
        lines = ["Plugin Doctor: /synthetic/hermes-switchyard"]
        if self.manifest is not None:
            lines.append(f"  manifest: {self.manifest.name} {self.manifest.version} ({self.manifest.kind})")
        if isinstance(self.findings, (list, tuple)):
            for finding in self.findings:
                label = "ERROR" if getattr(finding, "level", None) == "error" else "WARN"
                lines.append(f"  {label}: {getattr(finding, 'message', '')}")
        if self.ok is True:
            lines.append("  OK: runtime discovery, manifest parsing, import, and registration passed")
        tools_len = len(self.registered_tools) if isinstance(self.registered_tools, (list, tuple)) else 0
        hooks_len = len(self.registered_hooks) if isinstance(self.registered_hooks, (list, tuple)) else 0
        lines.append(f"  registrations: {tools_len} tool(s), {hooks_len} hook(s)")
        return "\n".join(lines)


class _StrictEncodingStream(io.StringIO):
    """Simulate a narrow console encoding such as Windows cp1252."""

    def __init__(self, encoding: str = "ascii") -> None:
        super().__init__()
        self._encoding = encoding

    @property
    def encoding(self) -> str:
        return self._encoding

    def write(self, s: str) -> int:
        s.encode(self._encoding)
        return super().write(s)


class PluginDoctorDriftUnitTests(unittest.TestCase):
    def _assert_strictly_closed_set(self, payload: dict[str, Any]) -> None:
        self.assertEqual(set(payload), check_plugin_doctor.SHAREABLE_REPORT_KEYS)
        for code in payload["failure_codes"]:
            self.assertIn(code, check_plugin_doctor.FAILURE_CODES)
        allowed_all = ALLOWED_SHAREABLE_STRINGS | set(check_plugin_doctor.SHAREABLE_REPORT_KEYS)
        for text in _walk_strings(payload):
            self.assertIn(text, allowed_all, f"non-closed-set string in shareable JSON: {text!r}")

    def test_no_duplicate_sha_literal_and_exceptions_match_manifest_defaults(self):
        script_text = (ROOT / "scripts/ci/check_plugin_doctor.py").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"\b[0-9a-f]{40}\b", script_text), [])
        self.assertEqual(
            check_plugin_doctor.PINNED_HERMES_SHA,
            check_native_hermes.PINNED_HERMES_SHA,
        )
        self.assertEqual(
            check_plugin_doctor.PINNED_OPT_IN_HOOK_EXCEPTIONS,
            frozenset({"post_api_request", "pre_tool_call", "subagent_start", "subagent_stop"}),
        )
        self.assertEqual(
            set(DECLARED_HOOKS) - set(DEFAULT_HOOKS),
            check_plugin_doctor.PINNED_OPT_IN_HOOK_EXCEPTIONS,
        )
        self.assertEqual(
            check_plugin_doctor.PINNED_DEFAULT_HOOK_COUNTS,
            dict(Counter(DEFAULT_HOOKS)),
        )

    def test_expected_four_opt_in_warnings_pass_and_preserve_raw_output(self):
        fake = _FakeReport()
        stdout = io.StringIO()
        stderr = io.StringIO()
        with tempfile.TemporaryDirectory(prefix="switchyard-doctor-test-") as tmp:
            log_path = Path(tmp) / "plugin-doctor.log"
            report_path = Path(tmp) / "plugin-doctor.json"
            with mock.patch.object(
                check_plugin_doctor,
                "run_plugin_doctor_check",
                side_effect=lambda root, **kw: check_plugin_doctor.evaluate_doctor_report(
                    fake,
                    hermes_source_sha_matches_pin=True,
                    module_origin_verified=True,
                ),
            ), redirect_stdout(stdout), redirect_stderr(stderr):
                rc = check_plugin_doctor.main([
                    "--plugin-root", str(ROOT),
                    "--log", str(log_path),
                    "--report", str(report_path),
                ])

            self.assertEqual(rc, 0)
            self.assertEqual(stderr.getvalue(), "")
            raw = stdout.getvalue()
            self.assertEqual(log_path.read_text(encoding="utf-8"), raw)
            for msg in check_plugin_doctor.expected_warning_messages():
                self.assertIn(f"WARN: {msg}", raw)

            payload = json.loads(report_path.read_text(encoding="utf-8"))
            self._assert_strictly_closed_set(payload)
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["doctor_ok"])
            self.assertTrue(payload["manifest_identity_ok"])
            self.assertTrue(payload["hermes_source_sha_matches_pin"])
            self.assertTrue(payload["module_origin_verified"])
            self.assertEqual(payload["warning_count"], 4)
            self.assertEqual(payload["unexpected_warning_count"], 0)
            self.assertEqual(payload["missing_expected_warnings"], [])
            self.assertEqual(payload["known_warnings"], list(check_plugin_doctor.expected_warning_messages()))
            self.assertNotIn("/synthetic/hermes-switchyard", report_path.read_text(encoding="utf-8"))

    def test_shareable_report_and_stderr_are_strictly_closed_set_under_canaries(self):
        canaries = (
            "/synthetic/canary-home/work",
            "/synthetic/canary-desktop/copy",
            "SYNTHETIC_EXCEPTION_CANARY",
            "SYNTHETIC_WARNING_CANARY",
            "synthetic_dynamic_hook_canary",
            "synthetic_dynamic_tool_canary",
            "synthetic-manifest-canary",
            "synthetic_level_canary",
            "DIRECT_STDOUT_CANARY",
            "DIRECT_STDERR_CANARY",
            "DIRECT_LOG_CANARY",
        )
        fake = _FakeReport(
            ok=False,
            manifest=_FakeManifest(
                name="synthetic-manifest-canary",
                provides_tools=list(DECLARED_TOOLS) + ["synthetic_dynamic_tool_canary"],
                provides_hooks=list(DECLARED_HOOKS) + ["synthetic_dynamic_hook_canary"],
            ),
            findings=[
                _FakeFinding("error", "Refusing to stage /synthetic/canary-home/work: SYNTHETIC_EXCEPTION_CANARY"),
                _FakeFinding("warning", "Desktop stale copy at /synthetic/canary-desktop/copy: SYNTHETIC_WARNING_CANARY"),
                _FakeFinding("synthetic_level_canary", "arbitrary host text SYNTHETIC_EXCEPTION_CANARY"),
                *(_FakeFinding("warning", m) for m in check_plugin_doctor.expected_warning_messages()),
            ],
            registered_tools=tuple(DECLARED_TOOLS) + ("synthetic_dynamic_tool_canary",),
            registered_hooks=tuple(DEFAULT_HOOKS) + ("synthetic_dynamic_hook_canary",),
        )
        real_run = check_plugin_doctor.run_plugin_doctor_check
        stdout = io.StringIO()
        stderr = io.StringIO()
        canary_logger = logging.getLogger("switchyard.test.canary")
        prebound_handler = logging.StreamHandler(stderr)
        canary_logger.addHandler(prebound_handler)
        canary_logger.setLevel(logging.WARNING)
        canary_logger.propagate = False

        def _noisy_doctor(_path: Path) -> Any:
            print("DIRECT_STDOUT_CANARY")
            print("DIRECT_STDERR_CANARY", file=sys.stderr)
            canary_logger.warning("DIRECT_LOG_CANARY")
            return fake

        try:
            with tempfile.TemporaryDirectory(prefix="switchyard-doctor-canary-") as tmp:
                log_path = Path(tmp) / "raw.log"
                report_path = Path(tmp) / "shareable.json"
                with mock.patch.object(
                    check_plugin_doctor,
                    "run_plugin_doctor_check",
                    side_effect=lambda root, **kw: real_run(
                        root,
                        doctor_fn=_noisy_doctor,
                        capture_direct_output=kw.get("capture_direct_output", False),
                    ),
                ), redirect_stdout(stdout), redirect_stderr(stderr):
                    rc = check_plugin_doctor.main([
                        "--plugin-root", str(ROOT),
                        "--no-raw-output",
                        "--log", str(log_path),
                        "--report", str(report_path),
                    ])

                self.assertEqual(rc, 1)
                raw_log = log_path.read_text(encoding="utf-8")
                self.assertIn("SYNTHETIC_EXCEPTION_CANARY", raw_log)
                self.assertIn("SYNTHETIC_WARNING_CANARY", raw_log)

                json_text = report_path.read_text(encoding="utf-8")
                stdout_text = stdout.getvalue()
                stderr_text = stderr.getvalue()
                self.assertEqual(stdout_text, json_text)
                for canary in canaries:
                    self.assertNotIn(canary, json_text, f"canary leaked into JSON: {canary}")
                    self.assertNotIn(canary, stdout_text, f"canary leaked into stdout: {canary}")
                    self.assertNotIn(canary, stderr_text, f"canary leaked into stderr: {canary}")

                payload = json.loads(json_text)
                self._assert_strictly_closed_set(payload)
                self.assertFalse(payload["ok"])
                self.assertFalse(payload["manifest_identity_ok"])
                self.assertEqual(payload["error_count"], 1)
                self.assertEqual(payload["unexpected_warning_count"], 1)
                self.assertEqual(payload["unknown_level_finding_count"], 1)
                self.assertEqual(payload["unexpected_hook_count"], 1)
                self.assertEqual(payload["unexpected_tool_count"], 1)
                self.assertEqual(payload["known_warnings"], list(check_plugin_doctor.expected_warning_messages()))
                self.assertIn("doctor_error", payload["failure_codes"])
                self.assertIn("unexpected_warning", payload["failure_codes"])
                self.assertIn("manifest_identity_mismatch", payload["failure_codes"])
                self.assertIn("unexpected_default_hook_registered", payload["failure_codes"])
        finally:
            canary_logger.removeHandler(prebound_handler)

    def test_doctor_execution_exception_is_closed_set(self):
        def _boom(_path: Path) -> Any:
            raise RuntimeError("boom at /synthetic/canary-exc-path with SYNTHETIC_EXC_TEXT")

        real_run = check_plugin_doctor.run_plugin_doctor_check
        stderr = io.StringIO()
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory(prefix="switchyard-doctor-exc-") as tmp:
            report_path = Path(tmp) / "shareable.json"
            with mock.patch.object(
                check_plugin_doctor,
                "run_plugin_doctor_check",
                side_effect=lambda root, **kw: real_run(root, doctor_fn=_boom),
            ), redirect_stdout(stdout), redirect_stderr(stderr):
                rc = check_plugin_doctor.main(["--plugin-root", str(ROOT), "--report", str(report_path)])

            self.assertEqual(rc, 1)
            self.assertEqual(stdout.getvalue(), "")
            self.assertEqual(stderr.getvalue(), "ERROR: hermes_doctor_execution_failed\n")
            json_text = report_path.read_text(encoding="utf-8")
            self.assertNotIn("/synthetic/canary-exc-path", json_text)
            self.assertNotIn("SYNTHETIC_EXC_TEXT", json_text)
            payload = json.loads(json_text)
            self._assert_strictly_closed_set(payload)
            self.assertEqual(payload["failure_codes"], ["hermes_doctor_execution_failed"])

    def test_missed_genuine_default_hook_warning_fails_without_hiding_known_four(self):
        missed_warning = "manifest declares hook 'on_skill_lifecycle' but registration did not add it"
        fake = _FakeReport(
            ok=True,
            findings=[
                _FakeFinding("warning", missed_warning),
                *(_FakeFinding("warning", m) for m in check_plugin_doctor.expected_warning_messages()),
            ],
            registered_hooks=tuple(h for h in DEFAULT_HOOKS if h != "on_skill_lifecycle"),
        )
        stdout = io.StringIO()
        stderr = io.StringIO()
        with tempfile.TemporaryDirectory(prefix="switchyard-doctor-miss-") as tmp:
            report_path = Path(tmp) / "doctor.json"
            with mock.patch.object(
                check_plugin_doctor,
                "run_plugin_doctor_check",
                side_effect=lambda root, **kw: check_plugin_doctor.evaluate_doctor_report(fake),
            ), redirect_stdout(stdout), redirect_stderr(stderr):
                rc = check_plugin_doctor.main(["--plugin-root", str(ROOT), "--report", str(report_path)])

            self.assertEqual(rc, 1)
            self.assertIn(missed_warning, stdout.getvalue())
            for msg in check_plugin_doctor.expected_warning_messages():
                self.assertIn(f"WARN: {msg}", stdout.getvalue())
            self.assertIn("ERROR: unexpected_warning", stderr.getvalue())
            payload = json.loads(report_path.read_text(encoding="utf-8"))
            self._assert_strictly_closed_set(payload)
            self.assertEqual(payload["unexpected_warning_count"], 1)
            self.assertEqual(payload["unexpected_missing_known_hooks"], ["on_skill_lifecycle"])
            self.assertEqual(payload["hook_count_mismatch_hooks"], ["on_skill_lifecycle"])
            self.assertEqual(len(payload["known_warnings"]), 4)

    def test_undeclared_hook_and_manifest_v2_warnings_fail(self):
        cases = (
            (
                "undeclared_hook",
                "registration adds hook 'on_session_start' not listed in provides_hooks",
                tuple(DEFAULT_HOOKS) + ("on_session_start",),
                "undeclared_hook_registered",
            ),
            (
                "config_schema_unknown_type",
                "config_schema key 'synthetic_flag' declares unknown type 'bogus'",
                tuple(DEFAULT_HOOKS),
                "unexpected_warning",
            ),
            (
                "stale_desktop_copy",
                "Desktop runs a stale copy of desktop/plugin.js (/synthetic/path)",
                tuple(DEFAULT_HOOKS),
                "unexpected_warning",
            ),
        )
        for label, warning_msg, hooks, expected_code in cases:
            with self.subTest(case=label):
                fake = _FakeReport(
                    ok=True,
                    findings=[
                        *(_FakeFinding("warning", m) for m in check_plugin_doctor.expected_warning_messages()),
                        _FakeFinding("warning", warning_msg),
                    ],
                    registered_hooks=hooks,
                )
                summary, raw_text = check_plugin_doctor.evaluate_doctor_report(fake)
                self._assert_strictly_closed_set(summary)
                self.assertFalse(summary["ok"])
                self.assertTrue(summary["doctor_ok"])
                self.assertEqual(summary["unexpected_warning_count"], 1)
                self.assertIn(expected_code, summary["failure_codes"])
                self.assertEqual(len(summary["known_warnings"]), 4)
                self.assertIn(warning_msg, raw_text)
                self.assertNotIn("/synthetic/path", json.dumps(summary))

    def test_doctor_errors_fail_and_preserve_exit_code_behavior(self):
        error_report = _FakeReport(
            ok=False,
            findings=[
                _FakeFinding("error", "unknown hook 'bogus_hook' in provides_hooks"),
                *(_FakeFinding("warning", m) for m in check_plugin_doctor.expected_warning_messages()),
            ],
        )
        summary, raw_text = check_plugin_doctor.evaluate_doctor_report(error_report)
        self._assert_strictly_closed_set(summary)
        self.assertFalse(summary["ok"])
        self.assertFalse(summary["doctor_ok"])
        self.assertEqual(summary["error_count"], 1)
        self.assertIn("doctor_error", summary["failure_codes"])
        self.assertIn("ERROR: unknown hook 'bogus_hook' in provides_hooks", raw_text)

        error_without_findings = _FakeReport(ok=False)
        summary_no_err, _ = check_plugin_doctor.evaluate_doctor_report(error_without_findings)
        self._assert_strictly_closed_set(summary_no_err)
        self.assertFalse(summary_no_err["ok"])
        self.assertIn("doctor_ok_inconsistent", summary_no_err["failure_codes"])

    def test_missing_expected_warning_or_accidental_opt_in_registration_fails(self):
        dropped_msg = "manifest declares hook 'pre_tool_call' but registration did not add it"
        fake = _FakeReport(
            ok=True,
            findings=[
                _FakeFinding("warning", m)
                for m in check_plugin_doctor.expected_warning_messages()
                if m != dropped_msg
            ],
            registered_hooks=tuple(DEFAULT_HOOKS) + ("pre_tool_call",),
        )
        summary, _ = check_plugin_doctor.evaluate_doctor_report(fake)
        self._assert_strictly_closed_set(summary)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["missing_expected_warnings"], [dropped_msg])
        self.assertEqual(summary["unexpected_registered_opt_in_hooks"], ["pre_tool_call"])
        self.assertIn("opt_in_hook_registered_by_default", summary["failure_codes"])

    def test_duplicate_known_warning_fails(self):
        first = check_plugin_doctor.expected_warning_messages()[0]
        fake = _FakeReport(
            ok=True,
            findings=[
                _FakeFinding("warning", first),
                *(_FakeFinding("warning", m) for m in check_plugin_doctor.expected_warning_messages()),
            ],
        )
        summary, _ = check_plugin_doctor.evaluate_doctor_report(fake)
        self._assert_strictly_closed_set(summary)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["duplicate_warning_count"], 1)
        self.assertEqual(summary["duplicate_expected_warnings"], [first])
        self.assertIn("duplicate_expected_warning", summary["failure_codes"])

    def test_dropped_or_extra_duplicate_default_hook_handler_fails(self):
        dropped_one_post_tool = list(DEFAULT_HOOKS)
        dropped_one_post_tool.remove("post_tool_call")
        summary_dropped, _ = check_plugin_doctor.evaluate_doctor_report(
            _FakeReport(ok=True, registered_hooks=tuple(dropped_one_post_tool))
        )
        self._assert_strictly_closed_set(summary_dropped)
        self.assertFalse(summary_dropped["ok"])
        self.assertEqual(summary_dropped["hook_count_mismatch_hooks"], ["post_tool_call"])
        self.assertIn("default_hook_count_mismatch", summary_dropped["failure_codes"])

        extra_pre_llm = list(DEFAULT_HOOKS) + ["pre_llm_call"]
        summary_extra, _ = check_plugin_doctor.evaluate_doctor_report(
            _FakeReport(ok=True, registered_hooks=tuple(extra_pre_llm))
        )
        self._assert_strictly_closed_set(summary_extra)
        self.assertFalse(summary_extra["ok"])
        self.assertEqual(summary_extra["hook_count_mismatch_hooks"], ["pre_llm_call"])
        self.assertIn("default_hook_count_mismatch", summary_extra["failure_codes"])

    def test_malformed_or_vacuous_reports_cannot_pass(self):
        cases: list[tuple[str, Any]] = [
            ("none_report", None),
            ("non_bool_ok", _FakeReport(ok="true")),
            ("empty_raw_text", _FakeReport(raw_text="   ")),
            ("non_sequence_findings", _FakeReport(findings=None)),
            (
                "unknown_finding_level",
                _FakeReport(
                    findings=[
                        *(_FakeFinding("warning", m) for m in check_plugin_doctor.expected_warning_messages()),
                        _FakeFinding("critical", "new severity level"),
                    ]
                ),
            ),
            (
                "empty_finding_message",
                _FakeReport(
                    findings=[
                        *(_FakeFinding("warning", m) for m in check_plugin_doctor.expected_warning_messages()),
                        _FakeFinding("warning", "   "),
                    ]
                ),
            ),
            ("missing_manifest", _FakeReport(manifest=None)),
            ("wrong_manifest_name", _FakeReport(manifest=_FakeManifest(name="other-plugin"))),
            ("wrong_manifest_version", _FakeReport(manifest=_FakeManifest(manifest_version=2))),
            ("empty_registered_tools", _FakeReport(registered_tools=())),
            ("empty_registered_hooks", _FakeReport(registered_hooks=())),
            (
                "silent_doctor_missed_default_hook",
                _FakeReport(
                    registered_hooks=tuple(h for h in DEFAULT_HOOKS if h != "transform_tool_result"),
                ),
            ),
            (
                "opt_in_declaration_removed",
                _FakeReport(
                    manifest=_FakeManifest(
                        provides_hooks=[h for h in DECLARED_HOOKS if h != "pre_tool_call"]
                    ),
                ),
            ),
            (
                "new_declared_default_hook_not_in_pinned_counts",
                _FakeReport(
                    manifest=_FakeManifest(
                        provides_hooks=list(DECLARED_HOOKS) + ["on_session_start"]
                    ),
                    registered_hooks=tuple(DEFAULT_HOOKS) + ("on_session_start",),
                ),
            ),
        ]
        for label, report in cases:
            with self.subTest(case=label):
                summary, _ = check_plugin_doctor.evaluate_doctor_report(report)
                self._assert_strictly_closed_set(summary)
                self.assertFalse(summary["ok"], f"{label} must never pass vacuously")
                self.assertTrue(summary["failure_codes"])

    def test_upstream_sha_pin_mismatch_and_module_origin_mismatch_fail_closed(self):
        wrong_sha = "0" * 40
        with self.assertRaises(check_plugin_doctor.DoctorDriftError) as exc_info:
            check_plugin_doctor.run_plugin_doctor_check(
                ROOT,
                upstream_sha=wrong_sha,
                doctor_fn=lambda _path: _FakeReport(),
            )
        self.assertEqual(exc_info.exception.code, "upstream_pin_mismatch")

        with tempfile.TemporaryDirectory(prefix="switchyard-origin-") as tmp:
            root_a = Path(tmp) / "upstream-a"
            root_b = Path(tmp) / "upstream-b"
            (root_a / "hermes_cli").mkdir(parents=True)
            (root_b / "hermes_cli").mkdir(parents=True)
            module_b = root_b / "hermes_cli" / "plugin_dev.py"
            module_b.write_text("", encoding="utf-8")

            with mock.patch.object(
                check_plugin_doctor, "_read_git_head", return_value=check_plugin_doctor.PINNED_HERMES_SHA
            ):
                with self.assertRaises(check_plugin_doctor.DoctorDriftError) as origin_exc:
                    check_plugin_doctor.run_plugin_doctor_check(
                        ROOT,
                        upstream_root=root_a,
                        upstream_sha=check_plugin_doctor.PINNED_HERMES_SHA,
                        doctor_fn=lambda _path: _FakeReport(),
                        plugin_dev_file=str(module_b),
                    )
                self.assertEqual(origin_exc.exception.code, "module_origin_mismatch")

                module_a = root_a / "hermes_cli" / "plugin_dev.py"
                module_a.write_text("", encoding="utf-8")
                summary, _ = check_plugin_doctor.run_plugin_doctor_check(
                    ROOT,
                    upstream_root=root_a,
                    upstream_sha=check_plugin_doctor.PINNED_HERMES_SHA,
                    doctor_fn=lambda _path: _FakeReport(),
                    plugin_dev_file=str(module_a),
                )
                self._assert_strictly_closed_set(summary)
                self.assertTrue(summary["ok"])
                self.assertTrue(summary["module_origin_verified"])

        stderr = io.StringIO()
        with tempfile.TemporaryDirectory(prefix="switchyard-doctor-sha-") as tmp:
            report_path = Path(tmp) / "doctor.json"
            with redirect_stderr(stderr):
                rc = check_plugin_doctor.main([
                    "--plugin-root", str(ROOT),
                    "--upstream-sha", wrong_sha,
                    "--report", str(report_path),
                ])
            self.assertEqual(rc, 1)
            self.assertEqual(stderr.getvalue(), "ERROR: upstream_pin_mismatch\n")
            payload = json.loads(report_path.read_text(encoding="utf-8"))
            self._assert_strictly_closed_set(payload)
            self.assertFalse(payload["ok"])
            self.assertFalse(payload["hermes_source_sha_matches_pin"])
            self.assertEqual(payload["failure_codes"], ["upstream_pin_mismatch"])

    def test_narrow_console_encoding_does_not_crash_on_unicode_warnings(self):
        unicode_warning = "Desktop runs a stale copy — refresh via Capabilities → Plugins → Rescan"
        fake = _FakeReport(
            ok=True,
            findings=[
                *(_FakeFinding("warning", m) for m in check_plugin_doctor.expected_warning_messages()),
                _FakeFinding("warning", unicode_warning),
            ],
        )
        stdout = _StrictEncodingStream("ascii")
        stderr = _StrictEncodingStream("ascii")
        with tempfile.TemporaryDirectory(prefix="switchyard-doctor-enc-") as tmp:
            log_path = Path(tmp) / "plugin-doctor.log"
            with mock.patch.object(
                check_plugin_doctor,
                "run_plugin_doctor_check",
                side_effect=lambda root, **kw: check_plugin_doctor.evaluate_doctor_report(fake),
            ), redirect_stdout(stdout), redirect_stderr(stderr):
                rc = check_plugin_doctor.main([
                    "--plugin-root", str(ROOT),
                    "--log", str(log_path),
                ])
            self.assertEqual(rc, 1)
            self.assertIn(unicode_warning, log_path.read_text(encoding="utf-8"))
            self.assertEqual(stderr.getvalue(), "ERROR: unexpected_warning\n")


def _write_synthetic_plugin(
    target: Path,
    *,
    hooks_declared: list[str],
    hooks_registered: list[str],
    extra_manifest_lines: str = "",
) -> None:
    tools_yaml = "\n".join(f"  - {tool}" for tool in DECLARED_TOOLS)
    hooks_yaml = "\n".join(f"  - {hook}" for hook in hooks_declared)
    (target / "plugin.yaml").write_text(
        f"name: {check_native_hermes.EXPECTED_PLUGIN}\n"
        "version: 0.7.0\n"
        "author: bgrablin\n"
        "manifest_version: 1\n"
        "description: synthetic plugin for doctor drift verification\n"
        f"provides_tools:\n{tools_yaml}\n"
        f"provides_hooks:\n{hooks_yaml}\n"
        f"{extra_manifest_lines}",
        encoding="utf-8",
    )
    tool_regs = "\n".join(
        f'    ctx.register_tool(name={tool!r}, toolset="hermes_switchyard", '
        f'schema={{"name": {tool!r}, "description": "synthetic", '
        f'"parameters": {{"type": "object", "properties": {{}}, "additionalProperties": False}}}}, '
        f'handler=lambda args, **_kw: "{{}}")'
        for tool in DECLARED_TOOLS
    )
    hook_regs = "\n".join(
        f"    ctx.register_hook({hook!r}, _noop_hook)"
        for hook in hooks_registered
    )
    (target / "__init__.py").write_text(
        "from __future__ import annotations\n\n"
        "def _noop_hook(**_kwargs):\n"
        "    return None\n\n"
        "def register(ctx):\n"
        f"{tool_regs}\n"
        f"{hook_regs}\n",
        encoding="utf-8",
    )


class PinnedHermesPluginDoctorTests(unittest.TestCase):
    def _require_pinned_hermes_checkout(self) -> Path:
        try:
            spec = importlib.util.find_spec("hermes_cli.plugin_dev")
        except ModuleNotFoundError as exc:
            if exc.name not in {"hermes_cli", "hermes_cli.plugin_dev"}:
                raise
            spec = None
        if spec is None or spec.origin is None:
            self.skipTest("Hermes is not installed")
        upstream = Path(spec.origin).resolve().parents[1]
        if not (upstream / ".git").exists():
            self.skipTest("Hermes is not installed from a source checkout")
        sha = subprocess.check_output(
            ["git", "-C", str(upstream), "rev-parse", "HEAD"], text=True
        ).strip()
        if sha != check_plugin_doctor.PINNED_HERMES_SHA:
            self.skipTest(
                f"installed Hermes commit {sha[:12]} differs from pinned {check_plugin_doctor.PINNED_HERMES_SHA[:12]}"
            )
        return upstream

    def test_require_pinned_hermes_propagates_transitive_module_not_found(self):
        for missing_host in ("hermes_cli", "hermes_cli.plugin_dev"):
            with self.subTest(missing=missing_host), mock.patch.object(
                importlib.util,
                "find_spec",
                side_effect=ModuleNotFoundError(f"No module named {missing_host!r}", name=missing_host),
            ):
                with self.assertRaises(unittest.SkipTest):
                    self._require_pinned_hermes_checkout()

        with mock.patch.object(
            importlib.util,
            "find_spec",
            side_effect=ModuleNotFoundError("No module named 'transitive_dep'", name="transitive_dep"),
        ):
            with self.assertRaises(ModuleNotFoundError) as exc_info:
                self._require_pinned_hermes_checkout()
            self.assertEqual(exc_info.exception.name, "transitive_dep")

    def test_pinned_hermes_clean_checkout_and_negative_controls(self):
        upstream = self._require_pinned_hermes_checkout()
        from hermes_cli.plugin_dev import doctor_plugin

        # 1. Clean candidate checkout passes both with explicit upstream flags
        #    (verifying module origin) and with local-runner defaults.
        summary, raw_text = check_plugin_doctor.run_plugin_doctor_check(
            ROOT,
            upstream_root=upstream,
            upstream_sha=check_plugin_doctor.PINNED_HERMES_SHA,
        )
        self.assertTrue(summary["ok"], summary["failure_codes"])
        self.assertTrue(summary["doctor_ok"])
        self.assertTrue(summary["hermes_source_sha_matches_pin"])
        self.assertTrue(summary["module_origin_verified"])
        self.assertEqual(summary["warning_count"], 4)
        self.assertEqual(summary["registered_hook_count"], len(DEFAULT_HOOKS))
        for msg in check_plugin_doctor.expected_warning_messages():
            self.assertIn(f"WARN: {msg}", raw_text)

        auto_summary, auto_text = check_plugin_doctor.run_plugin_doctor_check(ROOT)
        self.assertTrue(auto_summary["ok"], auto_summary["failure_codes"])
        self.assertTrue(auto_summary["hermes_source_sha_matches_pin"])
        self.assertEqual(auto_text, raw_text)

        # 2. Real-Hermes negative controls using tiny synthetic plugin directories.
        with tempfile.TemporaryDirectory(prefix="switchyard-doctor-native-") as tmp:
            base = Path(tmp)

            # 2a. Missed genuine default hook warning: raw doctor_plugin().ok is True,
            #     while check_plugin_doctor fails and keeps the known four visible.
            missing_default = base / "missing-default-hook"
            missing_default.mkdir()
            _write_synthetic_plugin(
                missing_default,
                hooks_declared=list(DECLARED_HOOKS),
                hooks_registered=[h for h in DEFAULT_HOOKS if h != "on_skill_lifecycle"],
            )
            raw_doctor = doctor_plugin(missing_default)
            self.assertTrue(raw_doctor.ok, "stock Doctor --ci passes warning-only drift")
            drift_summary, drift_text = check_plugin_doctor.evaluate_doctor_report(raw_doctor)
            self.assertFalse(drift_summary["ok"])
            self.assertEqual(drift_summary["unexpected_warning_count"], 1)
            self.assertEqual(drift_summary["unexpected_missing_known_hooks"], ["on_skill_lifecycle"])
            self.assertIn("unexpected_warning", drift_summary["failure_codes"])
            self.assertEqual(len(drift_summary["known_warnings"]), 4)
            for msg in check_plugin_doctor.expected_warning_messages():
                self.assertIn(f"WARN: {msg}", drift_text)

            # 2b. Manifest v2 warning (unknown config_schema type): raw doctor_plugin().ok is True,
            #     while check_plugin_doctor fails with closed-set JSON (zero dynamic key leakage).
            bad_schema = base / "bad-config-schema"
            bad_schema.mkdir()
            _write_synthetic_plugin(
                bad_schema,
                hooks_declared=list(DECLARED_HOOKS),
                hooks_registered=list(DEFAULT_HOOKS),
                extra_manifest_lines='config_schema:\n  synthetic_canary_key: {type: bogus_type, default: "x", description: "test"}\n',
            )
            schema_doctor = doctor_plugin(bad_schema)
            self.assertTrue(schema_doctor.ok)
            schema_summary, _ = check_plugin_doctor.evaluate_doctor_report(schema_doctor)
            self.assertFalse(schema_summary["ok"])
            self.assertIn("unexpected_warning", schema_summary["failure_codes"])
            self.assertNotIn("synthetic_canary_key", json.dumps(schema_summary))

            # 2c. Opt-in hook accidentally registered by default fails.
            accidental_optin = base / "accidental-optin"
            accidental_optin.mkdir()
            _write_synthetic_plugin(
                accidental_optin,
                hooks_declared=list(DECLARED_HOOKS),
                hooks_registered=list(DEFAULT_HOOKS) + ["pre_tool_call"],
            )
            optin_summary, _ = check_plugin_doctor.run_plugin_doctor_check(
                accidental_optin,
                upstream_root=upstream,
                upstream_sha=check_plugin_doctor.PINNED_HERMES_SHA,
            )
            self.assertFalse(optin_summary["ok"])
            self.assertEqual(
                optin_summary["missing_expected_warnings"],
                ["manifest declares hook 'pre_tool_call' but registration did not add it"],
            )
            self.assertEqual(optin_summary["unexpected_registered_opt_in_hooks"], ["pre_tool_call"])

            # 2d. Genuine Doctor error fails with doctor_ok=False and zero raw path/name leakage.
            doctor_error = base / "doctor-error"
            doctor_error.mkdir()
            _write_synthetic_plugin(
                doctor_error,
                hooks_declared=list(DECLARED_HOOKS) + ["bogus_nonexistent_hook"],
                hooks_registered=list(DEFAULT_HOOKS),
            )
            err_summary, _ = check_plugin_doctor.run_plugin_doctor_check(
                doctor_error,
                upstream_root=upstream,
                upstream_sha=check_plugin_doctor.PINNED_HERMES_SHA,
            )
            self.assertFalse(err_summary["ok"])
            self.assertFalse(err_summary["doctor_ok"])
            self.assertEqual(err_summary["error_count"], 1)
            self.assertIn("doctor_error", err_summary["failure_codes"])
            self.assertNotIn("bogus_nonexistent_hook", json.dumps(err_summary))
            self.assertNotIn(str(doctor_error), json.dumps(err_summary))

            # 2e. Dropping one of two shared default handlers (post_tool_call) still
            #     yields the same 6 hook names and 4 Doctor warnings, but fails multiplicity.
            dropped_dup = base / "dropped-duplicate-handler"
            dropped_dup.mkdir()
            reduced_hooks = list(DEFAULT_HOOKS)
            reduced_hooks.remove("post_tool_call")
            _write_synthetic_plugin(
                dropped_dup,
                hooks_declared=list(DECLARED_HOOKS),
                hooks_registered=reduced_hooks,
            )
            dup_doctor = doctor_plugin(dropped_dup)
            self.assertTrue(dup_doctor.ok)
            self.assertEqual(len(dup_doctor.findings), 4)
            dup_summary, _ = check_plugin_doctor.evaluate_doctor_report(dup_doctor)
            self.assertFalse(dup_summary["ok"])
            self.assertEqual(dup_summary["hook_count_mismatch_hooks"], ["post_tool_call"])
            self.assertIn("default_hook_count_mismatch", dup_summary["failure_codes"])

            # 2f. Mismatched --upstream-root sharing the pinned commit via a read-only
            #     gitdir pointer fails with module_origin_mismatch.
            upstream_git_dir = subprocess.check_output(
                ["git", "-C", str(upstream), "rev-parse", "--path-format=absolute", "--git-dir"],
                text=True,
            ).strip()
            other_upstream = base / "other-upstream"
            other_upstream.mkdir()
            (other_upstream / ".git").write_text(
                f"gitdir: {upstream_git_dir}\n", encoding="utf-8"
            )
            with self.assertRaises(check_plugin_doctor.DoctorDriftError) as origin_exc:
                check_plugin_doctor.run_plugin_doctor_check(
                    ROOT,
                    upstream_root=other_upstream,
                    upstream_sha=check_plugin_doctor.PINNED_HERMES_SHA,
                )
            self.assertEqual(origin_exc.exception.code, "module_origin_mismatch")

            # 2g. End-to-end CI-mode (--no-raw-output) subprocess checks: clean pass
            #     emits closed-set JSON with all four known warnings; noisy failing
            #     canary plugin emits zero direct stdout/stderr/logging/path canaries.
            clean_report = base / "ci-clean.json"
            clean_proc = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts/ci/check_plugin_doctor.py"),
                    "--plugin-root", str(ROOT),
                    "--upstream-root", str(upstream),
                    "--upstream-sha", check_plugin_doctor.PINNED_HERMES_SHA,
                    "--no-raw-output",
                    "--report", str(clean_report),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(clean_proc.returncode, 0, clean_proc.stderr)
            self.assertEqual(clean_proc.stderr, "")
            clean_json = clean_report.read_text(encoding="utf-8")
            self.assertEqual(clean_proc.stdout, clean_json)
            self.assertNotIn(str(ROOT), clean_json)
            clean_payload = json.loads(clean_json)
            self.assertTrue(clean_payload["ok"])
            self.assertEqual(
                clean_payload["known_warnings"],
                list(check_plugin_doctor.expected_warning_messages()),
            )

            noisy_plugin = base / "noisy-canary-plugin"
            noisy_plugin.mkdir()
            _write_synthetic_plugin(
                noisy_plugin,
                hooks_declared=list(DECLARED_HOOKS) + ["bogus_hook_canary"],
                hooks_registered=list(DEFAULT_HOOKS),
                extra_manifest_lines='config_schema:\n  synthetic_canary_key: {type: bogus_type, default: "x", description: "test"}\n',
            )
            init_file = noisy_plugin / "__init__.py"
            init_file.write_text(
                init_file.read_text(encoding="utf-8").replace(
                    "def register(ctx):\n",
                    'import sys\n\ndef register(ctx):\n    print("DIRECT_STDOUT_CANARY")\n    print("DIRECT_STDERR_CANARY", file=sys.stderr)\n',
                    1,
                ),
                encoding="utf-8",
            )
            noisy_report = base / "ci-noisy.json"
            noisy_proc = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts/ci/check_plugin_doctor.py"),
                    "--plugin-root", str(noisy_plugin),
                    "--upstream-root", str(upstream),
                    "--upstream-sha", check_plugin_doctor.PINNED_HERMES_SHA,
                    "--no-raw-output",
                    "--report", str(noisy_report),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(noisy_proc.returncode, 1)
            noisy_json = noisy_report.read_text(encoding="utf-8")
            self.assertEqual(noisy_proc.stdout, noisy_json)
            for canary in (
                "DIRECT_STDOUT_CANARY",
                "DIRECT_STDERR_CANARY",
                "synthetic_canary_key",
                "bogus_type",
                "bogus_hook_canary",
                str(noisy_plugin),
            ):
                self.assertNotIn(canary, noisy_proc.stdout)
                self.assertNotIn(canary, noisy_proc.stderr)
                self.assertNotIn(canary, noisy_json)
            noisy_payload = json.loads(noisy_json)
            self.assertFalse(noisy_payload["ok"])
            self.assertIn("doctor_error", noisy_payload["failure_codes"])
            self.assertIn("unexpected_warning", noisy_payload["failure_codes"])
            self.assertEqual(
                noisy_payload["known_warnings"],
                list(check_plugin_doctor.expected_warning_messages()),
            )


if __name__ == "__main__":
    unittest.main()
