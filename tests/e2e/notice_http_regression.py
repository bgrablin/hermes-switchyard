#!/usr/bin/env python3
"""Standalone offline two-turn HTTP regression for Hermes Switchyard activity notices (#300).

Explicitly lives outside ``unittest`` discovery (``tests/e2e/`` has no ``__init__.py`` and
no ``test*.py`` files) so ``python -m unittest discover -s tests`` and
``scripts/run_tests_parallel.py`` are unaffected.

What crosses real HTTP vs what is stubbed:
- Real host (caller-supplied pinned Hermes interpreter; this script does not duplicate pin
  validation): ``PluginManager`` loading an installed ``RELEASE_FILES`` copy of
  ``hermes-switchyard`` from a disposable ``HERMES_HOME`` with notice settings unset, unmodified
  ``AIAgent.run_conversation`` loop, ``pre_llm_call`` hook, ``tools.skills_tool.skill_view``,
  local receipt persistence, and ``ActivityNoticeTracker`` -> unmodified
  ``PluginContext.emit_to_session`` -> ``hermes_cli.plugin_events.emit_plugin_session_event``.
- Real HTTP: two-turn OpenAI Chat Completions requests (``POST /v1/chat/completions``)
  over loopback ``http://127.0.0.1:<ephemeral>/v1`` handled by a self-owned stdlib server.
- Stubbed: Jev decision transport at the existing ``http.client.HTTPSConnection`` test seam
  (allowlisting only ``openrouter.ai`` / ``api.typesafe.ai`` and counting disallowed hosts
  outside the plugin's exception boundary), empty ``model_tools`` discovery, and the
  in-process ``gateway.session_plugin_rpc.publish_session_event`` sink standing in for a
  headless ``hermes serve`` gateway (this does not prove live viewer rendering/delivery).
- Isolation limits: uses a cooperative in-process Python ``sys.addaudithook`` tripwire (not
  an OS sandbox) and Linux-only ``/proc`` + process-group cleanup verification (no Windows
  descendant-process cleanup check is claimed).

Zero sleeps, zero retries, zero skips, zero raw captures, zero external network calls.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]

SKILL_NAME = "docker-management"
TURN_1_PROMPT = "Diagnose a Docker Compose container startup issue for the public demo service."
TURN_1_REPLY = "Synthetic turn one answer: inspect the container logs and port bindings."
TURN_2_PROMPT = "Summarize the previous container check in one concise sentence."
TURN_2_REPLY = "Synthetic turn two answer: check logs and port bindings first."
NEG_CTRL_REPLY = "Synthetic negative-control reply."

STATIC_FORBIDDEN_MARKERS: tuple[tuple[str, str], ...] = (
    ("notice_banner_prefix", "─╱ Switchyard:"),
    ("notice_wow_hint", "/switchyard wow"),
    ("notice_alias_wow_hint", "/hermes-switchyard wow"),
    ("notice_directive_name", "switchyard-notice"),
    ("notice_preloaded_skill_text", "preloaded skill ·"),
    ("notice_desktop_primary", f"Preloaded {SKILL_NAME}"),
    ("legacy_effort_prefix", "switchyard: effort "),
    ("routing_receipt_header", "Routing receipt"),
)
_EFFORT_TOKEN = r"(?:none|minimal|low|medium|high|xhigh|max|ultra)"
_EFFORT_PATH = rf"{_EFFORT_TOKEN}(?:\s*→\s*{_EFFORT_TOKEN})+"
_PASS_WHY = (
    r"(?:pinned|no lower level|this level cannot be adapted on this route|model excluded|"
    r"adaptive off|unsupported route|pass-through|reasoning off)"
)
_RECEIPT_SUFFIX = (
    r"(?:local decision|\d+ ms|\d+ decisions, \d+ ms|\d+ cached|"
    r"~[\d.]+k? (?:reasoning|output) tokens saved \(est\.\)|"
    r"no (?:reasoning|output) tokens saved \(est\.\)|"
    r"shape only \(message text not sent\))"
)
LEGACY_REASONING_RECEIPT_RE = re.compile(
    rf"Reasoning:\s*(?:"
    rf"{_EFFORT_PATH}"
    rf"|kept at\s+{_EFFORT_TOKEN}\s*—"
    rf"|not adapted\s*—"
    rf"|{_EFFORT_TOKEN}\s*·\s*(?:{_PASS_WHY}|{_RECEIPT_SUFFIX})"
    rf"|{_EFFORT_TOKEN}(?=(?:\s*(?:$|\\n|\"|')))"
    rf")"
)


class MarkerLeakDetectedError(AssertionError):
    """Raised when an activity notice, receipt marker, or canary appears in an HTTP request."""

    def __init__(self, findings: list[str]) -> None:
        self.findings = list(findings)
        super().__init__("forbidden markers leaked into outbound HTTP request: " + ", ".join(self.findings))


class AmbiguousWorkspacePathError(RuntimeError):
    """Raised when the disposable temp workspace path collides with a forbidden marker."""

    def __init__(self, findings: list[str]) -> None:
        self.findings = list(findings)
        super().__init__(
            "ambiguous temporary workspace path collides with forbidden marker label(s): "
            + ", ".join(self.findings)
            + "; set TMPDIR/TEMP/TMP to a neutral temporary directory whose path does not "
            "contain Switchyard notice, receipt, or canary marker literals"
        )


def find_forbidden_markers(
    request_body: dict[str, Any],
    *,
    emitted_notices: Sequence[str],
    probe_markers: Mapping[str, str],
) -> list[str]:
    """Return symbolic labels for forbidden notice, receipt, or probe markers in ``request_body``.

    Inspects only the JSON request body (never transport ``Authorization`` headers) and returns
    redacted labels only (never raw marker values).
    """
    serialized = json.dumps(request_body, ensure_ascii=False)
    findings: list[str] = []
    for index, emitted in enumerate(emitted_notices):
        if emitted and emitted in serialized:
            findings.append(f"emitted_notice[{index}]")
    for label, marker in STATIC_FORBIDDEN_MARKERS:
        if marker in serialized:
            findings.append(label)
    if LEGACY_REASONING_RECEIPT_RE.search(serialized):
        findings.append("legacy_reasoning_receipt")
    for label, marker_value in probe_markers.items():
        if marker_value and marker_value in serialized:
            findings.append(label)
    return findings


def assert_no_notice_or_receipt_markers(
    request_body: dict[str, Any],
    *,
    emitted_notices: Sequence[str],
    probe_markers: Mapping[str, str],
) -> None:
    findings = find_forbidden_markers(
        request_body,
        emitted_notices=emitted_notices,
        probe_markers=probe_markers,
    )
    if findings:
        raise MarkerLeakDetectedError(findings)


def assert_workspace_path_unambiguous(
    workspace: Path,
    *,
    probe_markers: Mapping[str, str] | None = None,
) -> None:
    """Reject disposable workspace paths that already contain forbidden marker literals.

    Hermes embeds staged skill paths from ``HERMES_HOME`` into the system prompt, so a
    caller-supplied ``TMPDIR`` containing a forbidden marker literal (for example
    ``switchyard-notice``) creates an ambiguous full-body scan collision without any real
    notice leak. Fails closed with redacted marker labels and neutral-temp guidance instead
    of weakening the full-body scan or redirecting away from caller temp storage.
    """
    resolved = Path(workspace).resolve()
    findings = find_forbidden_markers(
        {"workspace_paths": [str(resolved), resolved.as_posix()]},
        emitted_notices=(),
        probe_markers=probe_markers or {},
    )
    if findings:
        raise AmbiguousWorkspacePathError(findings)


def verify_workspace_path_collision_controls(
    probe_markers: Mapping[str, str],
) -> dict[str, bool]:
    """Synthetic controls proving colliding workspace paths fail closed without raw leaks."""
    raw_probe_values = [value for value in probe_markers.values() if value]
    results: dict[str, bool] = {}

    anchor = Path(Path.cwd().anchor)
    neutral = anchor / "synthetic-neutral-root" / "e2e-workspace"
    assert_workspace_path_unambiguous(neutral, probe_markers=probe_markers)
    results["neutral_path_accepted"] = True

    colliding_directive = anchor / "synthetic-tmp" / "switchyard-notice-fixture" / "ws"
    try:
        assert_workspace_path_unambiguous(colliding_directive, probe_markers=probe_markers)
    except AmbiguousWorkspacePathError as exc:
        if "notice_directive_name" not in exc.findings:
            raise AssertionError(
                f"directive path collision control missed notice_directive_name: {exc.findings}"
            ) from exc
        if "switchyard-notice-fixture" in str(exc) or "synthetic-tmp" in str(exc):
            raise AssertionError("directive path collision error disclosed raw workspace path") from exc
        results["directive_path_rejected"] = True
    else:
        raise AssertionError("directive path collision control did not fail closed")

    canary_value = probe_markers.get("synthetic_canary", "")
    if canary_value:
        colliding_canary = anchor / "synthetic-tmp" / f"run-{canary_value}" / "ws"
        try:
            assert_workspace_path_unambiguous(colliding_canary, probe_markers=probe_markers)
        except AmbiguousWorkspacePathError as exc:
            if "synthetic_canary" not in exc.findings:
                raise AssertionError(
                    f"canary path collision control missed synthetic_canary: {exc.findings}"
                ) from exc
            exc_text = str(exc)
            if "synthetic-tmp" in exc_text or any(raw in exc_text for raw in raw_probe_values):
                raise AssertionError("canary path collision error disclosed raw path or marker value") from exc
            results["canary_path_rejected"] = True
        else:
            raise AssertionError("canary path collision control did not fail closed")

    return results


def verify_marker_detector_negative_controls(
    emitted_notices: Sequence[str],
    probe_markers: Mapping[str, str],
) -> dict[str, bool]:
    """Prove every static, legacy receipt, emitted notice, and probe marker fails independently.

    Probe-marker negative controls verify redacted reporting (raw marker values must never
    appear in exception messages or returned control maps).
    """
    base_messages = [
        {"role": "user", "content": TURN_1_PROMPT},
        {"role": "assistant", "content": TURN_1_REPLY},
        {"role": "user", "content": TURN_2_PROMPT},
    ]
    samples: list[tuple[str, str, str]] = [
        (f"static:{label}", f"synthetic leak {marker}", label)
        for label, marker in STATIC_FORBIDDEN_MARKERS
    ]
    samples.extend(
        [
            ("legacy_reasoning_arrow", "Reasoning: high→low · local decision", "legacy_reasoning_receipt"),
            ("legacy_reasoning_kept", "Reasoning: kept at high — consequential request · 210 ms", "legacy_reasoning_receipt"),
            ("legacy_reasoning_not_adapted", "Reasoning: not adapted — host sent no effort · no Jev call", "legacy_reasoning_receipt"),
            ("legacy_reasoning_pass_through", "Reasoning: high · model excluded", "legacy_reasoning_receipt"),
        ]
    )
    for label, marker_value in probe_markers.items():
        if marker_value:
            samples.append((f"probe:{label}", f"leaked marker {marker_value}", label))
    if emitted_notices:
        samples.insert(0, ("exact_emitted_notice", emitted_notices[0], "emitted_notice[0]"))

    raw_probe_values = [value for value in probe_markers.values() if value]
    results: dict[str, bool] = {}
    for case_name, injected, expected_tag in samples:
        tainted = {
            "model": "synthetic-http-model",
            "messages": [
                base_messages[0],
                {"role": "assistant", "content": f"{TURN_1_REPLY}\n\n{injected}"},
                base_messages[2],
            ],
        }
        try:
            assert_no_notice_or_receipt_markers(
                tainted,
                emitted_notices=emitted_notices,
                probe_markers=probe_markers,
            )
        except MarkerLeakDetectedError as exc:
            if expected_tag not in exc.findings:
                raise AssertionError(
                    f"negative control {case_name!r} failed without expected tag {expected_tag!r}: {exc.findings}"
                ) from exc
            exc_text = str(exc)
            for raw in raw_probe_values:
                if raw in exc_text:
                    raise AssertionError(f"negative control {case_name!r} leaked raw probe marker in error text")
            # Each static marker sample should independently trigger its own static tag
            # without being masked by unrelated static markers.
            if case_name.startswith("static:"):
                static_tags = [tag for tag, _ in STATIC_FORBIDDEN_MARKERS if tag in exc.findings]
                if static_tags != [expected_tag]:
                    raise AssertionError(
                        f"static negative control {case_name!r} matched unexpected static tags: {static_tags}"
                    ) from exc
            if case_name.startswith("probe:"):
                probe_tags = [tag for tag in probe_markers if tag in exc.findings]
                if probe_tags != [expected_tag]:
                    raise AssertionError(
                        f"probe negative control {case_name!r} matched unexpected probe tags: {probe_tags}"
                    ) from exc
            results[case_name] = True
        else:
            raise AssertionError(f"negative control {case_name!r} did not fail on injected marker")
    return results


def _message_text(item: Any) -> str:
    if not isinstance(item, dict):
        return ""
    content = item.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            block["text"]
            for block in content
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        )
    return ""


def _messages_text(messages: Any) -> str:
    if not isinstance(messages, list):
        return ""
    return "\n".join(text for item in messages if (text := _message_text(item)))


def _assert_ordered_role_messages(messages: Any, expected: Sequence[tuple[str, str, str]]) -> None:
    """Assert expected ``(role, substring, label)`` messages appear in order (allowing extras)."""
    if not isinstance(messages, list):
        raise AssertionError("HTTP request body did not include a messages list")
    cursor = 0
    for role, fragment, label in expected:
        matched = False
        while cursor < len(messages):
            item = messages[cursor]
            cursor += 1
            if isinstance(item, dict) and item.get("role") == role and fragment in _message_text(item):
                matched = True
                break
        if not matched:
            raise AssertionError(f"Turn 2 HTTP request missing ordered {role} message for {label}")


def _normalize_python_executable(python_executable: str) -> str:
    """Normalize relative interpreter paths once without dereferencing venv symlinks."""
    if os.sep in python_executable or (os.altsep and os.altsep in python_executable) or Path(python_executable).exists():
        return os.path.abspath(python_executable)
    return python_executable


def _stage_installed_plugin_workspace(workspace: Path) -> tuple[Path, Path, Path]:
    """Install exact ``RELEASE_FILES`` plugin copy and synthetic skill into disposable HERMES_HOME."""
    from scripts.build_release import RELEASE_FILES

    hermes_home = workspace / "hermes_home"
    plugin_dir = hermes_home / "plugins" / "hermes-switchyard"
    for relative in RELEASE_FILES:
        target = plugin_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO_ROOT / relative, target)

    skill_dir = hermes_home / "skills" / "devops" / SKILL_NAME
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        f"name: {SKILL_NAME}\n"
        "description: Diagnose Docker Compose services and container startup issues.\n"
        "---\n"
        "# Docker Management\n\n"
        "Inspect container status, port bindings, and startup logs for the service.\n",
        encoding="utf-8",
    )

    (hermes_home / "config.yaml").write_text(
        "plugins:\n"
        "  enabled:\n"
        "    - hermes-switchyard\n"
        "  entries:\n"
        "    hermes-switchyard:\n"
        "      settings:\n"
        "        automatic_skill_recommendation: true\n"
        "        automatic_skill_routing_mode: hosted_sanitized\n"
        "        automatic_skill_consumer_mode: load\n"
        "        automatic_skill_min_catalog_size: 0\n"
        "        automatic_skill_public_or_sanitized_data_ack: true\n"
        "        public_or_sanitized_data_ack: true\n"
        "        predictive_skill_staging: false\n"
        "        predictive_field_projection: false\n"
        "        cache_locked_compaction: false\n"
        "        adaptive_reasoning_effort: false\n"
        "        jev_provider: openrouter\n",
        encoding="utf-8",
    )

    bundled_dir = workspace / "bundled_plugins"
    bundled_dir.mkdir(parents=True, exist_ok=True)
    return hermes_home, plugin_dir, bundled_dir


def _extract_activity_tracker(manager: Any) -> Any:
    """Locate the live ``ActivityNoticeTracker`` wired onto the installed plugin's ``pre_llm_call`` hook."""
    hooks = getattr(manager, "_hooks", None)
    if not isinstance(hooks, dict):
        raise RuntimeError("PluginManager does not expose registered hooks")
    for callback in hooks.get("pre_llm_call", ()):
        closure = getattr(callback, "__closure__", None) or ()
        for cell in closure:
            value = cell.cell_contents
            if type(value).__name__ == "ActivityNoticeTracker" and hasattr(value, "ctx"):
                return value
        wrapped_self = getattr(callback, "__self__", None)
        if type(wrapped_self).__name__ == "ActivityNoticeTracker" and hasattr(wrapped_self, "ctx"):
            return wrapped_self
    raise RuntimeError("installed plugin did not wire ActivityNoticeTracker onto pre_llm_call")


def _child_run(workspace: Path, plugin_dir: Path, outside_probe_dir: Path) -> dict[str, Any]:
    """Execute the isolated two-turn HTTP regression inside the child process."""
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))

    from tests.e2e.isolation import (
        CANARY_ENV,
        JEV_MARKER_ENV,
        MODEL_MARKER_ENV,
        RuntimeIsolationFence,
        verify_fence_self_controls,
    )
    from tests.e2e.loopback_http import (
        ScriptedChatCompletionsServer,
        SyntheticJevTransport,
        assert_no_disallowed_jev_destinations,
        assert_no_rejected_http_requests,
        verify_disallowed_jev_destination_control,
    )

    canary = os.environ.get(CANARY_ENV, "")
    # Pop synthetic test-only markers immediately so they only enter the actual model and
    # Jev auth paths (AIAgent api_key and Jev OPENROUTER_API_KEY) and never linger in env.
    model_tag = os.environ.pop(MODEL_MARKER_ENV, "")
    jev_tag = os.environ.pop(JEV_MARKER_ENV, "")
    if not model_tag or not jev_tag or model_tag == jev_tag:
        raise AssertionError("distinct synthetic model and Jev markers are required")
    probe_markers = {
        "model_path_marker": model_tag,
        "jev_path_marker": jev_tag,
        "synthetic_canary": canary,
    }

    # Verify strict sparse-env invariants before importing host or plugin code.
    forbidden_ambient = (
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "OPENROUTER_API_KEY",
        "TYPESAFE_API_KEY",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    )
    leaked_env = [key for key in forbidden_ambient if os.environ.get(key)]
    if leaked_env:
        raise AssertionError(f"sparse child environment retained forbidden variables: {leaked_env}")
    if os.environ.get("HERMES_DISABLE_LAZY_INSTALLS") != "1":
        raise AssertionError("HERMES_DISABLE_LAZY_INSTALLS must be '1'")
    if os.environ.get("HERMES_SKIP_UPDATE_CHECK") != "1":
        raise AssertionError("HERMES_SKIP_UPDATE_CHECK must be '1'")
    if shutil.which("hermes") is not None:
        raise AssertionError("PATH still exposes a hermes bootstrapper executable")

    # Warm Hermes's own editable-checkout version metadata once before activating the
    # cooperative zero-subprocess audit tripwire (PluginManager checks requires_hermes via
    # get_version_info(), which queries git once when no install stamp is present).
    try:
        from hermes_cli.version_info import get_version_info
    except ModuleNotFoundError as exc:
        if exc.name not in {"hermes_cli", "hermes_cli.version_info"}:
            raise
    else:
        get_version_info()

    fence = RuntimeIsolationFence(workspace)
    fence.install()
    fence_controls = verify_fence_self_controls(fence, outside_probe_dir)
    expected_self_control_blocks = len(fence.blocked_events)

    # Isolate child imports from any .env file inside an editable Hermes checkout before
    # importing run_agent (which calls load_hermes_dotenv at module import time).
    import hermes_cli.env_loader as hermes_env_loader

    hermes_env_loader.load_hermes_dotenv = lambda *a, **k: []

    import http.client
    import gateway.session_plugin_rpc as session_plugin_rpc
    import model_tools
    import run_agent
    from hermes_cli.plugins import get_plugin_manager

    # Prevent optional host tool discovery from probing external CLIs or packages.
    model_tools.get_tool_definitions = lambda **_kwargs: []
    model_tools.check_toolset_requirements = lambda: {}

    jev_transport = SyntheticJevTransport(
        preferred_skill=SKILL_NAME,
        trigger_substring="docker",
        expected_marker=jev_tag,
    )
    disallowed_jev_control = verify_disallowed_jev_destination_control()

    emitted_events: list[dict[str, Any]] = []
    emitted_signal = threading.Event()

    def _capture_session_event(session_id: str, event_type: str, payload: dict[str, Any]) -> bool:
        emitted_events.append(
            {
                "channel": "gateway.session_plugin_rpc.publish_session_event",
                "session_id": str(session_id),
                "event_type": str(event_type),
                "payload": json.loads(json.dumps(payload)),
                "text": str(payload.get("text") or ""),
                "primary": str(payload.get("primary") or ""),
            }
        )
        emitted_signal.set()
        return True

    with (
        mock.patch.dict(
            os.environ,
            {"OPENROUTER_API_KEY": jev_tag, "TYPESAFE_API_KEY": ""},
            clear=False,
        ),
        mock.patch.object(
            http.client,
            "HTTPSConnection",
            side_effect=jev_transport.connection_factory,
        ),
        mock.patch.object(
            session_plugin_rpc,
            "publish_session_event",
            side_effect=_capture_session_event,
        ),
        ScriptedChatCompletionsServer(
            [TURN_1_REPLY, TURN_2_REPLY, NEG_CTRL_REPLY],
            expected_marker=model_tag,
        ) as server,
    ):
        manager = get_plugin_manager()
        manager.discover_and_load(force=True)
        try:
            tracker = _extract_activity_tracker(manager)
            tracker_file = Path(sys.modules[type(tracker).__module__].__file__).resolve()
            if not tracker_file.is_relative_to(plugin_dir.resolve()):
                raise AssertionError("loaded plugin tracker did not resolve inside installed plugin directory")

            agent = run_agent.AIAgent(
                model="synthetic-http-model",
                provider="custom",
                api_mode="chat_completions",
                api_key=model_tag,
                base_url=server.base_url,
                quiet_mode=True,
                skip_context_files=True,
                skip_memory=True,
                max_iterations=2,
                platform="desktop",
            )

            # Turn 1: real AIAgent -> real pre_llm_call -> fake Jev seam -> real skill_view ->
            # real ActivityNoticeTracker -> real PluginContext.emit_to_session ->
            # real hermes_cli.plugin_events.emit_plugin_session_event ->
            # real localhost HTTP Chat Completions.
            turn1 = agent.run_conversation(TURN_1_PROMPT, conversation_history=[])
            if not emitted_signal.wait(timeout=5.0):
                raise AssertionError("Turn 1 did not emit an activity notice within bounded event wait")
            if not jev_transport.requests:
                raise AssertionError("Turn 1 did not invoke the fake Jev transport seam")

            # Verify Turn 1 sent the preloaded skill body over real localhost HTTP, used the
            # expected model transport auth header, and kept all secret markers out of the body.
            assert_no_rejected_http_requests(server)
            recorded_after_turn1 = server.recorded_requests()
            if len(recorded_after_turn1) != 1:
                raise AssertionError(f"expected 1 HTTP request after Turn 1, saw {len(recorded_after_turn1)}")
            if not recorded_after_turn1[0].get("expected_auth_header_seen"):
                raise AssertionError("Turn 1 HTTP transport did not carry expected model Authorization header")
            if not all(req.get("expected_auth_header_seen") for req in jev_transport.requests):
                raise AssertionError("fake Jev transport did not observe expected Jev Authorization header")
            turn1_probe_leaks = find_forbidden_markers(
                recorded_after_turn1[0]["body"],
                emitted_notices=(),
                probe_markers=probe_markers,
            )
            turn1_probe_leaks = [tag for tag in turn1_probe_leaks if tag in probe_markers]
            if turn1_probe_leaks:
                raise MarkerLeakDetectedError(turn1_probe_leaks)
            turn1_http_text = _messages_text(recorded_after_turn1[0]["body"].get("messages"))
            if "Inspect container status, port bindings, and startup logs" not in turn1_http_text:
                raise AssertionError("Turn 1 HTTP request did not include preloaded SKILL.md context")

            first_event = emitted_events[0]
            if first_event.get("event_type") != "plugin.hermes-switchyard.notice":
                raise AssertionError(f"unexpected notice wire event name: {first_event.get('event_type')!r}")
            if first_event.get("session_id") != agent.session_id:
                raise AssertionError(
                    f"notice session_id mismatch: got {first_event.get('session_id')!r}, expected {agent.session_id!r}"
                )
            payload = first_event.get("payload") or {}
            if payload.get("primary") != f"Preloaded {SKILL_NAME}":
                raise AssertionError(f"unexpected notice primary text: {payload.get('primary')!r}")
            if payload.get("hint") != "/switchyard wow":
                raise AssertionError(f"unexpected notice hint: {payload.get('hint')!r}")
            if not payload.get("turn_id"):
                raise AssertionError("emitted notice payload missing turn_id")

            emitted_texts = [
                text
                for item in emitted_events
                for text in (item.get("text"), item.get("primary"))
                if isinstance(text, str) and text
            ]
            if not any(SKILL_NAME in text and "─╱ Switchyard:" in text for text in emitted_texts):
                raise AssertionError(f"Turn 1 notice did not contain expected banner text: {emitted_events}")

            if turn1.get("final_response") != TURN_1_REPLY:
                raise AssertionError(
                    f"Turn 1 final_response was unexpectedly altered: {turn1.get('final_response')!r}"
                )

            # Verify Turn 1 persisted its verified skill load immediately (before Turn 2 runs).
            hermes_home = Path(os.environ["HERMES_HOME"]).resolve()
            receipt_path = hermes_home / "plugin-data" / "hermes-switchyard" / "receipt.json"
            history_path = hermes_home / "plugin-data" / "hermes-switchyard" / "receipt-history.jsonl"
            if not receipt_path.is_file() or not history_path.is_file():
                raise AssertionError("Turn 1 did not persist receipt.json and receipt-history.jsonl inside HERMES_HOME")
            turn1_history_records = [
                json.loads(line)
                for line in history_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            turn1_turn_id = str(payload.get("turn_id") or "")
            turn1_loaded = any(
                isinstance(rec.get("receipt"), dict)
                and rec.get("turn_id") == turn1_turn_id
                and rec["receipt"].get("selected") == SKILL_NAME
                and rec["receipt"].get("consumer_status") == "loaded"
                and rec["receipt"].get("skill_load_verified") is True
                for rec in turn1_history_records
            )
            if not turn1_loaded:
                raise AssertionError(
                    f"Turn 1 receipt-history.jsonl did not record verified load of {SKILL_NAME!r} for turn {turn1_turn_id!r}"
                )

            # Turn 2: reuse Turn 1 conversation history over real localhost HTTP.
            turn2 = agent.run_conversation(TURN_2_PROMPT, conversation_history=list(turn1.get("messages") or []))
            if turn2.get("final_response") != TURN_2_REPLY:
                raise AssertionError(
                    f"Turn 2 final_response mismatch: {turn2.get('final_response')!r}"
                )

            assert_no_rejected_http_requests(server)
            recorded_after_turn2 = server.recorded_requests()
            if len(recorded_after_turn2) != 2:
                raise AssertionError(f"expected exactly 2 HTTP requests, saw {len(recorded_after_turn2)}")

            if not recorded_after_turn2[1].get("expected_auth_header_seen"):
                raise AssertionError("Turn 2 HTTP transport did not carry expected model Authorization header")

            with tracker.lock:
                if len(tracker.turns) != 1 or len(emitted_events) != 1:
                    raise AssertionError("expected one notice from Turn 1 and silence on Turn 2")

            turn2_body = recorded_after_turn2[1]["body"]
            _assert_ordered_role_messages(
                turn2_body.get("messages"),
                (
                    ("user", TURN_1_PROMPT, "turn_1_user_prompt"),
                    ("assistant", TURN_1_REPLY, "turn_1_assistant_reply"),
                    ("user", TURN_2_PROMPT, "turn_2_user_prompt"),
                ),
            )

            assert_no_notice_or_receipt_markers(
                turn2_body,
                emitted_notices=emitted_texts,
                probe_markers=probe_markers,
            )

            # Redacted unit negative controls on every marker family (including auth-path markers).
            detector_negative_controls = verify_marker_detector_negative_controls(
                emitted_texts,
                probe_markers,
            )

            # Live two-turn HTTP negative control: inject Turn 1's real emitted notice + legacy
            # receipt into Turn 1's assistant history and assert the Turn 2 wire check FAILS
            # with BOTH emitted-notice and legacy-receipt findings.
            injected_marker = emitted_events[0]["text"]
            tainted_history = [
                {
                    **msg,
                    "content": f"{msg.get('content', '')}\n\n{injected_marker}\nReasoning: high→low · local decision",
                }
                if isinstance(msg, dict) and msg.get("role") == "assistant"
                else msg
                for msg in (turn1.get("messages") or [])
            ]
            agent.run_conversation(TURN_2_PROMPT, conversation_history=tainted_history)
            assert_no_rejected_http_requests(server)
            recorded_after_neg = server.recorded_requests()
            if len(recorded_after_neg) != 3:
                raise AssertionError(f"expected 3 HTTP requests including negative control, saw {len(recorded_after_neg)}")
            neg_body = recorded_after_neg[2]["body"]
            try:
                assert_no_notice_or_receipt_markers(
                    neg_body,
                    emitted_notices=emitted_texts,
                    probe_markers=probe_markers,
                )
            except MarkerLeakDetectedError as exc:
                required_live = {"emitted_notice[0]", "legacy_reasoning_receipt"}
                if not required_live.issubset(set(exc.findings)):
                    raise AssertionError(
                        f"live HTTP negative control missed required markers {sorted(required_live)}: {exc.findings}"
                    ) from exc
                live_negative_control = {"failed_as_expected": True, "detected_markers": exc.findings}
            else:
                raise AssertionError("live HTTP negative control failed to catch injected notice/receipt markers")

            # Fail closed if any disallowed Jev destination was attempted or any Jev request missed auth.
            assert_no_disallowed_jev_destinations(jev_transport)
            if not jev_transport.requests or not all(
                bool(req.get("expected_auth_header_seen")) for req in jev_transport.requests
            ):
                raise AssertionError("not all recorded fake Jev requests carried expected Authorization header")

            receipt_data = json.loads(receipt_path.read_text(encoding="utf-8"))
            history_records = [
                json.loads(line)
                for line in history_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            loaded_in_history = turn1_loaded

            plugin_data_files = sorted(
                p.relative_to(hermes_home).as_posix()
                for p in hermes_home.rglob("*")
                if p.is_file()
                and "plugins/hermes-switchyard" not in p.relative_to(hermes_home).as_posix()
                and not p.relative_to(hermes_home).as_posix().startswith("skills/")
                and p.name != "config.yaml"
            )

            # Confirm zero unexpected socket, DNS, or disk-write boundary attempts occurred
            # during the actual run (host startup probes such as detached scratch pruning or
            # platform checks are actively blocked by the subprocess fence and reported).
            post_self_control_blocks = fence.blocked_events[expected_self_control_blocks:]
            network_or_disk_blocks = [
                item for item in post_self_control_blocks if item[0] not in {"subprocess.Popen", "os.system", "os.posix_spawn", "os.fork"}
            ]
            blocked_subprocess_attempts = [
                item for item in post_self_control_blocks if item[0] in {"subprocess.Popen", "os.system", "os.posix_spawn", "os.fork"}
            ]
            if network_or_disk_blocks:
                raise AssertionError(
                    f"unexpected network or disk isolation violations during run: {network_or_disk_blocks}"
                )

            return {
                "ok": True,
                "http_requests": len(recorded_after_turn2),
                "http_requests_with_negative_control": len(recorded_after_neg),
                "http_rejected_requests": len(server.rejected_requests()),
                "http_discovery_probes": server.discovery_probe_count(),
                "http_streaming_used": [bool(req.get("stream")) for req in recorded_after_turn2],
                "turn1_preloaded_skill_reached_http": True,
                "transport_auth_headers_verified": {
                    "model_http": all(bool(req.get("expected_auth_header_seen")) for req in recorded_after_turn2),
                    "jev_seam": all(bool(req.get("expected_auth_header_seen")) for req in jev_transport.requests),
                },
                "jev_seam_requests": len(jev_transport.requests),
                "jev_hosts": sorted({req["host"] for req in jev_transport.requests}),
                "jev_disallowed_destination_count": len(jev_transport.disallowed_destinations),
                "jev_disallowed_destination_control": disallowed_jev_control,
                "emitted_notice_count": len(emitted_events),
                "emitted_notice_channel": {
                    "channel": first_event["channel"],
                    "event_type": first_event["event_type"],
                    "sink_stubbed": True,
                },
                "emitted_notice_texts": [item["text"] for item in emitted_events if item.get("text")],
                "turn2_retained_expected_conversation": True,
                "turn2_forbidden_markers_found": 0,
                "receipt_verified": {
                    "latest_terminal_state": receipt_data.get("terminal_state"),
                    "history_records": len(history_records),
                    "verified_load_recorded": loaded_in_history,
                },
                "detector_negative_controls": detector_negative_controls,
                "live_http_negative_control": live_negative_control,
                "audit_tripwire_self_controls": fence_controls,
                "unexpected_network_or_disk_blocks": len(network_or_disk_blocks),
                "blocked_host_subprocess_attempts": len(blocked_subprocess_attempts),
                "plugin_state_files_in_hermes_home": plugin_data_files,
                "boundaries": {
                    "real_http": [
                        "POST /v1/chat/completions over 127.0.0.1 ephemeral port (Turn 1, Turn 2, and live negative control)"
                    ],
                    "real_host": [
                        "Caller-supplied pinned Hermes PluginManager.discover_and_load on installed RELEASE_FILES copy",
                        "Unmodified AIAgent.run_conversation two-turn loop (platform='desktop')",
                        "pre_llm_call automatic skill routing hook + tools.skills_tool.skill_view + local receipt persistence",
                        "ActivityNoticeTracker + unmodified PluginContext.emit_to_session + hermes_cli.plugin_events.emit_plugin_session_event",
                    ],
                    "stubbed": [
                        "Jev API at http.client.HTTPSConnection transport seam (allowlisted openrouter.ai / api.typesafe.ai; disallowed destinations counted outside plugin exceptions)",
                        "model_tools.get_tool_definitions / check_toolset_requirements (empty synthetic tool list)",
                        "gateway.session_plugin_rpc.publish_session_event (in-process event sink standing in for headless hermes serve; does not prove live viewer delivery)",
                    ],
                    "isolation_scope": [
                        "Cooperative in-process Python sys.addaudithook tripwire (not an OS sandbox)",
                        "Linux-only /proc tagged-process and process-group cleanup check (no Windows descendant-process cleanup claim)",
                    ],
                },
            }
        finally:
            manager.unload()


def run_once(*, python_executable: str = sys.executable, timeout: float = 120.0) -> dict[str, Any]:
    """Execute one completely isolated two-turn HTTP regression run."""
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))

    from tests.e2e.isolation import (
        JEV_MARKER_ENV,
        MODEL_MARKER_ENV,
        RUN_ID_ENV,
        SYNTHETIC_CANARY_VALUE,
        assert_clean_worktree,
        build_sparse_env,
        reap_process_group_and_tagged,
        scan_workspace_for_needles,
        verify_dirty_worktree_baseline_control,
        verify_workspace_leak_scanner_negative_controls,
    )
    from tests.e2e.loopback_http import verify_rejected_http_request_control

    python_executable = _normalize_python_executable(python_executable)
    started = time.perf_counter()
    assert_clean_worktree(REPO_ROOT, phase="baseline")
    dirty_worktree_controls = verify_dirty_worktree_baseline_control()
    rejected_http_control = verify_rejected_http_request_control()
    model_tag = f"fixture-model-{uuid.uuid4().hex[:16]}"
    jev_tag = f"fixture-jev-{uuid.uuid4().hex[:16]}"
    probe_markers = {
        "model_path_marker": model_tag,
        "jev_path_marker": jev_tag,
        "synthetic_canary": SYNTHETIC_CANARY_VALUE,
    }
    workspace_scanner_controls = verify_workspace_leak_scanner_negative_controls(probe_markers)
    workspace_path_controls = verify_workspace_path_collision_controls(probe_markers)

    with (
        tempfile.TemporaryDirectory(prefix="switchyard-e2e-notice-") as temporary,
        tempfile.TemporaryDirectory(prefix="switchyard-e2e-outside-") as outside_temporary,
    ):
        workspace = Path(temporary).resolve()
        outside_probe_dir = Path(outside_temporary).resolve()
        for probe_name in ("write_probe.txt", "truncate_probe.txt", ".env"):
            (outside_probe_dir / probe_name).write_text("unchanged-outside-workspace-sentinel", encoding="utf-8")
        assert_workspace_path_unambiguous(workspace, probe_markers=probe_markers)
        hermes_home, plugin_dir, bundled_dir = _stage_installed_plugin_workspace(workspace)
        env = build_sparse_env(
            workspace,
            hermes_home,
            bundled_dir,
            canary=SYNTHETIC_CANARY_VALUE,
            pythonpath=REPO_ROOT,
        )
        env[MODEL_MARKER_ENV] = model_tag
        env[JEV_MARKER_ENV] = jev_tag
        run_id = env[RUN_ID_ENV]

        popen_kwargs: dict[str, Any] = {
            "cwd": str(REPO_ROOT),
            "env": env,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
        }
        if os.name == "posix":
            popen_kwargs["start_new_session"] = True
        elif hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP"):
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP

        proc = subprocess.Popen(
            [
                python_executable,
                str(Path(__file__).resolve()),
                "--child",
                str(workspace),
                str(plugin_dir),
                str(outside_probe_dir),
            ],
            **popen_kwargs,
        )
        pgid = proc.pid if os.name == "posix" else None
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            # Clean up process group before bounded pipe drain so an orphaned descendant
            # holding stdout/stderr open cannot hang cleanup or suppress the timeout error.
            reap_process_group_and_tagged(pgid, run_id)
            proc.kill()
            try:
                proc.communicate(timeout=5.0)
            except subprocess.TimeoutExpired:
                pass
            raise RuntimeError(f"isolated E2E child timed out after {timeout:.1f}s") from None
        finally:
            leaked_pids = reap_process_group_and_tagged(pgid, run_id)

        workspace_leak_hits = scan_workspace_for_needles(workspace, probe_markers)
        stdio_leak_labels = sorted(
            label
            for label, value in probe_markers.items()
            if value and (value in stdout or value in stderr)
        )

    assert_clean_worktree(REPO_ROOT, phase="teardown")
    elapsed_seconds = time.perf_counter() - started

    if proc.returncode != 0:
        combined = stderr or stdout
        for value in probe_markers.values():
            if value:
                combined = combined.replace(value, "[REDACTED_MARKER]")
        tail = combined[-3000:]
        raise RuntimeError(f"isolated E2E child failed (exit {proc.returncode}):\n{tail}")
    if leaked_pids:
        raise RuntimeError(f"isolated E2E child leaked background processes on teardown: {leaked_pids}")
    if workspace_leak_hits or stdio_leak_labels:
        raise RuntimeError(
            f"synthetic probe/canary marker leaked (files={workspace_leak_hits}, stdio_labels={stdio_leak_labels})"
        )

    lines = [line for line in stdout.splitlines() if line.strip()]
    if not lines:
        raise RuntimeError("isolated E2E child produced no JSON proof output")
    proof = json.loads(lines[-1])
    proof["elapsed_seconds"] = round(elapsed_seconds, 4)
    proof["dirty_worktree_baseline_controls"] = dirty_worktree_controls
    proof["rejected_http_request_control"] = rejected_http_control
    proof["workspace_leak_scanner_negative_controls"] = workspace_scanner_controls
    proof["workspace_path_collision_controls"] = workspace_path_controls
    proof["teardown"] = {
        "linux_process_cleanup_checked": os.name == "posix" and Path("/proc").is_dir(),
        "leaked_processes": len(leaked_pids),
        "worktree_unchanged": True,
        "worktree_clean": True,
        "marker_leak_matches": sum(len(paths) for paths in workspace_leak_hits.values()) + len(stdio_leak_labels),
    }
    return proof


def _check_hermes_runtime_available(python_executable: str) -> None:
    """Fail closed (no skip) if the target interpreter lacks pinned Hermes modules.

    Uses ``importlib.util.find_spec`` inside a sparse disposable environment so preflight
    avoids importing ``run_agent`` (whose top-level loads dotenv); on the pinned Hermes
    revision the ``hermes_cli`` package initializer does not load dotenv.
    """
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from tests.e2e.isolation import build_sparse_env

    python_executable = _normalize_python_executable(python_executable)
    with tempfile.TemporaryDirectory(prefix="switchyard-e2e-probe-") as temporary:
        workspace = Path(temporary).resolve()
        hermes_home = workspace / "hermes_home"
        bundled = workspace / "bundled"
        hermes_home.mkdir(parents=True, exist_ok=True)
        bundled.mkdir(parents=True, exist_ok=True)
        env = build_sparse_env(workspace, hermes_home, bundled, pythonpath=REPO_ROOT)
        probe = subprocess.run(
            [
                python_executable,
                "-c",
                (
                    "import importlib.util, sys; "
                    "missing = [m for m in ('hermes_cli.plugins', 'run_agent') "
                    "if importlib.util.find_spec(m) is None]; "
                    "print(','.join(missing), file=sys.stderr) if missing else None; "
                    "sys.exit(1 if missing else 0)"
                ),
            ],
            cwd=str(workspace),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
    if probe.returncode != 0:
        detail = (probe.stderr or probe.stdout).strip().splitlines()[-1:] or ["module specs missing"]
        raise RuntimeError(
            "pinned native Hermes runtime is required (zero skips); "
            f"target interpreter is missing required Hermes module specs: {detail[0]}"
        )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=1, help="Number of consecutive runs (retries=0).")
    parser.add_argument("--json", action="store_true", help="Emit full JSON summary to stdout.")
    parser.add_argument("--python", default=sys.executable, help="Hermes-capable Python interpreter.")
    parser.add_argument("--timeout", type=float, default=120.0, help="Per-run child timeout in seconds.")
    parser.add_argument(
        "--child",
        nargs=3,
        metavar=("WORKSPACE", "PLUGIN_DIR", "OUTSIDE_PROBE_DIR"),
        help=argparse.SUPPRESS,
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.child:
        workspace, plugin_dir, outside_probe_dir = (
            Path(args.child[0]),
            Path(args.child[1]),
            Path(args.child[2]),
        )
        proof = _child_run(workspace, plugin_dir, outside_probe_dir)
        print(json.dumps(proof, sort_keys=True))
        return 0

    if args.repeat < 1:
        print("ERROR: --repeat must be >= 1", file=sys.stderr)
        return 2

    python_executable = _normalize_python_executable(args.python)
    try:
        assert_workspace_path_unambiguous(Path(tempfile.gettempdir()))
        _check_hermes_runtime_available(python_executable)
        runs: list[dict[str, Any]] = []
        total_started = time.perf_counter()
        for index in range(1, args.repeat + 1):
            proof = run_once(python_executable=python_executable, timeout=args.timeout)
            proof["run_index"] = index
            runs.append(proof)
        total_elapsed = round(time.perf_counter() - total_started, 4)
    except Exception as exc:  # noqa: BLE001 -- top-level CLI error reporting
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1

    durations = [float(run["elapsed_seconds"]) for run in runs]
    summary = {
        "ok": True,
        "runs": len(runs),
        "passed": len(runs),
        "retries": 0,
        "skips": 0,
        "elapsed_seconds": {
            "total": total_elapsed,
            "min": round(min(durations), 4),
            "median": round(statistics.median(durations), 4),
            "max": round(max(durations), 4),
        },
        "latest": runs[-1],
    }
    if args.json:
        print(json.dumps(summary, indent=2, sort_keys=True))
    else:
        latest = runs[-1]
        print(
            f"PASS: {summary['passed']}/{summary['runs']} two-turn HTTP notice regression runs "
            f"(retries=0, skips=0, total={total_elapsed:.3f}s, "
            f"min={summary['elapsed_seconds']['min']:.3f}s, "
            f"median={summary['elapsed_seconds']['median']:.3f}s, "
            f"max={summary['elapsed_seconds']['max']:.3f}s)"
        )
        print(f"  Real HTTP requests (turns 1-2): {latest['http_requests']} (with live negative control: {latest['http_requests_with_negative_control']})")
        print(
            f"  Stubbed Jev seam requests: {latest['jev_seam_requests']} "
            f"(hosts: {', '.join(latest['jev_hosts'])}, "
            f"disallowed_count={latest['jev_disallowed_destination_count']})"
        )
        print(
            f"  Turn 1 notices emitted: {latest['emitted_notice_count']} "
            f"(event={latest['emitted_notice_channel']['event_type']}, "
            f"stubbed_sink={latest['emitted_notice_channel']['channel']})"
        )
        print(f"  Turn 2 forbidden markers found: {latest['turn2_forbidden_markers_found']}")
        print(f"  Live HTTP negative control caught: {', '.join(latest['live_http_negative_control']['detected_markers'])}")
        print(f"  Boundaries — real HTTP: {'; '.join(latest['boundaries']['real_http'])}")
        print(f"  Boundaries — stubbed: {'; '.join(latest['boundaries']['stubbed'])}")
        print(f"  Boundaries — isolation scope: {'; '.join(latest['boundaries']['isolation_scope'])}")
        print(
            f"  Teardown: linux_process_cleanup_checked={latest['teardown']['linux_process_cleanup_checked']}, "
            f"leaked_processes={latest['teardown']['leaked_processes']}, "
            f"worktree_unchanged={latest['teardown']['worktree_unchanged']}, "
            f"worktree_clean={latest['teardown']['worktree_clean']}, "
            f"marker_leak_matches={latest['teardown']['marker_leak_matches']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
