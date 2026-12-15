#!/usr/bin/env python3
"""Run Hermes Plugin Doctor once and fail on unexpected warnings or registration drift.

Pinned Hermes ``hermes plugins doctor --ci`` exits 0 whenever there are no error
findings, even if a genuine default-registered hook stops registering or a new
manifest/registration warning appears alongside the four known opt-in hook
exceptions (related to issue #259).

This script invokes Hermes' public ``hermes_cli.plugin_dev.doctor_plugin``
directly once, verifies that the imported Doctor module comes from the checked
``--upstream-root`` when supplied, preserves raw ``DoctorReport.format_text()``
for explicit local diagnostics (never hiding the four known warnings), and
writes a strictly closed-set shareable JSON report containing only fixed codes,
bounded counts, and known allowed identifiers.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import io
import json
import logging
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.ci.check_native_hermes import (  # noqa: E402
    EXPECTED_MANIFEST_VERSION,
    EXPECTED_PLUGIN,
    EXPECTED_TOOLS,
    PINNED_HERMES_SHA,
    NativeCompatibilityError,
    _git_head,
)

REPORT_SCHEMA_VERSION = 1

# Intentional opt-in-only hooks declared in plugin.yaml that are unregistered on
# a clean default install at PINNED_HERMES_SHA (related to issue #259).
PINNED_OPT_IN_HOOK_EXCEPTIONS: frozenset[str] = frozenset({
    "post_api_request",
    "pre_tool_call",
    "subagent_start",
    "subagent_stop",
})

# Exact default hook callback multiplicities on a clean install at PINNED_HERMES_SHA.
# Multiple default-on features share pre_llm_call and post_tool_call, so a set-only
# check would miss dropping one of those handlers.
PINNED_DEFAULT_HOOK_COUNTS: dict[str, int] = {
    "on_skill_lifecycle": 1,
    "on_tool_start": 1,
    "post_llm_call": 1,
    "post_tool_call": 2,
    "pre_llm_call": 2,
    "transform_tool_result": 1,
}

KNOWN_ALLOWED_HOOKS: frozenset[str] = frozenset(PINNED_DEFAULT_HOOK_COUNTS) | PINNED_OPT_IN_HOOK_EXCEPTIONS

EXPECTED_HOOK_WARNING_TEMPLATE = "manifest declares hook {hook!r} but registration did not add it"

FAILURE_CODES: frozenset[str] = frozenset({
    "default_hook_count_mismatch",
    "default_hook_missing",
    "doctor_error",
    "doctor_ok_inconsistent",
    "duplicate_expected_warning",
    "finding_malformed",
    "finding_unknown_level",
    "findings_not_sequence",
    "hermes_doctor_execution_failed",
    "hermes_doctor_unavailable",
    "hook_declarations_or_registrations_empty",
    "manifest_identity_mismatch",
    "manifest_missing",
    "missing_expected_warning",
    "module_origin_mismatch",
    "opt_in_hook_registered_by_default",
    "opt_in_hook_undeclared",
    "report_format_text_empty",
    "report_format_text_failed",
    "report_format_text_missing",
    "report_missing",
    "report_ok_invalid",
    "tool_contract_mismatch",
    "tool_declarations_or_registrations_invalid",
    "undeclared_hook_registered",
    "unexpected_default_hook_registered",
    "unexpected_warning",
    "upstream_git_head_unreadable",
    "upstream_pin_mismatch",
    "upstream_sha_mismatch",
})

SHAREABLE_REPORT_KEYS: frozenset[str] = frozenset({
    "doctor_ok",
    "duplicate_expected_warnings",
    "duplicate_warning_count",
    "error_count",
    "expected_default_hook_counts",
    "expected_opt_in_hooks",
    "failure_codes",
    "hermes_source_sha_matches_pin",
    "hook_count_mismatch_hooks",
    "known_registered_hook_counts",
    "known_registered_tools",
    "known_warning_count",
    "known_warnings",
    "malformed_finding_count",
    "manifest_identity_ok",
    "manifest_version",
    "missing_expected_tools",
    "missing_expected_warnings",
    "module_origin_verified",
    "ok",
    "pinned_hermes_sha",
    "plugin",
    "registered_hook_count",
    "registered_tool_count",
    "schema_version",
    "undeclared_expected_opt_in_hooks",
    "unexpected_hook_count",
    "unexpected_missing_known_hooks",
    "unexpected_registered_opt_in_hooks",
    "unexpected_tool_count",
    "unexpected_warning_count",
    "unknown_level_finding_count",
    "warning_count",
})


class DoctorDriftError(RuntimeError):
    """Raised when the pinned Plugin Doctor environment or contract cannot be verified."""

    def __init__(self, code: str) -> None:
        if code not in FAILURE_CODES:
            raise ValueError(f"unknown DoctorDriftError code: {code!r}")
        self.code = code
        super().__init__(code)


def expected_warning_messages(
    opt_in_hooks: Iterable[str] = PINNED_OPT_IN_HOOK_EXCEPTIONS,
) -> tuple[str, ...]:
    """Return the exact Doctor warning strings expected for the pinned opt-in hooks."""
    return tuple(
        EXPECTED_HOOK_WARNING_TEMPLATE.format(hook=hook)
        for hook in sorted(set(opt_in_hooks))
    )


def _string_sequence(value: Any) -> list[str] | None:
    if not isinstance(value, (list, tuple)):
        return None
    if not all(isinstance(item, str) and item.strip() for item in value):
        return None
    return list(value)


def _detect_git_checkout(module_file: str | None) -> Path | None:
    if not module_file:
        return None
    resolved = Path(module_file).resolve()
    if len(resolved.parents) < 2:
        return None
    candidate = resolved.parents[1]
    if (candidate / ".git").exists():
        return candidate
    return None


def _read_git_head(repository: Path) -> str:
    try:
        return _git_head(repository)
    except NativeCompatibilityError as exc:
        raise DoctorDriftError("upstream_git_head_unreadable") from exc


def _resolve_upstream_binding(
    *,
    upstream_root: Path | None,
    upstream_sha: str | None,
    plugin_dev_file: str | None = None,
) -> tuple[bool | None, bool | None]:
    """Verify the Hermes commit and module origin against PINNED_HERMES_SHA.

    Returns ``(hermes_source_sha_matches_pin, module_origin_verified)``.
    """
    if upstream_root is not None:
        resolved_root = Path(upstream_root).resolve()
        actual_sha = _read_git_head(resolved_root)
        if upstream_sha is not None and actual_sha != upstream_sha:
            raise DoctorDriftError("upstream_sha_mismatch")
        if actual_sha != PINNED_HERMES_SHA:
            raise DoctorDriftError("upstream_pin_mismatch")
        module_origin_verified: bool | None = None
        if plugin_dev_file is not None:
            resolved_module = Path(plugin_dev_file).resolve()
            if not resolved_module.is_relative_to(resolved_root):
                raise DoctorDriftError("module_origin_mismatch")
            module_origin_verified = True
        return True, module_origin_verified

    if upstream_sha is not None:
        if upstream_sha != PINNED_HERMES_SHA:
            raise DoctorDriftError("upstream_pin_mismatch")
        checkout = _detect_git_checkout(plugin_dev_file)
        if checkout is not None:
            actual_sha = _read_git_head(checkout)
            if actual_sha != upstream_sha:
                raise DoctorDriftError("upstream_sha_mismatch")
            return True, True
        return True, None

    checkout = _detect_git_checkout(plugin_dev_file)
    if checkout is not None:
        actual_sha = _read_git_head(checkout)
        if actual_sha != PINNED_HERMES_SHA:
            raise DoctorDriftError("upstream_pin_mismatch")
        return True, True
    return None, None


def _closed_set_report(
    *,
    ok: bool,
    doctor_ok: bool,
    manifest_identity_ok: bool,
    hermes_source_sha_matches_pin: bool | None,
    module_origin_verified: bool | None,
    expected_opt_in_hooks: frozenset[str],
    expected_default_hook_counts: Mapping[str, int],
    known_warnings: list[str],
    missing_expected_warnings: list[str],
    duplicate_expected_warnings: list[str],
    known_registered_tools: list[str],
    missing_expected_tools: list[str],
    unexpected_tool_count: int,
    known_registered_hook_counts: dict[str, int],
    unexpected_hook_count: int,
    unexpected_missing_known_hooks: list[str],
    unexpected_registered_opt_in_hooks: list[str],
    undeclared_expected_opt_in_hooks: list[str],
    hook_count_mismatch_hooks: list[str],
    registered_tool_count: int,
    registered_hook_count: int,
    error_count: int,
    warning_count: int,
    unexpected_warning_count: int,
    duplicate_warning_count: int,
    malformed_finding_count: int,
    unknown_level_finding_count: int,
    failure_codes: Iterable[str],
) -> dict[str, Any]:
    codes = sorted(set(failure_codes))
    invalid_codes = [code for code in codes if code not in FAILURE_CODES]
    if invalid_codes:
        raise ValueError(f"non-closed-set failure code(s): {invalid_codes!r}")
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "ok": bool(ok),
        "doctor_ok": bool(doctor_ok),
        "plugin": EXPECTED_PLUGIN,
        "manifest_version": EXPECTED_MANIFEST_VERSION,
        "manifest_identity_ok": bool(manifest_identity_ok),
        "pinned_hermes_sha": PINNED_HERMES_SHA,
        "hermes_source_sha_matches_pin": hermes_source_sha_matches_pin,
        "module_origin_verified": module_origin_verified,
        "expected_opt_in_hooks": sorted(expected_opt_in_hooks),
        "expected_default_hook_counts": dict(sorted(expected_default_hook_counts.items())),
        "known_warnings": list(known_warnings),
        "missing_expected_warnings": list(missing_expected_warnings),
        "duplicate_expected_warnings": list(duplicate_expected_warnings),
        "known_registered_tools": list(known_registered_tools),
        "missing_expected_tools": list(missing_expected_tools),
        "unexpected_tool_count": int(unexpected_tool_count),
        "known_registered_hook_counts": dict(sorted(known_registered_hook_counts.items())),
        "unexpected_hook_count": int(unexpected_hook_count),
        "unexpected_missing_known_hooks": list(unexpected_missing_known_hooks),
        "unexpected_registered_opt_in_hooks": list(unexpected_registered_opt_in_hooks),
        "undeclared_expected_opt_in_hooks": list(undeclared_expected_opt_in_hooks),
        "hook_count_mismatch_hooks": list(hook_count_mismatch_hooks),
        "registered_tool_count": int(registered_tool_count),
        "registered_hook_count": int(registered_hook_count),
        "error_count": int(error_count),
        "warning_count": int(warning_count),
        "known_warning_count": len(known_warnings),
        "unexpected_warning_count": int(unexpected_warning_count),
        "duplicate_warning_count": int(duplicate_warning_count),
        "malformed_finding_count": int(malformed_finding_count),
        "unknown_level_finding_count": int(unknown_level_finding_count),
        "failure_codes": codes,
    }


def _failure_only_report(
    code: str,
    *,
    hermes_source_sha_matches_pin: bool | None = None,
    module_origin_verified: bool | None = None,
    expected_opt_in_hooks: frozenset[str] = PINNED_OPT_IN_HOOK_EXCEPTIONS,
    expected_default_hook_counts: Mapping[str, int] = PINNED_DEFAULT_HOOK_COUNTS,
) -> dict[str, Any]:
    return _closed_set_report(
        ok=False,
        doctor_ok=False,
        manifest_identity_ok=False,
        hermes_source_sha_matches_pin=hermes_source_sha_matches_pin,
        module_origin_verified=module_origin_verified,
        expected_opt_in_hooks=expected_opt_in_hooks,
        expected_default_hook_counts=expected_default_hook_counts,
        known_warnings=[],
        missing_expected_warnings=list(expected_warning_messages(expected_opt_in_hooks)),
        duplicate_expected_warnings=[],
        known_registered_tools=[],
        missing_expected_tools=sorted(EXPECTED_TOOLS),
        unexpected_tool_count=0,
        known_registered_hook_counts={},
        unexpected_hook_count=0,
        unexpected_missing_known_hooks=[],
        unexpected_registered_opt_in_hooks=[],
        undeclared_expected_opt_in_hooks=[],
        hook_count_mismatch_hooks=[],
        registered_tool_count=0,
        registered_hook_count=0,
        error_count=0,
        warning_count=0,
        unexpected_warning_count=0,
        duplicate_warning_count=0,
        malformed_finding_count=0,
        unknown_level_finding_count=0,
        failure_codes=[code],
    )


def evaluate_doctor_report(
    report: Any,
    *,
    expected_opt_in_hooks: frozenset[str] = PINNED_OPT_IN_HOOK_EXCEPTIONS,
    expected_default_hook_counts: Mapping[str, int] = PINNED_DEFAULT_HOOK_COUNTS,
    hermes_source_sha_matches_pin: bool | None = None,
    module_origin_verified: bool | None = None,
) -> tuple[dict[str, Any], str]:
    """Evaluate a Hermes ``DoctorReport`` strictly against the pinned drift contract.

    Returns ``(closed_set_summary, raw_doctor_text)``. The returned summary
    contains only fixed codes, bounded counts, and known allowed identifiers
    (never raw Doctor error/warning text, dynamic unallowlisted names, or
    filesystem paths). ``raw_doctor_text`` is returned separately for explicit
    local diagnostics.
    """
    allowed_hooks = frozenset(expected_default_hook_counts) | frozenset(expected_opt_in_hooks)
    expected_messages = expected_warning_messages(expected_opt_in_hooks)
    expected_set = set(expected_messages)

    failure_codes: set[str] = set()
    doctor_ok = False
    manifest_identity_ok = False
    raw_text = ""

    error_count = 0
    warning_count = 0
    malformed_finding_count = 0
    unknown_level_finding_count = 0
    unexpected_warning_count = 0
    duplicate_warning_count = 0

    known_warnings: list[str] = []
    missing_expected_warnings: list[str] = list(expected_messages)
    duplicate_expected_warnings: list[str] = []

    known_registered_tools: list[str] = []
    missing_expected_tools: list[str] = sorted(EXPECTED_TOOLS)
    unexpected_tool_count = 0
    registered_tool_count = 0

    known_registered_hook_counts: dict[str, int] = {}
    unexpected_hook_count = 0
    registered_hook_count = 0
    unexpected_missing_known_hooks: list[str] = []
    unexpected_registered_opt_in_hooks: list[str] = []
    undeclared_expected_opt_in_hooks: list[str] = []
    hook_count_mismatch_hooks: list[str] = []

    if report is None:
        failure_codes.add("report_missing")
    else:
        raw_ok = getattr(report, "ok", None)
        if type(raw_ok) is not bool:
            failure_codes.add("report_ok_invalid")
        else:
            doctor_ok = raw_ok

        format_text = getattr(report, "format_text", None)
        if not callable(format_text):
            failure_codes.add("report_format_text_missing")
        else:
            try:
                formatted = format_text()
            except Exception:  # noqa: BLE001 -- never leak raw host exception text
                failure_codes.add("report_format_text_failed")
            else:
                if not isinstance(formatted, str) or not formatted.strip():
                    failure_codes.add("report_format_text_empty")
                else:
                    raw_text = formatted

        findings = getattr(report, "findings", None)
        warnings: list[str] = []
        if not isinstance(findings, (list, tuple)):
            failure_codes.add("findings_not_sequence")
        else:
            for finding in findings:
                level = getattr(finding, "level", None)
                message = getattr(finding, "message", None)
                if not isinstance(message, str) or not message.strip():
                    malformed_finding_count += 1
                    failure_codes.add("finding_malformed")
                elif level == "error":
                    error_count += 1
                    failure_codes.add("doctor_error")
                elif level == "warning":
                    warning_count += 1
                    warnings.append(message)
                else:
                    unknown_level_finding_count += 1
                    failure_codes.add("finding_unknown_level")

        if doctor_ok is False and error_count == 0:
            failure_codes.add("doctor_ok_inconsistent")
        if doctor_ok is True and error_count > 0:
            failure_codes.add("doctor_ok_inconsistent")

        seen_expected: set[str] = set()
        seen_duplicates: set[str] = set()
        for msg in warnings:
            if msg in expected_set:
                if msg in seen_expected:
                    duplicate_warning_count += 1
                    if msg not in seen_duplicates:
                        seen_duplicates.add(msg)
                        duplicate_expected_warnings.append(msg)
                else:
                    seen_expected.add(msg)
                    known_warnings.append(msg)
            else:
                unexpected_warning_count += 1
        missing_expected_warnings = [msg for msg in expected_messages if msg not in seen_expected]

        if unexpected_warning_count > 0:
            failure_codes.add("unexpected_warning")
        if duplicate_warning_count > 0:
            failure_codes.add("duplicate_expected_warning")
        if missing_expected_warnings:
            failure_codes.add("missing_expected_warning")

        manifest = getattr(report, "manifest", None)
        raw_registered_tools = _string_sequence(getattr(report, "registered_tools", None))
        raw_registered_hooks = _string_sequence(getattr(report, "registered_hooks", None))

        if raw_registered_tools is not None:
            registered_tool_count = len(raw_registered_tools)
            registered_tools_set = set(raw_registered_tools)
            known_registered_tools = sorted(registered_tools_set & EXPECTED_TOOLS)
            missing_expected_tools = sorted(EXPECTED_TOOLS - registered_tools_set)
            unexpected_tool_count = len(registered_tools_set - EXPECTED_TOOLS)

        if raw_registered_hooks is not None:
            registered_hook_count = len(raw_registered_hooks)
            actual_hook_counts = Counter(raw_registered_hooks)
            known_registered_hook_counts = {
                hook: count
                for hook, count in sorted(actual_hook_counts.items())
                if hook in allowed_hooks
            }
            unexpected_hook_count = sum(
                count for hook, count in actual_hook_counts.items() if hook not in allowed_hooks
            )
        else:
            actual_hook_counts = Counter()

        if manifest is None:
            failure_codes.add("manifest_missing")
        else:
            manifest_name = getattr(manifest, "name", None)
            manifest_version = getattr(manifest, "manifest_version", None)
            manifest_identity_ok = (
                manifest_name == EXPECTED_PLUGIN
                and manifest_version == EXPECTED_MANIFEST_VERSION
            )
            if not manifest_identity_ok:
                failure_codes.add("manifest_identity_mismatch")

            declared_tools = _string_sequence(getattr(manifest, "provides_tools", None))
            declared_hooks = _string_sequence(getattr(manifest, "provides_hooks", None))
            if declared_tools is None or raw_registered_tools is None:
                failure_codes.add("tool_declarations_or_registrations_invalid")
            else:
                declared_tools_set = set(declared_tools)
                unexpected_tool_count = len((declared_tools_set | set(raw_registered_tools)) - EXPECTED_TOOLS)
                if declared_tools_set != EXPECTED_TOOLS or set(raw_registered_tools) != EXPECTED_TOOLS:
                    failure_codes.add("tool_contract_mismatch")

            if not declared_hooks or not raw_registered_hooks:
                failure_codes.add("hook_declarations_or_registrations_empty")
            else:
                declared_hooks_set = set(declared_hooks)
                registered_hooks_set = set(raw_registered_hooks)
                missing_hooks = declared_hooks_set - registered_hooks_set
                undeclared_hooks = registered_hooks_set - declared_hooks_set

                unexpected_missing = missing_hooks - expected_opt_in_hooks
                unexpected_missing_known_hooks = sorted(unexpected_missing & allowed_hooks)
                if unexpected_missing:
                    failure_codes.add("default_hook_missing")
                if undeclared_hooks:
                    failure_codes.add("undeclared_hook_registered")

                undeclared_expected_opt_in_hooks = sorted(expected_opt_in_hooks - declared_hooks_set)
                if undeclared_expected_opt_in_hooks:
                    failure_codes.add("opt_in_hook_undeclared")

                unexpected_registered_opt_in_hooks = sorted(expected_opt_in_hooks & registered_hooks_set)
                if unexpected_registered_opt_in_hooks:
                    failure_codes.add("opt_in_hook_registered_by_default")

                for hook, expected_count in sorted(expected_default_hook_counts.items()):
                    if actual_hook_counts.get(hook, 0) != expected_count:
                        hook_count_mismatch_hooks.append(hook)
                if hook_count_mismatch_hooks:
                    failure_codes.add("default_hook_count_mismatch")

                for hook in sorted(actual_hook_counts):
                    if (
                        hook not in expected_default_hook_counts
                        and hook not in undeclared_hooks
                        and hook not in expected_opt_in_hooks
                    ):
                        failure_codes.add("unexpected_default_hook_registered")

    summary = _closed_set_report(
        ok=doctor_ok is True and not failure_codes,
        doctor_ok=doctor_ok,
        manifest_identity_ok=manifest_identity_ok,
        hermes_source_sha_matches_pin=hermes_source_sha_matches_pin,
        module_origin_verified=module_origin_verified,
        expected_opt_in_hooks=expected_opt_in_hooks,
        expected_default_hook_counts=expected_default_hook_counts,
        known_warnings=known_warnings,
        missing_expected_warnings=missing_expected_warnings,
        duplicate_expected_warnings=duplicate_expected_warnings,
        known_registered_tools=known_registered_tools,
        missing_expected_tools=missing_expected_tools,
        unexpected_tool_count=unexpected_tool_count,
        known_registered_hook_counts=known_registered_hook_counts,
        unexpected_hook_count=unexpected_hook_count,
        unexpected_missing_known_hooks=unexpected_missing_known_hooks,
        unexpected_registered_opt_in_hooks=unexpected_registered_opt_in_hooks,
        undeclared_expected_opt_in_hooks=undeclared_expected_opt_in_hooks,
        hook_count_mismatch_hooks=hook_count_mismatch_hooks,
        registered_tool_count=registered_tool_count,
        registered_hook_count=registered_hook_count,
        error_count=error_count,
        warning_count=warning_count,
        unexpected_warning_count=unexpected_warning_count,
        duplicate_warning_count=duplicate_warning_count,
        malformed_finding_count=malformed_finding_count,
        unknown_level_finding_count=unknown_level_finding_count,
        failure_codes=failure_codes,
    )
    return summary, raw_text


@contextmanager
def _suppress_direct_output() -> Iterator[None]:
    """Suppress direct stdout, stderr, and logging output during Doctor execution."""
    previous_disable = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            yield
    finally:
        logging.disable(previous_disable)


def run_plugin_doctor_check(
    plugin_root: Path,
    *,
    upstream_root: Path | None = None,
    upstream_sha: str | None = None,
    doctor_fn: Callable[[Path], Any] | None = None,
    plugin_dev_file: str | None = None,
    capture_direct_output: bool = False,
) -> tuple[dict[str, Any], str]:
    """Run Hermes Plugin Doctor once and evaluate its structured report."""
    plugin_root = Path(plugin_root).resolve()
    if upstream_sha is not None and upstream_sha != PINNED_HERMES_SHA:
        raise DoctorDriftError("upstream_pin_mismatch")
    resolved_module_file = plugin_dev_file

    def _load_and_run() -> tuple[Any, bool | None, bool | None]:
        nonlocal doctor_fn, resolved_module_file
        if doctor_fn is None:
            try:
                import hermes_cli.plugin_dev as plugin_dev
            except Exception as exc:
                raise DoctorDriftError("hermes_doctor_unavailable") from exc
            doctor_fn = getattr(plugin_dev, "doctor_plugin", None)
            if not callable(doctor_fn):
                raise DoctorDriftError("hermes_doctor_unavailable")
            resolved_module_file = getattr(plugin_dev, "__file__", None)

        sha_matches_pin, module_origin_verified = _resolve_upstream_binding(
            upstream_root=upstream_root,
            upstream_sha=upstream_sha,
            plugin_dev_file=resolved_module_file,
        )
        try:
            report = doctor_fn(plugin_root)
        except Exception as exc:  # noqa: BLE001 -- closed-set error code only
            raise DoctorDriftError("hermes_doctor_execution_failed") from exc
        return report, sha_matches_pin, module_origin_verified

    if capture_direct_output:
        with _suppress_direct_output():
            report, sha_matches_pin, module_origin_verified = _load_and_run()
    else:
        report, sha_matches_pin, module_origin_verified = _load_and_run()

    return evaluate_doctor_report(
        report,
        hermes_source_sha_matches_pin=sha_matches_pin,
        module_origin_verified=module_origin_verified,
    )


def _write_stdout(text: str) -> None:
    try:
        sys.stdout.write(text)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
        sys.stdout.write(text.encode(encoding, errors="replace").decode(encoding))
    sys.stdout.flush()


def _write_stderr(text: str) -> None:
    try:
        sys.stderr.write(text)
    except UnicodeEncodeError:
        encoding = getattr(sys.stderr, "encoding", None) or "utf-8"
        sys.stderr.write(text.encode(encoding, errors="replace").decode(encoding))
    sys.stderr.flush()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--plugin-root", type=Path, default=Path.cwd())
    parser.add_argument("--upstream-root", type=Path, default=None)
    parser.add_argument("--upstream-sha", default=None)
    parser.add_argument(
        "--log",
        type=Path,
        default=None,
        help="write raw Plugin Doctor output for local diagnostics (kept separate from shareable --report)",
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=None,
        help="write closed-set shareable JSON summary here",
    )
    parser.add_argument(
        "--no-raw-output",
        action="store_true",
        help="suppress direct Doctor output and print only the closed-set JSON summary on stdout",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    raw_text = ""
    try:
        summary, raw_text = run_plugin_doctor_check(
            args.plugin_root,
            upstream_root=args.upstream_root,
            upstream_sha=args.upstream_sha,
            capture_direct_output=args.no_raw_output,
        )
    except DoctorDriftError as exc:
        sha_matches = False if exc.code in {"upstream_sha_mismatch", "upstream_pin_mismatch"} else None
        origin_verified = False if exc.code == "module_origin_mismatch" else None
        summary = _failure_only_report(
            exc.code,
            hermes_source_sha_matches_pin=sha_matches,
            module_origin_verified=origin_verified,
        )
        if args.no_raw_output:
            _write_stdout(json.dumps(summary, indent=2, sort_keys=True) + "\n")
        _write_stderr(f"ERROR: {exc.code}\n")
        exit_code = 1
    else:
        if args.no_raw_output:
            _write_stdout(json.dumps(summary, indent=2, sort_keys=True) + "\n")
        elif raw_text:
            _write_stdout(raw_text + "\n")
        if summary["ok"]:
            exit_code = 0
        else:
            for code in summary["failure_codes"]:
                _write_stderr(f"ERROR: {code}\n")
            exit_code = 1

    if args.log is not None:
        args.log.parent.mkdir(parents=True, exist_ok=True)
        log_body = raw_text if raw_text else "\n".join(
            f"ERROR: {code}" for code in summary["failure_codes"]
        )
        args.log.write_text(log_body + "\n", encoding="utf-8")

    if args.report is not None:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
