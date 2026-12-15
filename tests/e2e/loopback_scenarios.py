#!/usr/bin/env python3
"""Standalone offline Tier 1 loopback E2E scenarios for Hermes Switchyard (#300).

Explicitly lives outside ``unittest`` discovery (``tests/e2e/`` has no ``__init__.py`` and
no ``test*.py`` files) so ``python -m unittest discover -s tests`` and
``scripts/run_tests_parallel.py`` are unaffected.

Scenarios exercised against the caller-supplied pinned Hermes runtime and a real
localhost ``127.0.0.1`` OpenAI Chat Completions HTTP server:
1. ``two_turn_notice_isolation``: delegates to ``tests/e2e/notice_http_regression.py`` to
   keep the #321 two-turn inline activity notice + receipt + clean Turn 2 regression intact.
2. ``abstention_and_no_skill_gate``: proves zero-middleware defaults, local no-skill gate
   short-circuit (0 Jev calls) and hosted Jev no-fit abstention (``hosted_abstention``)
   across a two-turn ``AIAgent`` session, zero notices/preloads, and exact ``receipt.json`` /
   ``receipt-history.jsonl`` persistence without unrelated state files.
3. ``jev_fault_injection_fail_closed``: exercises ``http_5xx`` (503), ``malformed_json``, and
   ``malformed_schema`` Jev replies across consecutive ``AIAgent`` turns, proving fail-closed
   ``hosted_failure`` receipts with closed-set ``hosted_error_detail`` codes, zero fault
   sentinel leakage, and clean model fallback answers.
4. ``adaptive_effort_wire_off_and_on``: proves default-off registers zero ``llm_request``
   middleware and leaves HTTP ``reasoning_effort`` untouched (``high``) with zero files in
   ``plugin-data``, whereas opt-in ``adaptive_reasoning_effort: true`` registers one
   ``llm_request`` middleware and exercises local trivial bypass (``low``), hosted lowering
   (``low``), high-stakes veto (``high``), and 503 fail-safe (``high``) on the real HTTP
   wire plus ``0600`` schema-valid ``effort-history.jsonl`` persistence.

What crosses real HTTP vs what is stubbed:
- Real HTTP: ``POST /v1/chat/completions`` (SSE streaming) over loopback
  ``http://127.0.0.1:<ephemeral>/v1``.
- Real host (caller-supplied pinned runtime): ``PluginManager.discover_and_load`` on an
  installed ``RELEASE_FILES`` copy, unmodified ``AIAgent.run_conversation`` (``platform='desktop'``),
  Hermes's bundled ``custom`` model-provider profile (staged into disposable
  ``HERMES_BUNDLED_PLUGINS`` only for Scenario 4), real hooks/middleware, and local receipt
  persistence inside disposable ``HERMES_HOME``.
- Stubbed: Jev API at the existing ``http.client.HTTPSConnection`` seam (allowlisting only
  ``openrouter.ai`` / ``api.typesafe.ai``), empty ``model_tools`` discovery, and the in-process
  ``gateway.session_plugin_rpc.publish_session_event`` sink.
- Isolation limits: cooperative in-process Python ``sys.addaudithook`` tripwire (not an OS
  sandbox) and Linux-only ``/proc`` tagged-process and process-group cleanup verification.

Zero sleeps, zero retries, zero skips, zero raw captures, zero external network calls.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import stat
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]


def _ensure_repo_on_path() -> None:
    root = str(REPO_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)

SCENARIO_NAMES: tuple[str, ...] = (
    "two_turn_notice_isolation",
    "abstention_and_no_skill_gate",
    "jev_fault_injection_fail_closed",
    "adaptive_effort_wire_off_and_on",
)

FAULT_503_ENV = "SWITCHYARD_E2E_FAULT_503_SENTINEL"
FAULT_BAD_JSON_ENV = "SWITCHYARD_E2E_FAULT_JSON_SENTINEL"
FAULT_BAD_SCHEMA_ENV = "SWITCHYARD_E2E_FAULT_SCHEMA_SENTINEL"

_SKILL_CATALOG: tuple[tuple[str, str, str], ...] = (
    (
        "docker-management",
        "Diagnose Docker Compose services and container startup issues.",
        "Inspect container status, port bindings, and startup logs for the service.\n",
    ),
    (
        "systemd-services",
        "Diagnose systemd unit services and daemon startup issues.",
        "Inspect unit status, journald entries, and daemon startup ordering.\n",
    ),
)

_FAILURE_CODES = frozenset(
    {
        "passed",
        "runtime_unavailable",
        "baseline_dirty",
        "assertion_failed",
        "child_failed",
        "timeout",
        "isolation_leak",
        "unexpected_error",
    }
)


def _stage_scenario_workspace(
    workspace: Path,
    *,
    settings_yaml: str,
    include_skills: bool,
) -> tuple[Path, Path, Path]:
    """Install exact ``RELEASE_FILES`` plugin copy and synthetic config into disposable HERMES_HOME."""
    from scripts.build_release import RELEASE_FILES

    hermes_home = workspace / "hermes_home"
    plugin_dir = hermes_home / "plugins" / "hermes-switchyard"
    for relative in RELEASE_FILES:
        target = plugin_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO_ROOT / relative, target)

    if include_skills:
        for name, description, body in _SKILL_CATALOG:
            skill_dir = hermes_home / "skills" / "devops" / name
            skill_dir.mkdir(parents=True, exist_ok=True)
            (skill_dir / "SKILL.md").write_text(
                f"---\nname: {name}\ndescription: {description}\n---\n# {name}\n\n{body}",
                encoding="utf-8",
            )

    (hermes_home / "config.yaml").write_text(settings_yaml, encoding="utf-8")
    bundled_dir = workspace / "bundled_plugins"
    bundled_dir.mkdir(parents=True, exist_ok=True)
    return hermes_home, plugin_dir, bundled_dir


def _stage_bundled_custom_provider(bundled_dir: Path) -> None:
    """Copy Hermes's bundled ``custom`` provider plugin into disposable ``HERMES_BUNDLED_PLUGINS``."""
    try:
        import plugins as hermes_bundled_plugins
    except ModuleNotFoundError as exc:
        if exc.name != "plugins":
            raise
        raise RuntimeError(
            "pinned native Hermes bundled plugins package is required (zero skips)"
        ) from exc

    bundled_root = Path(hermes_bundled_plugins.__file__).resolve().parent
    custom_src = bundled_root / "model-providers" / "custom"
    custom_dst = bundled_dir / "model-providers" / "custom"
    custom_dst.mkdir(parents=True, exist_ok=True)
    for filename in ("plugin.yaml", "__init__.py"):
        src_file = custom_src / filename
        if not src_file.is_file():
            raise RuntimeError(f"pinned Hermes custom provider plugin missing {filename}")
        shutil.copyfile(src_file, custom_dst / filename)


def _assert_zero_default_middleware(manager: Any) -> None:
    """Fail closed if clean-install / default-off middleware or blocking hooks appear."""
    loaded_names = sorted(getattr(manager, "_plugins", {}))
    if loaded_names != ["hermes-switchyard"]:
        raise AssertionError(f"unexpected loaded plugins: {loaded_names}")
    middleware = getattr(manager, "_middleware", {})
    hooks = getattr(manager, "_hooks", {})
    for mw_name in ("llm_request", "tool_execution"):
        if middleware.get(mw_name):
            raise AssertionError(f"unexpected {mw_name} middleware registered by default")
    for hook_name in ("pre_tool_call", "transform_llm_output"):
        if hooks.get(hook_name):
            raise AssertionError(f"unexpected {hook_name} hook registered by default")


def _assert_adaptive_effort_surface(manager: Any, plugin_dir: Path) -> Any:
    """Verify exactly one installed ``llm_request`` middleware callback and no extra blocking hooks."""
    loaded_names = sorted(getattr(manager, "_plugins", {}))
    if loaded_names != ["hermes-switchyard"]:
        raise AssertionError(f"unexpected loaded plugins: {loaded_names}")
    middleware = getattr(manager, "_middleware", {})
    hooks = getattr(manager, "_hooks", {})
    llm_callbacks = middleware.get("llm_request") or []
    if len(llm_callbacks) != 1:
        raise AssertionError(f"expected exactly 1 llm_request callback, saw {len(llm_callbacks)}")
    if middleware.get("tool_execution"):
        raise AssertionError("unexpected tool_execution middleware registered")
    for hook_name in ("pre_tool_call", "transform_llm_output"):
        if hooks.get(hook_name):
            raise AssertionError(f"unexpected {hook_name} hook registered")
    controller = getattr(llm_callbacks[0], "__self__", None)
    if controller is None:
        raise AssertionError("llm_request callback missing controller __self__")
    controller_module = sys.modules.get(type(controller).__module__)
    controller_file = getattr(controller_module, "__file__", None)
    if not controller_file or not Path(controller_file).resolve().is_relative_to(plugin_dir.resolve()):
        raise AssertionError("adaptive effort controller did not resolve inside installed plugin directory")
    return controller


def _assert_wire_efforts(
    recorded_requests: Sequence[Mapping[str, Any]],
    expected_efforts: Sequence[str],
    *,
    label: str,
) -> None:
    """Assert every loopback Chat Completions HTTP request carried the expected ``reasoning_effort``."""
    actual = [
        (req.get("body") or {}).get("reasoning_effort")
        for req in recorded_requests
    ]
    if list(actual) != list(expected_efforts):
        raise AssertionError(
            f"{label}: expected HTTP wire reasoning_effort {list(expected_efforts)}, got {actual}"
        )


def verify_effort_wire_assertion_control() -> dict[str, bool]:
    """Negative control proving wire effort assertion catches both unexpected lowering and missed lowering."""
    results: dict[str, bool] = {}
    try:
        _assert_wire_efforts(
            [{"body": {"reasoning_effort": "high"}}, {"body": {"reasoning_effort": "low"}}],
            ["high", "high"],
            label="default_off_control",
        )
    except AssertionError:
        results["unexpected_default_off_mutation_caught"] = True
    else:
        raise AssertionError("effort wire control did not catch unexpected default-off mutation")

    try:
        _assert_wire_efforts(
            [
                {"body": {"reasoning_effort": "high"}},
                {"body": {"reasoning_effort": "low"}},
                {"body": {"reasoning_effort": "high"}},
                {"body": {"reasoning_effort": "high"}},
            ],
            ["low", "low", "high", "high"],
            label="opt_in_missed_lowering_control",
        )
    except AssertionError:
        results["missed_opt_in_lowering_caught"] = True
    else:
        raise AssertionError("effort wire control did not catch missed opt-in lowering")
    return results


def _plugin_data_files(hermes_home: Path) -> list[str]:
    data_root = hermes_home / "plugin-data"
    if not data_root.exists():
        return []
    return sorted(
        path.relative_to(data_root).as_posix()
        for path in data_root.rglob("*")
        if path.is_file()
    )


def _assert_plugin_data_files(
    hermes_home: Path,
    *,
    expected_non_lock: set[str],
    allowed_locks: set[str],
) -> list[str]:
    """Assert exact persisted files under ``HERMES_HOME/plugin-data`` and 0700/0600 POSIX modes."""
    actual = set(_plugin_data_files(hermes_home))
    non_lock = {entry for entry in actual if not entry.endswith(".lock")}
    if non_lock != expected_non_lock:
        raise AssertionError(
            f"unexpected plugin-data artifacts: expected {sorted(expected_non_lock)}, saw {sorted(non_lock)}"
        )
    unexpected = actual - (expected_non_lock | allowed_locks)
    if unexpected:
        raise AssertionError(f"unexpected sidecar files in plugin-data: {sorted(unexpected)}")
    if os.name != "nt" and expected_non_lock:
        data_root = hermes_home / "plugin-data"
        plugin_data_dir = data_root / "hermes-switchyard"
        dir_mode = stat.S_IMODE(plugin_data_dir.lstat().st_mode)
        if dir_mode != 0o700:
            raise AssertionError(f"expected 0700 plugin-data directory mode, saw {oct(dir_mode)}")
        for relative in expected_non_lock:
            file_mode = stat.S_IMODE((data_root / relative).lstat().st_mode)
            if file_mode != 0o600:
                raise AssertionError(f"expected 0600 file mode for {relative}, saw {oct(file_mode)}")
    return sorted(actual)


def _prepare_child_context(
    workspace: Path,
    outside_probe_dir: Path,
    *,
    extra_marker_envs: Mapping[str, str] = (),
) -> tuple[dict[str, str], dict[str, bool], Any, int, str, str]:
    """Pop markers, verify sparse env, warm Hermes version_info, and install audit tripwire."""
    _ensure_repo_on_path()
    from tests.e2e.isolation import (
        CANARY_ENV,
        JEV_MARKER_ENV,
        MODEL_MARKER_ENV,
        RuntimeIsolationFence,
        verify_fence_self_controls,
    )
    canary = os.environ.get(CANARY_ENV, "")
    model_tag = os.environ.pop(MODEL_MARKER_ENV, "")
    jev_tag = os.environ.pop(JEV_MARKER_ENV, "")
    if not model_tag or not jev_tag or model_tag == jev_tag:
        raise AssertionError("distinct synthetic model and Jev markers are required")
    probe_markers: dict[str, str] = {
        "model_path_marker": model_tag,
        "jev_path_marker": jev_tag,
        "synthetic_canary": canary,
    }
    for label, env_key in dict(extra_marker_envs).items():
        value = os.environ.pop(env_key, "")
        if not value:
            raise AssertionError(f"missing required synthetic fault sentinel for {label}")
        probe_markers[label] = value
    non_empty_values = [value for value in probe_markers.values() if value]
    if len(set(non_empty_values)) != len(non_empty_values):
        raise AssertionError("probe marker and fault sentinel values must be distinct")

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
    # cooperative zero-subprocess audit tripwire.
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

    import hermes_cli.env_loader as hermes_env_loader

    hermes_env_loader.load_hermes_dotenv = lambda *a, **k: []
    return probe_markers, fence_controls, fence, expected_self_control_blocks, model_tag, jev_tag


def _assert_child_fence_clean(fence: Any, expected_self_control_blocks: int) -> tuple[int, int]:
    post_self_control_blocks = fence.blocked_events[expected_self_control_blocks:]
    subprocess_events = {"subprocess.Popen", "os.system", "os.posix_spawn", "os.fork"}
    network_or_disk_blocks = [
        item for item in post_self_control_blocks if item[0] not in subprocess_events
    ]
    blocked_subprocess_attempts = [
        item for item in post_self_control_blocks if item[0] in subprocess_events
    ]
    if network_or_disk_blocks:
        raise AssertionError(
            f"unexpected network or disk isolation violations during run: {network_or_disk_blocks}"
        )
    return len(network_or_disk_blocks), len(blocked_subprocess_attempts)


def _assert_http_requests_clean(
    requests: Sequence[Mapping[str, Any]],
    *,
    probe_markers: Mapping[str, str],
    forbidden_substrings: Sequence[str] = (),
) -> None:
    """Assert expected transport auth, zero forbidden markers, and zero unexpected prompt injections."""
    _ensure_repo_on_path()
    from tests.e2e.notice_http_regression import _messages_text, assert_no_notice_or_receipt_markers
    for req in requests:
        if not req.get("expected_auth_header_seen"):
            raise AssertionError("HTTP transport did not carry expected model Authorization header")
        body = req.get("body") or {}
        assert_no_notice_or_receipt_markers(body, emitted_notices=(), probe_markers=probe_markers)
        text = _messages_text(body.get("messages"))
        for marker in forbidden_substrings:
            if marker and marker in text:
                raise AssertionError(f"unexpected skill preload/body text leaked into HTTP request: {marker!r}")


def _child_abstention_and_no_skill_gate(
    workspace: Path,
    plugin_dir: Path,
    outside_probe_dir: Path,
) -> dict[str, Any]:
    _ensure_repo_on_path()
    from tests.e2e.loopback_http import (
        ScriptedChatCompletionsServer,
        SyntheticJevTransport,
        assert_no_disallowed_jev_destinations,
        assert_no_rejected_http_requests,
        verify_disallowed_jev_destination_control,
        verify_jev_fault_modes_control,
    )
    from tests.e2e.notice_http_regression import (
        SKILL_NAME,
        _assert_ordered_role_messages,
        _extract_activity_tracker,
        verify_marker_detector_negative_controls,
    )

    probe_markers, fence_controls, fence, expected_blocks, model_tag, jev_tag = _prepare_child_context(
        workspace, outside_probe_dir
    )

    import http.client
    import gateway.session_plugin_rpc as session_plugin_rpc
    import model_tools
    import run_agent
    from hermes_cli.plugins import get_plugin_manager

    model_tools.get_tool_definitions = lambda **_kwargs: []
    model_tools.check_toolset_requirements = lambda: {}

    jev_transport = SyntheticJevTransport(
        preferred_skill=SKILL_NAME,
        trigger_substring="docker",
        expected_marker=jev_tag,
    )
    jev_transport.set_mode("abstain")
    disallowed_jev_control = verify_disallowed_jev_destination_control()
    jev_fault_control = verify_jev_fault_modes_control()

    emitted_events: list[dict[str, Any]] = []

    def _capture_session_event(session_id: str, event_type: str, payload: dict[str, Any]) -> bool:
        emitted_events.append(
            {
                "session_id": str(session_id),
                "event_type": str(event_type),
                "text": str(payload.get("text") or ""),
            }
        )
        return True

    prompt_1 = "Draft a concise release announcement paragraph for the quarterly changelog."
    reply_1 = "Synthetic abstention scenario turn one reply."
    prompt_2 = "Review generic Windows service startup ordering in an offline lab."
    reply_2 = "Synthetic abstention scenario turn two reply."
    forbidden_skill_fragments = (
        '[Switchyard pre-loaded skill: "',
        "--- SKILL.md: ",
        "Inspect container status, port bindings, and startup logs",
        "Inspect unit status, journald entries, and daemon startup ordering",
    )

    with (
        mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": jev_tag, "TYPESAFE_API_KEY": ""}, clear=False),
        mock.patch.object(http.client, "HTTPSConnection", side_effect=jev_transport.connection_factory),
        mock.patch.object(session_plugin_rpc, "publish_session_event", side_effect=_capture_session_event),
        ScriptedChatCompletionsServer([reply_1, reply_2], expected_marker=model_tag) as server,
    ):
        manager = get_plugin_manager()
        manager.discover_and_load(force=True)
        try:
            _assert_zero_default_middleware(manager)
            tracker = _extract_activity_tracker(manager)
            tracker_file = Path(sys.modules[type(tracker).__module__].__file__).resolve()
            if not tracker_file.is_relative_to(plugin_dir.resolve()):
                raise AssertionError("loaded plugin tracker did not resolve inside installed plugin directory")
            receipt_history_mod = sys.modules.get("hermes_plugins.hermes_switchyard.hermes_switchyard.receipt_history")
            if receipt_history_mod is None or not hasattr(receipt_history_mod, "validate_history_record"):
                raise AssertionError("installed plugin receipt_history validator not loaded")
            validate_history_record = receipt_history_mod.validate_history_record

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
            hermes_home = Path(os.environ["HERMES_HOME"]).resolve()
            receipt_path = hermes_home / "plugin-data" / "hermes-switchyard" / "receipt.json"
            history_path = hermes_home / "plugin-data" / "hermes-switchyard" / "receipt-history.jsonl"

            # Turn 1: local_no_skill_gate short-circuits before hosted Jev.
            turn1 = agent.run_conversation(prompt_1, conversation_history=[])
            if turn1.get("final_response") != reply_1:
                raise AssertionError("Turn 1 final_response mismatch")
            if jev_transport.requests:
                raise AssertionError("Turn 1 local_no_skill_gate unexpectedly called Jev")
            if emitted_events:
                raise AssertionError("Turn 1 unexpectedly emitted an activity notice")
            assert_no_rejected_http_requests(server)
            req_after_turn1 = server.recorded_requests()
            if len(req_after_turn1) != 1:
                raise AssertionError(f"expected 1 HTTP request after Turn 1, saw {len(req_after_turn1)}")
            _assert_http_requests_clean(
                req_after_turn1, probe_markers=probe_markers, forbidden_substrings=forbidden_skill_fragments
            )
            receipt_1 = json.loads(receipt_path.read_text(encoding="utf-8"))
            if (
                receipt_1.get("terminal_state") != "hosted_skipped"
                or receipt_1.get("abstention_reason") != "local_no_skill_gate"
                or receipt_1.get("hosted_attempted") is not False
                or receipt_1.get("selected") is not None
                or receipt_1.get("delivery_status") != "not_delivered"
                or receipt_1.get("adoption_status") != "not_applicable"
                or receipt_1.get("advisory_only") is not True
            ):
                raise AssertionError(f"Turn 1 receipt mismatch: {receipt_1}")

            # Turn 2: hosted Jev abstention.
            turn2 = agent.run_conversation(prompt_2, conversation_history=list(turn1.get("messages") or []))
            if turn2.get("final_response") != reply_2:
                raise AssertionError("Turn 2 final_response mismatch")
            if not jev_transport.requests:
                raise AssertionError("Turn 2 abstention case did not call synthetic Jev seam")
            if emitted_events:
                raise AssertionError("Turn 2 unexpectedly emitted an activity notice")
            assert_no_rejected_http_requests(server)
            req_after_turn2 = server.recorded_requests()
            if len(req_after_turn2) != 2:
                raise AssertionError(f"expected 2 HTTP requests after Turn 2, saw {len(req_after_turn2)}")
            _assert_http_requests_clean(
                req_after_turn2, probe_markers=probe_markers, forbidden_substrings=forbidden_skill_fragments
            )
            _assert_ordered_role_messages(
                req_after_turn2[1]["body"].get("messages"),
                (
                    ("user", prompt_1, "turn_1_user_prompt"),
                    ("assistant", reply_1, "turn_1_assistant_reply"),
                    ("user", prompt_2, "turn_2_user_prompt"),
                ),
            )

            assert_no_disallowed_jev_destinations(jev_transport)
            if not all(bool(req.get("expected_auth_header_seen")) for req in jev_transport.requests):
                raise AssertionError("Jev requests did not carry expected Authorization header")

            receipt_2 = json.loads(receipt_path.read_text(encoding="utf-8"))
            if (
                receipt_2.get("terminal_state") != "hosted_abstention"
                or receipt_2.get("hosted_attempted") is not True
                or receipt_2.get("hosted_succeeded") is not True
                or receipt_2.get("selected") is not None
                or receipt_2.get("delivery_status") != "not_delivered"
                or receipt_2.get("adoption_status") != "not_applicable"
                or receipt_2.get("advisory_only") is not True
            ):
                raise AssertionError(f"Turn 2 receipt mismatch: {receipt_2}")

            history_records = [
                json.loads(line)
                for line in history_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            if len(history_records) != 2 or not all(validate_history_record(rec) for rec in history_records):
                raise AssertionError("receipt-history.jsonl did not contain 2 schema-valid records")
            states = [rec["receipt"]["terminal_state"] for rec in history_records]
            if states != ["hosted_skipped", "hosted_abstention"]:
                raise AssertionError(f"unexpected terminal_state history sequence: {states}")
            if any(rec.get("session_id") != agent.session_id for rec in history_records):
                raise AssertionError("receipt-history.jsonl session_id mismatch")
            if any(rec["receipt"].get("consumer_status") == "loaded" for rec in history_records):
                raise AssertionError("unexpected skill load recorded in abstention scenario")

            plugin_data_files = _assert_plugin_data_files(
                hermes_home,
                expected_non_lock={
                    "hermes-switchyard/receipt.json",
                    "hermes-switchyard/receipt-history.jsonl",
                },
                allowed_locks={"hermes-switchyard/receipt-history.lock"},
            )
            detector_controls = verify_marker_detector_negative_controls((), probe_markers)
            net_blocks, subproc_blocks = _assert_child_fence_clean(fence, expected_blocks)
            return {
                "ok": True,
                "scenario": "abstention_and_no_skill_gate",
                "http_requests": len(req_after_turn2),
                "http_rejected_requests": len(server.rejected_requests()),
                "jev_seam_requests": len(jev_transport.requests),
                "jev_hosts": sorted({req["host"] for req in jev_transport.requests}),
                "jev_disallowed_destination_count": len(jev_transport.disallowed_destinations),
                "emitted_notice_count": len(emitted_events),
                "zero_middleware_verified": True,
                "receipt_terminal_states": states,
                "plugin_data_files": plugin_data_files,
                "detector_negative_controls": detector_controls,
                "disallowed_jev_control": disallowed_jev_control,
                "jev_fault_modes_control": jev_fault_control,
                "audit_tripwire_self_controls": fence_controls,
                "unexpected_network_or_disk_blocks": net_blocks,
                "blocked_host_subprocess_attempts": subproc_blocks,
            }
        finally:
            manager.unload()


def _child_jev_fault_injection(
    workspace: Path,
    plugin_dir: Path,
    outside_probe_dir: Path,
) -> dict[str, Any]:
    _ensure_repo_on_path()
    from tests.e2e.loopback_http import (
        ScriptedChatCompletionsServer,
        SyntheticJevTransport,
        assert_no_disallowed_jev_destinations,
        assert_no_rejected_http_requests,
    )
    from tests.e2e.notice_http_regression import (
        SKILL_NAME,
        _assert_ordered_role_messages,
        _extract_activity_tracker,
        verify_marker_detector_negative_controls,
    )

    probe_markers, fence_controls, fence, expected_blocks, model_tag, jev_tag = _prepare_child_context(
        workspace,
        outside_probe_dir,
        extra_marker_envs={
            "fault_503_sentinel": FAULT_503_ENV,
            "fault_bad_json_sentinel": FAULT_BAD_JSON_ENV,
            "fault_bad_schema_sentinel": FAULT_BAD_SCHEMA_ENV,
        },
    )

    import http.client
    import gateway.session_plugin_rpc as session_plugin_rpc
    import model_tools
    import run_agent
    from hermes_cli.plugins import get_plugin_manager

    model_tools.get_tool_definitions = lambda **_kwargs: []
    model_tools.check_toolset_requirements = lambda: {}

    jev_transport = SyntheticJevTransport(
        preferred_skill=SKILL_NAME,
        trigger_substring="docker",
        expected_marker=jev_tag,
    )
    emitted_events: list[dict[str, Any]] = []

    def _capture_session_event(session_id: str, event_type: str, payload: dict[str, Any]) -> bool:
        emitted_events.append({"event_type": str(event_type), "text": str(payload.get("text") or "")})
        return True

    cases = [
        (
            "http_5xx",
            503,
            probe_markers["fault_503_sentinel"],
            "Check macOS launchd service startup plist permissions.",
            "Synthetic fault scenario turn one reply.",
            "transport_or_execution_failure",
            "http_5xx",
        ),
        (
            "malformed_json",
            200,
            probe_markers["fault_bad_json_sentinel"],
            "Audit FreeBSD rc.d service startup script ordering.",
            "Synthetic fault scenario turn two reply.",
            "transport_or_execution_failure",
            "invalid_response",
        ),
        (
            "malformed_schema",
            200,
            probe_markers["fault_bad_schema_sentinel"],
            "Inspect Solaris SMF service startup milestone dependencies.",
            "Synthetic fault scenario turn three reply.",
            "validation_failure",
            "validation_failure",
        ),
    ]
    forbidden_skill_fragments = (
        '[Switchyard pre-loaded skill: "',
        "--- SKILL.md: ",
        "Inspect container status, port bindings, and startup logs",
        "Inspect unit status, journald entries, and daemon startup ordering",
    )

    with (
        mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": jev_tag, "TYPESAFE_API_KEY": ""}, clear=False),
        mock.patch.object(http.client, "HTTPSConnection", side_effect=jev_transport.connection_factory),
        mock.patch.object(session_plugin_rpc, "publish_session_event", side_effect=_capture_session_event),
        ScriptedChatCompletionsServer([case[4] for case in cases], expected_marker=model_tag) as server,
    ):
        manager = get_plugin_manager()
        manager.discover_and_load(force=True)
        try:
            _assert_zero_default_middleware(manager)
            tracker = _extract_activity_tracker(manager)
            tracker_file = Path(sys.modules[type(tracker).__module__].__file__).resolve()
            if not tracker_file.is_relative_to(plugin_dir.resolve()):
                raise AssertionError("loaded plugin tracker did not resolve inside installed plugin directory")
            receipt_history_mod = sys.modules.get("hermes_plugins.hermes_switchyard.hermes_switchyard.receipt_history")
            if receipt_history_mod is None or not hasattr(receipt_history_mod, "validate_history_record"):
                raise AssertionError("installed plugin receipt_history validator not loaded")
            validate_history_record = receipt_history_mod.validate_history_record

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
            hermes_home = Path(os.environ["HERMES_HOME"]).resolve()
            receipt_path = hermes_home / "plugin-data" / "hermes-switchyard" / "receipt.json"
            history_path = hermes_home / "plugin-data" / "hermes-switchyard" / "receipt-history.jsonl"

            history: list[dict[str, Any]] = []
            for idx, (mode, status, sentinel, prompt, reply, expected_err, expected_detail) in enumerate(cases, 1):
                if mode == "http_5xx":
                    jev_transport.set_mode(mode, status=status, sentinel=sentinel)
                else:
                    jev_transport.set_mode(mode, sentinel=sentinel)
                jev_before = len(jev_transport.requests)
                result = agent.run_conversation(prompt, conversation_history=history)
                if result.get("final_response") != reply:
                    raise AssertionError(f"fault turn {idx} final_response mismatch")
                if len(jev_transport.requests) - jev_before != 1:
                    raise AssertionError(
                        f"fault turn {idx} expected exactly 1 Jev call (no retries), saw {len(jev_transport.requests) - jev_before}"
                    )
                if emitted_events:
                    raise AssertionError(f"fault turn {idx} unexpectedly emitted an activity notice")
                receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                if (
                    receipt.get("terminal_state") != "hosted_failure"
                    or receipt.get("selected") is not None
                    or receipt.get("hosted_attempted") is not True
                    or receipt.get("hosted_succeeded") is not False
                    or receipt.get("hosted_error") != expected_err
                    or receipt.get("hosted_error_detail") != expected_detail
                    or receipt.get("delivery_status") != "not_delivered"
                    or receipt.get("adoption_status") != "not_applicable"
                    or receipt.get("advisory_only") is not True
                ):
                    raise AssertionError(f"fault turn {idx} receipt mismatch: {receipt}")
                history = list(result.get("messages") or [])

            assert_no_rejected_http_requests(server)
            recorded = server.recorded_requests()
            if len(recorded) != len(cases):
                raise AssertionError(f"expected {len(cases)} HTTP requests, saw {len(recorded)}")
            _assert_http_requests_clean(
                recorded, probe_markers=probe_markers, forbidden_substrings=forbidden_skill_fragments
            )
            _assert_ordered_role_messages(
                recorded[-1]["body"].get("messages"),
                (
                    ("user", cases[0][3], "turn_1_user_prompt"),
                    ("assistant", cases[0][4], "turn_1_assistant_reply"),
                    ("user", cases[1][3], "turn_2_user_prompt"),
                    ("assistant", cases[1][4], "turn_2_assistant_reply"),
                    ("user", cases[2][3], "turn_3_user_prompt"),
                ),
            )
            assert_no_disallowed_jev_destinations(jev_transport)
            if not all(bool(req.get("expected_auth_header_seen")) for req in jev_transport.requests):
                raise AssertionError("Jev fault requests did not carry expected Authorization header")

            history_records = [
                json.loads(line)
                for line in history_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            if len(history_records) != 3 or not all(validate_history_record(rec) for rec in history_records):
                raise AssertionError("receipt-history.jsonl did not contain 3 schema-valid records")
            details = [rec["receipt"]["hosted_error_detail"] for rec in history_records]
            if details != ["http_5xx", "invalid_response", "validation_failure"]:
                raise AssertionError(f"unexpected hosted_error_detail sequence: {details}")

            plugin_data_files = _assert_plugin_data_files(
                hermes_home,
                expected_non_lock={
                    "hermes-switchyard/receipt.json",
                    "hermes-switchyard/receipt-history.jsonl",
                },
                allowed_locks={"hermes-switchyard/receipt-history.lock"},
            )
            detector_controls = verify_marker_detector_negative_controls((), probe_markers)
            net_blocks, subproc_blocks = _assert_child_fence_clean(fence, expected_blocks)
            return {
                "ok": True,
                "scenario": "jev_fault_injection_fail_closed",
                "http_requests": len(recorded),
                "http_rejected_requests": len(server.rejected_requests()),
                "jev_seam_requests": len(jev_transport.requests),
                "jev_hosts": sorted({req["host"] for req in jev_transport.requests}),
                "jev_disallowed_destination_count": len(jev_transport.disallowed_destinations),
                "emitted_notice_count": len(emitted_events),
                "zero_middleware_verified": True,
                "hosted_error_details": details,
                "plugin_data_files": plugin_data_files,
                "detector_negative_controls": detector_controls,
                "audit_tripwire_self_controls": fence_controls,
                "unexpected_network_or_disk_blocks": net_blocks,
                "blocked_host_subprocess_attempts": subproc_blocks,
            }
        finally:
            manager.unload()


def _child_adaptive_effort_off(
    workspace: Path,
    plugin_dir: Path,
    outside_probe_dir: Path,
) -> dict[str, Any]:
    _ensure_repo_on_path()
    from tests.e2e.loopback_http import (
        ScriptedChatCompletionsServer,
        SyntheticJevTransport,
        assert_no_disallowed_jev_destinations,
        assert_no_rejected_http_requests,
    )

    _stage_bundled_custom_provider(workspace / "bundled_plugins")
    probe_markers, fence_controls, fence, expected_blocks, model_tag, jev_tag = _prepare_child_context(
        workspace, outside_probe_dir
    )

    import http.client
    import gateway.session_plugin_rpc as session_plugin_rpc
    import model_tools
    import run_agent
    from hermes_cli.plugins import get_plugin_manager

    model_tools.get_tool_definitions = lambda **_kwargs: []
    model_tools.check_toolset_requirements = lambda: {}

    jev_transport = SyntheticJevTransport(
        preferred_skill="low",
        trigger_substring="routine",
        expected_marker=jev_tag,
        high_stakes_substring="production",
    )
    emitted_events: list[dict[str, Any]] = []

    def _capture_session_event(session_id: str, event_type: str, payload: dict[str, Any]) -> bool:
        emitted_events.append({"event_type": str(event_type)})
        return True

    prompts = (
        ("hi", "Synthetic off-arm turn one."),
        ("Summarize the routine changelog formatting notes.", "Synthetic off-arm turn two."),
    )

    with (
        mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": jev_tag, "TYPESAFE_API_KEY": ""}, clear=False),
        mock.patch.object(http.client, "HTTPSConnection", side_effect=jev_transport.connection_factory),
        mock.patch.object(session_plugin_rpc, "publish_session_event", side_effect=_capture_session_event),
        ScriptedChatCompletionsServer([reply for _, reply in prompts], expected_marker=model_tag) as server,
    ):
        manager = get_plugin_manager()
        manager.discover_and_load(force=True)
        try:
            _assert_zero_default_middleware(manager)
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
                reasoning_config={"enabled": True, "effort": "high"},
            )
            for prompt, expected_reply in prompts:
                res = agent.run_conversation(prompt, conversation_history=[])
                if res.get("final_response") != expected_reply:
                    raise AssertionError("default-off effort turn altered final_response")

            assert_no_rejected_http_requests(server)
            recorded = server.recorded_requests()
            if len(recorded) != 2:
                raise AssertionError(f"expected 2 HTTP requests in default-off phase, saw {len(recorded)}")
            _assert_http_requests_clean(recorded, probe_markers=probe_markers)
            _assert_wire_efforts(recorded, ["high", "high"], label="adaptive_effort_default_off")
            if jev_transport.requests:
                raise AssertionError("default-off adaptive effort unexpectedly called Jev")
            if emitted_events:
                raise AssertionError("default-off adaptive effort unexpectedly emitted session events")
            assert_no_disallowed_jev_destinations(jev_transport)
        finally:
            manager.unload()

    hermes_home = Path(os.environ["HERMES_HOME"]).resolve()
    plugin_data_files = _assert_plugin_data_files(
        hermes_home,
        expected_non_lock=set(),
        allowed_locks=set(),
    )
    net_blocks, subproc_blocks = _assert_child_fence_clean(fence, expected_blocks)
    return {
        "ok": True,
        "phase": "adaptive_effort_default_off",
        "http_requests": len(recorded),
        "http_rejected_requests": len(server.rejected_requests()),
        "jev_seam_requests": len(jev_transport.requests),
        "wire_efforts": ["high", "high"],
        "emitted_notice_count": len(emitted_events),
        "zero_middleware_verified": True,
        "plugin_data_files": plugin_data_files,
        "audit_tripwire_self_controls": fence_controls,
        "unexpected_network_or_disk_blocks": net_blocks,
        "blocked_host_subprocess_attempts": subproc_blocks,
    }


def _child_adaptive_effort_on(
    workspace: Path,
    plugin_dir: Path,
    outside_probe_dir: Path,
) -> dict[str, Any]:
    _ensure_repo_on_path()
    from tests.e2e.loopback_http import (
        ScriptedChatCompletionsServer,
        SyntheticJevTransport,
        assert_no_disallowed_jev_destinations,
        assert_no_rejected_http_requests,
    )
    from tests.e2e.notice_http_regression import verify_marker_detector_negative_controls

    _stage_bundled_custom_provider(workspace / "bundled_plugins")
    probe_markers, fence_controls, fence, expected_blocks, model_tag, jev_tag = _prepare_child_context(
        workspace,
        outside_probe_dir,
        extra_marker_envs={"fault_503_sentinel": FAULT_503_ENV},
    )

    import http.client
    import gateway.session_plugin_rpc as session_plugin_rpc
    import model_tools
    import run_agent
    from hermes_cli.plugins import get_plugin_manager

    model_tools.get_tool_definitions = lambda **_kwargs: []
    model_tools.check_toolset_requirements = lambda: {}

    jev_transport = SyntheticJevTransport(
        preferred_skill="low",
        trigger_substring="routine",
        expected_marker=jev_tag,
        high_stakes_substring="production",
    )
    emitted_events: list[dict[str, Any]] = []

    def _capture_session_event(session_id: str, event_type: str, payload: dict[str, Any]) -> bool:
        emitted_events.append({"event_type": str(event_type)})
        return True

    turns = (
        ("default", "hi", "Synthetic effort turn one.", 0, "low"),
        ("default", "Summarize the routine changelog formatting notes.", "Synthetic effort turn two.", 1, "low"),
        ("default", "Plan the production database failover sequence carefully.", "Synthetic effort turn three.", 1, "high"),
        ("http_5xx", "Compare two sorting helpers in standard Python.", "Synthetic effort turn four.", 1, "high"),
    )

    hermes_home = Path(os.environ["HERMES_HOME"]).resolve()
    with (
        mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": jev_tag, "TYPESAFE_API_KEY": ""}, clear=False),
        mock.patch.object(http.client, "HTTPSConnection", side_effect=jev_transport.connection_factory),
        mock.patch.object(session_plugin_rpc, "publish_session_event", side_effect=_capture_session_event),
        ScriptedChatCompletionsServer([turn[2] for turn in turns], expected_marker=model_tag) as server,
    ):
        manager = get_plugin_manager()
        manager.discover_and_load(force=True)
        try:
            _assert_adaptive_effort_surface(manager, plugin_dir)
            effort_mod = sys.modules.get("hermes_plugins.hermes_switchyard.hermes_switchyard.reasoning_effort_adapter")
            if effort_mod is None or not hasattr(effort_mod, "validate_effort_record"):
                raise AssertionError("installed plugin validate_effort_record not loaded")
            validate_effort_record = effort_mod.validate_effort_record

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
                reasoning_config={"enabled": True, "effort": "high"},
            )
            for mode, prompt, expected_reply, expected_jev_delta, _expected_wire in turns:
                if mode == "http_5xx":
                    jev_transport.set_mode("http_5xx", status=503, sentinel=probe_markers["fault_503_sentinel"])
                else:
                    jev_transport.set_mode("default")
                jev_before = len(jev_transport.requests)
                result = agent.run_conversation(prompt, conversation_history=[])
                if result.get("final_response") != expected_reply:
                    raise AssertionError("opt-in adaptive effort turn altered final_response")
                if len(jev_transport.requests) - jev_before != expected_jev_delta:
                    raise AssertionError(
                        f"turn expected {expected_jev_delta} Jev call(s), saw {len(jev_transport.requests) - jev_before}"
                    )

            assert_no_rejected_http_requests(server)
            recorded = server.recorded_requests()
            if len(recorded) != len(turns):
                raise AssertionError(f"expected {len(turns)} HTTP requests, saw {len(recorded)}")
            _assert_http_requests_clean(recorded, probe_markers=probe_markers)
            expected_wires = [turn[4] for turn in turns]
            _assert_wire_efforts(recorded, expected_wires, label="adaptive_effort_opt_in_on")
            if emitted_events:
                raise AssertionError("adaptive effort opt-in unexpectedly emitted session events")
            assert_no_disallowed_jev_destinations(jev_transport)
            if len(jev_transport.requests) != 3 or not all(
                bool(req.get("expected_auth_header_seen")) for req in jev_transport.requests
            ):
                raise AssertionError("Jev requests did not match expected count or Authorization header")
        finally:
            manager.unload()

    plugin_data_files = _assert_plugin_data_files(
        hermes_home,
        expected_non_lock={"hermes-switchyard/effort-history.jsonl"},
        allowed_locks={"hermes-switchyard/effort-history.lock"},
    )
    effort_history_path = hermes_home / "plugin-data" / "hermes-switchyard" / "effort-history.jsonl"
    raw_effort_text = effort_history_path.read_text(encoding="utf-8")
    for prompt_snippet in ("changelog", "failover", "sorting", probe_markers["fault_503_sentinel"]):
        if prompt_snippet in raw_effort_text:
            raise AssertionError("effort-history.jsonl unexpectedly retained prompt or sentinel text")
    records = [json.loads(line) for line in raw_effort_text.splitlines() if line.strip()]
    if len(records) != 4 or not all(validate_effort_record(rec) for rec in records):
        raise AssertionError("effort-history.jsonl did not contain 4 schema-valid records")
    observed_decisions = [
        (rec.get("requested"), rec.get("sent"), rec.get("reason_code"), rec.get("jev_called"))
        for rec in records
    ]
    expected_decisions = [
        ("high", "low", "local_trivial", False),
        ("high", "low", "jev_selected", True),
        ("high", "high", "kept_requested_high_stakes", True),
        ("high", "high", "kept_requested_on_jev_failure", True),
    ]
    if observed_decisions != expected_decisions:
        raise AssertionError(
            f"unexpected effort-history sequence: expected {expected_decisions}, saw {observed_decisions}"
        )

    detector_controls = verify_marker_detector_negative_controls((), probe_markers)
    net_blocks, subproc_blocks = _assert_child_fence_clean(fence, expected_blocks)
    return {
        "ok": True,
        "phase": "adaptive_effort_opt_in_on",
        "http_requests": len(recorded),
        "http_rejected_requests": len(server.rejected_requests()),
        "jev_seam_requests": len(jev_transport.requests),
        "jev_hosts": sorted({req["host"] for req in jev_transport.requests}),
        "jev_disallowed_destination_count": len(jev_transport.disallowed_destinations),
        "wire_efforts": expected_wires,
        "effort_reason_codes": [rec.get("reason_code") for rec in records],
        "emitted_notice_count": len(emitted_events),
        "plugin_data_files": plugin_data_files,
        "detector_negative_controls": detector_controls,
        "audit_tripwire_self_controls": fence_controls,
        "unexpected_network_or_disk_blocks": net_blocks,
        "blocked_host_subprocess_attempts": subproc_blocks,
    }


def _run_child_subprocess(
    *,
    child_mode: str,
    python_executable: str,
    timeout: float,
    settings_yaml: str,
    include_skills: bool,
    extra_sentinels: Sequence[str] = (),
) -> dict[str, Any]:
    """Execute one isolated child subprocess with clean-worktree, leak, and process-reap checks."""
    _ensure_repo_on_path()
    from tests.e2e.isolation import (
        JEV_MARKER_ENV,
        MODEL_MARKER_ENV,
        RUN_ID_ENV,
        SYNTHETIC_CANARY_VALUE,
        assert_clean_worktree,
        build_sparse_env,
        reap_process_group_and_tagged,
        scan_workspace_for_needles,
    )
    from tests.e2e.notice_http_regression import assert_workspace_path_unambiguous
    model_tag = f"fixture-model-{uuid.uuid4().hex[:16]}"
    jev_tag = f"fixture-jev-{uuid.uuid4().hex[:16]}"
    probe_markers: dict[str, str] = {
        "model_path_marker": model_tag,
        "jev_path_marker": jev_tag,
        "synthetic_canary": SYNTHETIC_CANARY_VALUE,
    }
    extra_env_values: dict[str, str] = {}
    for env_key in extra_sentinels:
        sentinel = f"fixture-fault-{uuid.uuid4().hex[:16]}"
        probe_markers[env_key] = sentinel
        extra_env_values[env_key] = sentinel

    with (
        tempfile.TemporaryDirectory(prefix="switchyard-e2e-scen-") as temporary,
        tempfile.TemporaryDirectory(prefix="switchyard-e2e-outside-") as outside_temporary,
    ):
        workspace = Path(temporary).resolve()
        outside_probe_dir = Path(outside_temporary).resolve()
        for probe_name in ("write_probe.txt", "truncate_probe.txt", ".env"):
            (outside_probe_dir / probe_name).write_text(
                "unchanged-outside-workspace-sentinel", encoding="utf-8"
            )
        assert_workspace_path_unambiguous(workspace, probe_markers=probe_markers)
        hermes_home, plugin_dir, bundled_dir = _stage_scenario_workspace(
            workspace,
            settings_yaml=settings_yaml,
            include_skills=include_skills,
        )
        env = build_sparse_env(
            workspace,
            hermes_home,
            bundled_dir,
            canary=SYNTHETIC_CANARY_VALUE,
            pythonpath=REPO_ROOT,
        )
        env[MODEL_MARKER_ENV] = model_tag
        env[JEV_MARKER_ENV] = jev_tag
        env.update(extra_env_values)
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
                child_mode,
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
            reap_process_group_and_tagged(pgid, run_id)
            proc.kill()
            try:
                proc.communicate(timeout=5.0)
            except subprocess.TimeoutExpired:
                pass
            raise RuntimeError(f"isolated E2E child ({child_mode}) timed out after {timeout:.1f}s") from None
        finally:
            leaked_pids = reap_process_group_and_tagged(pgid, run_id)

        workspace_leak_hits = scan_workspace_for_needles(workspace, probe_markers)
        stdio_leak_labels = sorted(
            label
            for label, value in probe_markers.items()
            if value and (value in stdout or value in stderr)
        )

    assert_clean_worktree(REPO_ROOT, phase=f"teardown:{child_mode}")

    if proc.returncode != 0:
        combined = stderr or stdout
        for value in probe_markers.values():
            if value:
                combined = combined.replace(value, "[REDACTED_MARKER]")
        tail = combined[-3000:]
        raise RuntimeError(f"isolated E2E child ({child_mode}) failed (exit {proc.returncode}):\n{tail}")
    if leaked_pids:
        raise RuntimeError(f"isolated E2E child ({child_mode}) leaked background processes: {leaked_pids}")
    if workspace_leak_hits or stdio_leak_labels:
        raise RuntimeError(
            f"synthetic probe/canary marker leaked ({child_mode}: files={workspace_leak_hits}, stdio={stdio_leak_labels})"
        )

    lines = [line for line in stdout.splitlines() if line.strip()]
    if not lines:
        raise RuntimeError(f"isolated E2E child ({child_mode}) produced no JSON proof output")
    proof = json.loads(lines[-1])
    proof["teardown"] = {
        "linux_process_cleanup_checked": os.name == "posix" and Path("/proc").is_dir(),
        "leaked_processes": len(leaked_pids),
        "worktree_unchanged": True,
        "worktree_clean": True,
        "marker_leak_matches": sum(len(paths) for paths in workspace_leak_hits.values()) + len(stdio_leak_labels),
    }
    return proof


_ROUTING_SETTINGS_YAML = (
    "plugins:\n"
    "  enabled:\n"
    "    - hermes-switchyard\n"
    "  entries:\n"
    "    hermes-switchyard:\n"
    "      settings:\n"
    "        activity_notice_enabled: true\n"
    "        activity_notice_style: inline\n"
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
    "        jev_provider: openrouter\n"
)

_EFFORT_BASE_SETTINGS_YAML = (
    "plugins:\n"
    "  enabled:\n"
    "    - hermes-switchyard\n"
    "  entries:\n"
    "    hermes-switchyard:\n"
    "      settings:\n"
    "        activity_notice_enabled: false\n"
    "        automatic_skill_recommendation: false\n"
    "        predictive_skill_staging: false\n"
    "        predictive_field_projection: false\n"
    "        cache_locked_compaction: false\n"
    "        public_or_sanitized_data_ack: true\n"
    "        jev_provider: openrouter\n"
    "        adaptive_reasoning_effort: {enabled}\n"
)


def _check_hermes_runtime_available(python_executable: str) -> None:
    """Fail closed (no skip) if the target interpreter lacks pinned Hermes modules."""
    _ensure_repo_on_path()
    from tests.e2e.isolation import build_sparse_env
    from tests.e2e.notice_http_regression import _normalize_python_executable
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
                    "missing = [m for m in ('hermes_cli.plugins', 'run_agent', 'plugins') "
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


def run_once(*, python_executable: str = sys.executable, timeout: float = 120.0) -> dict[str, Any]:
    """Execute all four offline Tier 1 loopback scenarios once with zero retries/skips."""
    _ensure_repo_on_path()
    from tests.e2e.isolation import (
        SYNTHETIC_CANARY_VALUE,
        assert_clean_worktree,
        verify_dirty_worktree_baseline_control,
        verify_workspace_leak_scanner_negative_controls,
    )
    from tests.e2e.loopback_http import (
        verify_jev_fault_modes_control,
        verify_rejected_http_request_control,
    )
    from tests.e2e.notice_http_regression import (
        _normalize_python_executable,
        run_once as run_notice_regression_once,
        verify_workspace_path_collision_controls,
    )
    python_executable = _normalize_python_executable(python_executable)
    started = time.perf_counter()
    assert_clean_worktree(REPO_ROOT, phase="baseline")

    dirty_worktree_controls = verify_dirty_worktree_baseline_control()
    rejected_http_control = verify_rejected_http_request_control()
    jev_fault_control = verify_jev_fault_modes_control()
    effort_wire_control = verify_effort_wire_assertion_control()
    probe_markers = {
        "model_path_marker": f"fixture-model-{uuid.uuid4().hex[:16]}",
        "jev_path_marker": f"fixture-jev-{uuid.uuid4().hex[:16]}",
        "synthetic_canary": SYNTHETIC_CANARY_VALUE,
    }
    workspace_scanner_controls = verify_workspace_leak_scanner_negative_controls(probe_markers)
    workspace_path_controls = verify_workspace_path_collision_controls(probe_markers)

    # Scenario 1: preserve existing #321 two-turn notice isolation regression intact.
    t_s1 = time.perf_counter()
    s1_proof = run_notice_regression_once(python_executable=python_executable, timeout=timeout)
    s1_elapsed = round(time.perf_counter() - t_s1, 4)

    # Scenario 2: local_no_skill_gate + hosted Jev abstention.
    t_s2 = time.perf_counter()
    s2_proof = _run_child_subprocess(
        child_mode="abstention",
        python_executable=python_executable,
        timeout=timeout,
        settings_yaml=_ROUTING_SETTINGS_YAML,
        include_skills=True,
    )
    s2_proof["elapsed_seconds"] = round(time.perf_counter() - t_s2, 4)

    # Scenario 3: Jev 503, malformed JSON, and schema-mismatch fail-closed.
    t_s3 = time.perf_counter()
    s3_proof = _run_child_subprocess(
        child_mode="jev_faults",
        python_executable=python_executable,
        timeout=timeout,
        settings_yaml=_ROUTING_SETTINGS_YAML,
        include_skills=True,
        extra_sentinels=(FAULT_503_ENV, FAULT_BAD_JSON_ENV, FAULT_BAD_SCHEMA_ENV),
    )
    s3_proof["elapsed_seconds"] = round(time.perf_counter() - t_s3, 4)

    # Scenario 4: adaptive effort default-off vs opt-in on the real HTTP wire.
    t_s4 = time.perf_counter()
    s4_off = _run_child_subprocess(
        child_mode="effort_off",
        python_executable=python_executable,
        timeout=timeout,
        settings_yaml=_EFFORT_BASE_SETTINGS_YAML.format(enabled="false"),
        include_skills=False,
    )
    s4_on = _run_child_subprocess(
        child_mode="effort_on",
        python_executable=python_executable,
        timeout=timeout,
        settings_yaml=_EFFORT_BASE_SETTINGS_YAML.format(enabled="true"),
        include_skills=False,
        extra_sentinels=(FAULT_503_ENV,),
    )
    s4_elapsed = round(time.perf_counter() - t_s4, 4)
    s4_proof = {
        "ok": bool(s4_off.get("ok") and s4_on.get("ok")),
        "scenario": "adaptive_effort_wire_off_and_on",
        "elapsed_seconds": s4_elapsed,
        "default_off": s4_off,
        "opt_in_on": s4_on,
        "teardown": {
            "linux_process_cleanup_checked": bool(
                s4_off["teardown"]["linux_process_cleanup_checked"]
                and s4_on["teardown"]["linux_process_cleanup_checked"]
            ),
            "leaked_processes": s4_off["teardown"]["leaked_processes"] + s4_on["teardown"]["leaked_processes"],
            "worktree_unchanged": bool(
                s4_off["teardown"]["worktree_unchanged"] and s4_on["teardown"]["worktree_unchanged"]
            ),
            "worktree_clean": bool(
                s4_off["teardown"]["worktree_clean"] and s4_on["teardown"]["worktree_clean"]
            ),
            "marker_leak_matches": s4_off["teardown"]["marker_leak_matches"] + s4_on["teardown"]["marker_leak_matches"],
        },
    }

    assert_clean_worktree(REPO_ROOT, phase="teardown:suite")
    elapsed_seconds = round(time.perf_counter() - started, 4)
    scenarios = {
        "two_turn_notice_isolation": {
            "ok": bool(s1_proof.get("ok")),
            "elapsed_seconds": s1_proof.get("elapsed_seconds", s1_elapsed),
            "http_requests": s1_proof.get("http_requests", 0),
            "jev_seam_requests": s1_proof.get("jev_seam_requests", 0),
            "emitted_notice_count": s1_proof.get("emitted_notice_count", 0),
            "turn2_forbidden_markers_found": s1_proof.get("turn2_forbidden_markers_found", 0),
            "verified_load_recorded": bool((s1_proof.get("receipt_verified") or {}).get("verified_load_recorded")),
            "plugin_data_files": list(s1_proof.get("plugin_state_files_in_hermes_home") or []),
            "teardown": dict(s1_proof.get("teardown") or {}),
        },
        "abstention_and_no_skill_gate": {
            "ok": bool(s2_proof.get("ok")),
            "elapsed_seconds": s2_proof["elapsed_seconds"],
            "http_requests": s2_proof["http_requests"],
            "jev_seam_requests": s2_proof["jev_seam_requests"],
            "emitted_notice_count": s2_proof["emitted_notice_count"],
            "zero_middleware_verified": s2_proof["zero_middleware_verified"],
            "receipt_terminal_states": s2_proof["receipt_terminal_states"],
            "plugin_data_files": s2_proof["plugin_data_files"],
            "teardown": s2_proof["teardown"],
        },
        "jev_fault_injection_fail_closed": {
            "ok": bool(s3_proof.get("ok")),
            "elapsed_seconds": s3_proof["elapsed_seconds"],
            "http_requests": s3_proof["http_requests"],
            "jev_seam_requests": s3_proof["jev_seam_requests"],
            "emitted_notice_count": s3_proof["emitted_notice_count"],
            "zero_middleware_verified": s3_proof["zero_middleware_verified"],
            "hosted_error_details": s3_proof["hosted_error_details"],
            "plugin_data_files": s3_proof["plugin_data_files"],
            "teardown": s3_proof["teardown"],
        },
        "adaptive_effort_wire_off_and_on": {
            "ok": s4_proof["ok"],
            "elapsed_seconds": s4_proof["elapsed_seconds"],
            "http_requests": s4_off["http_requests"] + s4_on["http_requests"],
            "jev_seam_requests": s4_off["jev_seam_requests"] + s4_on["jev_seam_requests"],
            "emitted_notice_count": s4_off["emitted_notice_count"] + s4_on["emitted_notice_count"],
            "default_off_zero_middleware_verified": s4_off["zero_middleware_verified"],
            "default_off_wire_efforts": s4_off["wire_efforts"],
            "default_off_plugin_data_files": s4_off["plugin_data_files"],
            "opt_in_wire_efforts": s4_on["wire_efforts"],
            "opt_in_effort_reason_codes": s4_on["effort_reason_codes"],
            "opt_in_plugin_data_files": s4_on["plugin_data_files"],
            "teardown": s4_proof["teardown"],
        },
    }
    return {
        "ok": all(item["ok"] for item in scenarios.values()),
        "elapsed_seconds": elapsed_seconds,
        "scenarios": scenarios,
        "controls": {
            "dirty_worktree_baseline_controls": dirty_worktree_controls,
            "rejected_http_request_control": rejected_http_control,
            "jev_fault_modes_control": jev_fault_control,
            "effort_wire_assertion_control": effort_wire_control,
            "workspace_leak_scanner_negative_controls": workspace_scanner_controls,
            "workspace_path_collision_controls": workspace_path_controls,
        },
    }


def _classify_failure_code(exc: BaseException) -> str:
    text = str(exc).lower()
    if "pinned native hermes runtime is required" in text:
        return "runtime_unavailable"
    if "worktree is not clean" in text:
        return "baseline_dirty"
    if "timed out" in text:
        return "timeout"
    if "leaked" in text:
        return "isolation_leak"
    if "child" in text and "failed (exit" in text:
        return "child_failed"
    if isinstance(exc, AssertionError):
        return "assertion_failed"
    return "unexpected_error"


def build_closed_report(
    *,
    ok: bool,
    runs: Sequence[Mapping[str, Any]],
    total_elapsed: float,
    error_code: str = "passed",
    requested_runs: int | None = None,
) -> dict[str, Any]:
    """Build a strictly closed-set redacted JSON report with zero paths, prompts, or raw errors."""
    code = error_code if error_code in _FAILURE_CODES else "unexpected_error"
    passed_runs = sum(1 for run in runs if bool(run.get("ok")))
    total_runs = requested_runs if requested_runs is not None else max(len(runs), 0 if ok else 1)
    durations = [float(run["elapsed_seconds"]) for run in runs] if runs else []
    latest = runs[-1] if runs else None
    latest_scenarios = dict(latest["scenarios"]) if latest and isinstance(latest.get("scenarios"), Mapping) else {}
    total_marker_leaks = sum(
        int((sc.get("teardown") or {}).get("marker_leak_matches", 0))
        for sc in latest_scenarios.values()
    )
    total_leaked_procs = sum(
        int((sc.get("teardown") or {}).get("leaked_processes", 0))
        for sc in latest_scenarios.values()
    )
    worktree_clean = bool(
        latest_scenarios
        and all(bool((sc.get("teardown") or {}).get("worktree_clean")) for sc in latest_scenarios.values())
    )
    linux_proc_checked = bool(
        latest_scenarios
        and all(
            bool((sc.get("teardown") or {}).get("linux_process_cleanup_checked"))
            for sc in latest_scenarios.values()
        )
    )
    return {
        "ok": bool(ok),
        "suite": "tier1_loopback_e2e",
        "status": "passed" if ok else "failed",
        "error_code": "passed" if ok else code,
        "runs": total_runs,
        "passed": passed_runs,
        "retries": 0,
        "skips": 0,
        "external_provider_calls": 0,
        "provider_cost_coverage": "No external calls",
        "budget_verdict": "No external spend",
        "receipt_markers_in_model_history": 0 if ok else None,
        "synthetic_canary_matches": total_marker_leaks,
        "elapsed_seconds": {
            "total": round(total_elapsed, 4),
            "min": round(min(durations), 4) if durations else 0.0,
            "median": round(statistics.median(durations), 4) if durations else 0.0,
            "max": round(max(durations), 4) if durations else 0.0,
        },
        "scenarios": latest_scenarios,
        "controls": dict(latest.get("controls") or {}) if latest else {},
        "teardown": {
            "linux_process_cleanup_checked": linux_proc_checked,
            "leaked_processes": total_leaked_procs,
            "worktree_clean": worktree_clean,
            "marker_leak_matches": total_marker_leaks,
        },
        "boundaries": {
            "real_http": [
                "POST /v1/chat/completions (SSE streaming) over loopback 127.0.0.1 ephemeral port",
            ],
            "real_host": [
                "Caller-supplied pinned Hermes PluginManager.discover_and_load on installed RELEASE_FILES copy",
                "Unmodified AIAgent.run_conversation loop (platform='desktop')",
                "Bundled custom provider profile staged into disposable HERMES_BUNDLED_PLUGINS for Scenario 4",
                "Local receipt-history.jsonl and effort-history.jsonl persistence inside disposable HERMES_HOME",
            ],
            "stubbed": [
                "Jev API at http.client.HTTPSConnection seam (allowlisted openrouter.ai / api.typesafe.ai)",
                "model_tools.get_tool_definitions / check_toolset_requirements (empty synthetic tool list)",
                "gateway.session_plugin_rpc.publish_session_event (in-process event sink)",
            ],
            "not_covered": [
                "Live Jev or main-model API calls, live Desktop/TUI viewer delivery, Anthropic/Codex wire shapes, compaction-history.jsonl, predictive skill staging, or comparative benchmarks",
            ],
        },
    }


def build_summary_markdown(report: Mapping[str, Any]) -> str:
    """Render a sanitized Markdown summary table from a closed-set report (zero secrets or paths)."""
    overall = "Pass" if report.get("ok") else f"Fail ({report.get('error_code', 'unexpected_error')})"
    scenarios = report.get("scenarios") if isinstance(report.get("scenarios"), Mapping) else {}
    teardown = report.get("teardown") if isinstance(report.get("teardown"), Mapping) else {}
    receipt_markers = report.get("receipt_markers_in_model_history")
    receipt_cell = str(receipt_markers) if receipt_markers is not None else "n/a"
    lines = [
        "## Tier 1 loopback E2E (synthetic local loopback)",
        "",
        "| Check | Result |",
        "| --- | --- |",
        f"| Suite status (`retries=0`, `skips=0`) | {overall} ({report.get('passed', 0)}/{report.get('runs', 0)} runs) |",
        f"| Receipt markers in model history | {receipt_cell} |",
        f"| Synthetic canary / fault sentinel leaks | {teardown.get('marker_leak_matches', 0)} |",
        f"| External provider calls | {report.get('external_provider_calls', 0)} |",
        f"| Provider cost coverage | {report.get('provider_cost_coverage', 'No external calls')} |",
        f"| Budget verdict | {report.get('budget_verdict', 'No external spend')} |",
        f"| Teardown (`leaked_processes`, `worktree_clean`) | {teardown.get('leaked_processes', 0)}, {teardown.get('worktree_clean', False)} |",
        "",
        "| Scenario | Status | HTTP POSTs | Jev seam calls | Emitted notices |",
        "| --- | --- | --- | --- | --- |",
    ]
    for name in SCENARIO_NAMES:
        item = scenarios.get(name) if isinstance(scenarios, Mapping) else None
        if isinstance(item, Mapping):
            status = "Pass" if item.get("ok") else "Fail"
            http_n = item.get("http_requests", 0)
            jev_n = item.get("jev_seam_requests", 0)
            notice_n = item.get("emitted_notice_count", 0)
        else:
            status = "Not run"
            http_n = 0
            jev_n = 0
            notice_n = 0
        lines.append(f"| `{name}` | {status} | {http_n} | {jev_n} | {notice_n} |")
    lines.extend(
        [
            "",
            "- Synthetic/stubbed boundary: loopback Chat Completions HTTP (`127.0.0.1`), stubbed Jev `HTTPSConnection` seam, and in-process session-event sink; no live providers, real keys, or real GUI delivery.",
        ]
    )
    return "\n".join(lines) + "\n"


def _write_outputs(
    report: Mapping[str, Any],
    *,
    report_path: Path | None,
    summary_markdown_path: Path | None,
) -> None:
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if summary_markdown_path is not None:
        summary_markdown_path.parent.mkdir(parents=True, exist_ok=True)
        with summary_markdown_path.open("a", encoding="utf-8") as handle:
            handle.write(build_summary_markdown(report))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=1, help="Number of consecutive runs (retries=0).")
    parser.add_argument("--json", action="store_true", help="Emit full closed-set JSON report to stdout.")
    parser.add_argument("--python", default=sys.executable, help="Pinned Hermes-capable Python interpreter.")
    parser.add_argument("--timeout", type=float, default=120.0, help="Per-child timeout in seconds.")
    parser.add_argument("--report", type=Path, default=None, help="Optional path for closed-set JSON report.")
    parser.add_argument(
        "--summary-markdown",
        type=Path,
        default=None,
        help="Optional Markdown summary file to append (for example $GITHUB_STEP_SUMMARY).",
    )
    parser.add_argument(
        "--child",
        nargs=4,
        metavar=("MODE", "WORKSPACE", "PLUGIN_DIR", "OUTSIDE_PROBE_DIR"),
        help=argparse.SUPPRESS,
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.child:
        mode, workspace, plugin_dir, outside_probe_dir = (
            args.child[0],
            Path(args.child[1]),
            Path(args.child[2]),
            Path(args.child[3]),
        )
        handlers = {
            "abstention": _child_abstention_and_no_skill_gate,
            "jev_faults": _child_jev_fault_injection,
            "effort_off": _child_adaptive_effort_off,
            "effort_on": _child_adaptive_effort_on,
        }
        handler = handlers.get(mode)
        if handler is None:
            raise SystemExit(f"unknown child mode: {mode!r}")
        proof = handler(workspace, plugin_dir, outside_probe_dir)
        print(json.dumps(proof, sort_keys=True))
        return 0

    if args.repeat < 1:
        print("ERROR: --repeat must be >= 1", file=sys.stderr)
        return 2

    _ensure_repo_on_path()
    from tests.e2e.notice_http_regression import _normalize_python_executable, assert_workspace_path_unambiguous

    python_executable = _normalize_python_executable(args.python)
    runs: list[dict[str, Any]] = []
    total_started = time.perf_counter()
    try:
        assert_workspace_path_unambiguous(Path(tempfile.gettempdir()))
        _check_hermes_runtime_available(python_executable)
        for index in range(1, args.repeat + 1):
            proof = run_once(python_executable=python_executable, timeout=args.timeout)
            proof["run_index"] = index
            runs.append(proof)
    except Exception as exc:  # noqa: BLE001 -- top-level CLI error reporting
        total_elapsed = round(time.perf_counter() - total_started, 4)
        report = build_closed_report(
            ok=False,
            runs=runs,
            total_elapsed=total_elapsed,
            error_code=_classify_failure_code(exc),
            requested_runs=args.repeat,
        )
        with contextlib.suppress(OSError):
            _write_outputs(
                report,
                report_path=args.report,
                summary_markdown_path=args.summary_markdown,
            )
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1

    total_elapsed = round(time.perf_counter() - total_started, 4)
    report = build_closed_report(
        ok=True,
        runs=runs,
        total_elapsed=total_elapsed,
        error_code="passed",
        requested_runs=args.repeat,
    )
    _write_outputs(
        report,
        report_path=args.report,
        summary_markdown_path=args.summary_markdown,
    )
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(
            f"PASS: {report['passed']}/{report['runs']} Tier 1 loopback E2E runs "
            f"(retries=0, skips=0, total={total_elapsed:.3f}s, "
            f"min={report['elapsed_seconds']['min']:.3f}s, "
            f"median={report['elapsed_seconds']['median']:.3f}s, "
            f"max={report['elapsed_seconds']['max']:.3f}s)"
        )
        for name in SCENARIO_NAMES:
            item = report["scenarios"][name]
            print(
                f"  {name}: ok={item['ok']}, http_requests={item['http_requests']}, "
                f"jev_seam_requests={item['jev_seam_requests']}, "
                f"emitted_notices={item['emitted_notice_count']}, "
                f"elapsed={item['elapsed_seconds']:.3f}s"
            )
        print(
            f"  Teardown: linux_process_cleanup_checked={report['teardown']['linux_process_cleanup_checked']}, "
            f"leaked_processes={report['teardown']['leaked_processes']}, "
            f"worktree_clean={report['teardown']['worktree_clean']}, "
            f"marker_leak_matches={report['teardown']['marker_leak_matches']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
