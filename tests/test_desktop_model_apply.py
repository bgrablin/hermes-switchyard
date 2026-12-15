"""Offline and pinned-Hermes contract tests for opt-in Desktop approved-model apply."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import hermes_switchyard
from hermes_switchyard.desktop_model_apply import (
    DESKTOP_MODEL_ROUTE_EVENT,
    DESKTOP_MODEL_ROUTE_WIRE_EVENT,
    RPC_AUTHORIZE_APPLY,
    RPC_AUTHORIZE_APPLY_WIRE,
    RPC_DISMISS,
    RPC_DISMISS_WIRE,
    ApprovedModelDesktopOfferManager,
    register_desktop_model_route_apply,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
NODE_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "desktop_model_route_apply.mjs"


def _sample_registry(*, approved: bool = True, model: str = "gpt-5.6-luna-900k", provider: str = "openai-codex"):
    return [
        {
            "id": "routine-worker",
            "provider": provider,
            "model": model,
            "account": "included",
            "approved": approved,
            "data_classes_allowed": ["public"],
            "tool_capabilities": ["terminal"],
            "context_limit": 900000,
            "cost": 0.0,
            "description": "Approved routine worker",
        }
    ]


class _FakeJevClient:
    def decide(self, _state, questions, **_kwargs):
        return {
            "model": "jev-1.13",
            "latency_ms": 12.0,
            "usage": {"total_tokens": 20, "cost": 0.00001},
            "answers": {name: {"noul": 0.95} for name in questions},
        }

    def close(self):
        return None


class _FakeDesktopContext:
    def __init__(
        self,
        config: dict | None = None,
        *,
        profile_name: str = "default",
        surface: str = "desktop",
        turn_client: dict | None = None,
        delegated: bool = False,
        fork_origin: str = "",
        cron_exec: object = None,
        with_emit: bool = True,
        with_register_rpc: bool = True,
        emit_return: bool = True,
    ):
        self.config = dict(config or {})
        self.profile_name = profile_name
        self._surface = surface
        self._turn_client = turn_client
        self._delegated = delegated
        self._fork_origin = fork_origin
        self._cron_exec = cron_exec
        self._emit_return = emit_return
        self.emitted: list[tuple[str, str, dict]] = []
        self.rpcs: dict[str, object] = {}
        self.tools: dict[str, object] = {}
        self.schemas: dict[str, dict] = {}
        self.hooks: list[str] = []
        self.hook_callbacks: dict[str, object] = {}
        self.middleware: list[str] = []
        self.unload_callbacks: list[object] = []
        if with_emit:
            self.emit_to_session = self._emit_to_session
        if with_register_rpc:
            self.register_rpc = self._register_rpc

    def get_config(self, key, default=None):
        return self.config.get(key, default)

    def session_surface(self):
        return self._surface

    def turn_client(self):
        return self._turn_client

    def in_delegated_child(self):
        return self._delegated

    def fork_origin(self):
        return self._fork_origin

    def current_cron_execution(self):
        return self._cron_exec

    def _emit_to_session(self, session_id: str, event: str, payload: dict) -> bool:
        self.emitted.append((session_id, event, payload))
        return self._emit_return

    def _register_rpc(self, name: str, handler):
        self.rpcs[name] = handler

    def on_unload(self, callback):
        self.unload_callbacks.append(callback)

    def register_hook(self, name, callback):
        self.hooks.append(name)
        self.hook_callbacks[name] = callback

    def register_middleware(self, name, _callback, **_kwargs):
        self.middleware.append(name)

    def register_tool(self, *, name, handler, schema, **_kwargs):
        self.tools[name] = handler
        self.schemas[name] = schema

    def register_context_engine(self, _engine):
        return None

    def redact_text(self, text: str, *, force: bool = False) -> str:
        return text


class DesktopModelApplyBackendTests(unittest.TestCase):
    def setUp(self) -> None:
        self.addCleanup(hermes_switchyard.reset_runtime_status)
        self.now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)
        self.valid_until = "2099-01-01T00:00:00+00:00"
        self.base_config = {
            "activity_notice_enabled": False,
            "approved_model_desktop_apply": True,
            "approved_model_registry": _sample_registry(),
            "approved_model_registry_version": "2026-12",
            "approved_model_registry_valid_until": self.valid_until,
            "automatic_skill_recommendation": False,
            "predictive_skill_staging": False,
            "predictive_field_projection": False,
            "cache_locked_compaction": False,
        }

    def _selected_result(self, *, model="gpt-5.6-luna-900k", provider="openai-codex"):
        return {
            "schema_version": 1,
            "status": "selected",
            "selected": "routine-worker",
            "recommendation": {
                "id": "routine-worker",
                "provider": provider,
                "model": model,
                "account": "included",
            },
            "applied": False,
            "registry_version": "2026-12",
            "abstention_reason": None,
        }

    def test_approved_tool_exposes_and_uses_the_routing_deadline(self):
        ctx = _FakeDesktopContext(self.base_config)
        budgets = []

        class Client(_FakeJevClient):
            def request_budget(self, max_requests, *, deadline_seconds):
                budgets.append(deadline_seconds)
                return nullcontext()

        with patch("hermes_switchyard._secret", return_value="test-key"), patch(
            "hermes_switchyard.DecisionClient", return_value=Client()
        ):
            hermes_switchyard.register(ctx)
            name = "jev_model_route_approved"
            schema = ctx.schemas[name]["parameters"]
            with self.subTest("schema"):
                self.assertEqual(
                    schema["properties"].get("deadline_seconds"),
                    ctx.schemas["jev_model_route"]["parameters"]["properties"]["deadline_seconds"],
                )
                self.assertNotIn("deadline_seconds", schema["required"])
            for extra in ({}, {"deadline_seconds": 0.25}, {"deadline_seconds": 600}):
                result = json.loads(ctx.tools[name]({"task": "Summarize a public change", **extra}))
                self.assertEqual(result["status"], "selected")
                self.assertFalse(result["applied"])
        self.assertEqual(budgets, [60.0, 0.25, 600])

    def test_default_off_registers_no_rpcs_and_emits_nothing(self):
        ctx = _FakeDesktopContext({**self.base_config, "approved_model_desktop_apply": False})
        with patch("hermes_switchyard._secret", return_value="test-key"), patch(
            "hermes_switchyard.DecisionClient", return_value=_FakeJevClient()
        ):
            hermes_switchyard.register(ctx)
            raw = ctx.tools["jev_model_route_approved"](
                {
                    "task": "Run a routine public check",
                    "requirements": {"data_classes": ["public"], "tool_capabilities": ["terminal"]},
                },
                session_id="sess-1",
                conversation_id="conv-1",
            )
        parsed = json.loads(raw)
        self.assertEqual(parsed["status"], "selected")
        self.assertIs(parsed["applied"], False)
        self.assertEqual(ctx.rpcs, {})
        self.assertEqual(ctx.emitted, [])
        self.assertEqual(ctx.hooks, [])
        self.assertEqual(ctx.middleware, [])
        self.assertEqual(
            hermes_switchyard._runtime_status_value("approved_model_desktop_apply"),
            {"enabled": False, "registered": False, "scope": "session", "reason": "opt_in_disabled"},
        )

    def test_opt_in_only_jev_model_route_approved_emits_and_keeps_applied_false(self):
        ctx = _FakeDesktopContext(self.base_config)
        with patch("hermes_switchyard._secret", return_value="test-key"), patch(
            "hermes_switchyard.DecisionClient", return_value=_FakeJevClient()
        ), patch("hermes_switchyard.desktop_model_apply.redact_for_jev", side_effect=lambda s: (s, None)), patch(
            "hermes_switchyard.host_compat.active_profile_name", return_value="default"
        ):
            hermes_switchyard.register(ctx)
            self.assertEqual(ctx.hooks, ["on_session_delete"])
            self.assertEqual(ctx.middleware, [])
            self.assertEqual(set(ctx.rpcs), {RPC_AUTHORIZE_APPLY, RPC_DISMISS})

            # General jev_model_route (caller-supplied) NEVER emits a desktop apply offer.
            ctx.tools["jev_model_route"](
                {
                    "task": "Compare models",
                    "candidates": [
                        {"id": "cheap", "description": "Cheap", "approved": True, "cost": 0.1}
                    ],
                    "requirements": {},
                },
                session_id="sess-1",
                conversation_id="conv-1",
            )
            self.assertEqual(ctx.emitted, [])

            # Approved route tool emits session-bound offer while keeping tool result applied: false.
            raw = ctx.tools["jev_model_route_approved"](
                {
                    "task": "Run a routine public check",
                    "requirements": {"data_classes": ["public"], "tool_capabilities": ["terminal"]},
                },
                session_id="sess-1",
                conversation_id="conv-1",
            )
        parsed = json.loads(raw)
        self.assertEqual(parsed["status"], "selected")
        self.assertIs(parsed["applied"], False)
        self.assertEqual(len(ctx.emitted), 1)
        sid, event_name, payload = ctx.emitted[0]
        self.assertEqual(sid, "conv-1")
        self.assertEqual(event_name, DESKTOP_MODEL_ROUTE_EVENT)
        self.assertEqual(payload["action"], "offer")
        self.assertEqual(payload["model"], "gpt-5.6-luna-900k")
        self.assertEqual(payload["provider"], "openai-codex")
        self.assertEqual(payload["scope"], "session")
        self.assertEqual(payload["profile"], "default")
        self.assertNotIn("task", payload)
        self.assertNotIn("account", payload)

        # Authorization succeeds on bound session and yields session-only config.set value.
        auth = ctx.rpcs[RPC_AUTHORIZE_APPLY](
            {
                "offer_id": payload["offer_id"],
                "model": "gpt-5.6-luna-900k",
                "provider": "openai-codex",
                "registry_version": "2026-12",
            },
            session_id="conv-1",
        )
        self.assertTrue(auth["ok"])
        self.assertTrue(auth["authorized"])
        self.assertEqual(auth["scope"], "session")
        self.assertEqual(auth["config_set_value"], "gpt-5.6-luna-900k --provider openai-codex --session")
        # The physical session can retire the pending offer bound to its compression root.
        ctx.hook_callbacks["on_session_delete"](session_id="sess-1", reason="delete", profile="default")
        self.assertEqual(ctx.emitted[1:], [("conv-1", DESKTOP_MODEL_ROUTE_EVENT, {
            "action": "clear", "session_id": "conv-1", "profile": "default",
            "offer_id": payload["offer_id"], "reason": "session_deleted",
        })])
        retired = ctx.rpcs[RPC_AUTHORIZE_APPLY](payload, session_id="conv-1")
        self.assertFalse(retired["authorized"])
        self.assertEqual(retired["reason"], "offer_retired")
        manager = ctx.rpcs[RPC_AUTHORIZE_APPLY].__self__
        self.assertFalse(manager.publish_recommendation(parsed, session_id="sess-1", conversation_id="conv-1"))

    def test_unsupported_host_without_emit_or_rpc_fails_closed(self):
        for flags in ({"with_emit": False, "with_register_rpc": True}, {"with_emit": True, "with_register_rpc": False}):
            with self.subTest(**flags):
                ctx = _FakeDesktopContext(self.base_config, **flags)
                mgr, status = register_desktop_model_route_apply(ctx, enabled=True)
                self.assertIsNone(mgr)
                self.assertEqual(status["registered"], False)
                self.assertEqual(status["reason"], "host_desktop_rpc_seam_unavailable")

    def test_non_desktop_and_delegated_and_forked_and_cron_turns_stay_silent(self):
        cases = [
            {"surface": "cli"},
            {"surface": "tui"},
            {"surface": "telegram"},
            {"surface": "desktop", "delegated": True},
            {"surface": "desktop", "fork_origin": "background_review"},
            {"surface": "desktop", "cron_exec": SimpleNamespace(job_id="j1")},
            {"surface": "desktop", "turn_client": {"kind": "tui"}},
        ]
        for case in cases:
            with self.subTest(**case):
                ctx = _FakeDesktopContext(self.base_config, **case)
                mgr = ApprovedModelDesktopOfferManager(ctx, now_fn=lambda: self.now)
                with patch("hermes_switchyard.desktop_model_apply.redact_for_jev", side_effect=lambda s: (s, None)):
                    delivered = mgr.publish_recommendation(
                        self._selected_result(), session_id="s1", conversation_id="c1"
                    )
                self.assertFalse(delivered)
                self.assertEqual(ctx.emitted, [])

    def test_authorize_apply_rejects_spoof_cross_session_expiry_revocation_and_replay(self):
        clock = [self.now]
        ctx = _FakeDesktopContext(self.base_config, profile_name="Work")
        mgr = ApprovedModelDesktopOfferManager(ctx, ttl_seconds=60, now_fn=lambda: clock[0])

        with patch("hermes_switchyard.desktop_model_apply.redact_for_jev", side_effect=lambda s: (s, None)):
            self.assertTrue(
                mgr.publish_recommendation(self._selected_result(), session_id="rt-1", conversation_id="conv-1")
            )
            offer = ctx.emitted[0][2]
            self.assertEqual(offer["profile"], "work")

            # Spoofed offer_id fails closed.
            spoof = mgr.authorize_apply(
                {"offer_id": "spoofed_offer_id_12345678", "model": offer["model"], "provider": offer["provider"], "registry_version": "2026-12"},
                session_id="conv-1",
            )
            self.assertEqual((spoof["authorized"], spoof["reason"], spoof["clear"]), (False, "offer_not_found", True))

            # Cross-session probe fails closed WITHOUT clearing conv-1's offer.
            cross = mgr.authorize_apply(
                {"offer_id": offer["offer_id"], "model": offer["model"], "provider": offer["provider"], "registry_version": "2026-12"},
                session_id="conv-other",
            )
            self.assertEqual((cross["authorized"], cross["reason"], cross["clear"]), (False, "session_mismatch", False))

            # Tampered model/provider fails closed.
            tampered = mgr.authorize_apply(
                {"offer_id": offer["offer_id"], "model": "other-model", "provider": offer["provider"], "registry_version": "2026-12"},
                session_id="conv-1",
            )
            self.assertEqual((tampered["authorized"], tampered["reason"]), (False, "offer_payload_mismatch"))

            # Rightful session still passes after cross-session probe.
            ok = mgr.authorize_apply(
                {"offer_id": offer["offer_id"], "model": offer["model"], "provider": offer["provider"], "registry_version": "2026-12"},
                session_id="conv-1",
            )
            self.assertTrue(ok["authorized"])

            # Live approval revocation fails closed and retires the offer.
            ctx.config["approved_model_registry"] = _sample_registry(approved=False)
            revoked = mgr.authorize_apply(
                {"offer_id": offer["offer_id"], "model": offer["model"], "provider": offer["provider"], "registry_version": "2026-12"},
                session_id="conv-1",
            )
            self.assertEqual((revoked["authorized"], revoked["reason"], revoked["clear"]), (False, "registry_invalid", True))

            # Re-enable approval and verify version change, registry expiry, feature disable, TTL expiry, and dismiss.
            ctx.config["approved_model_registry"] = _sample_registry(approved=True)
            self.assertTrue(
                mgr.publish_recommendation(self._selected_result(), session_id="rt-1", conversation_id="conv-1")
            )
            offer2 = ctx.emitted[-1][2]
            ctx.config["approved_model_registry_version"] = "2026-13"
            changed = mgr.authorize_apply(
                {"offer_id": offer2["offer_id"], "model": offer2["model"], "provider": offer2["provider"], "registry_version": "2026-12"},
                session_id="conv-1",
            )
            self.assertEqual((changed["authorized"], changed["reason"], changed["clear"]), (False, "registry_version_changed", True))

            # TTL expiry check.
            ctx.config["approved_model_registry_version"] = "2026-12"
            self.assertTrue(
                mgr.publish_recommendation(self._selected_result(), session_id="rt-1", conversation_id="conv-1")
            )
            offer3 = ctx.emitted[-1][2]
            clock[0] = self.now + timedelta(seconds=61)
            expired = mgr.authorize_apply(
                {"offer_id": offer3["offer_id"], "model": offer3["model"], "provider": offer3["provider"], "registry_version": "2026-12"},
                session_id="conv-1",
            )
            self.assertEqual((expired["authorized"], expired["reason"], expired["clear"]), (False, "offer_expired", True))

            # Dismiss blocks subsequent authorize_apply (anti-replay).
            clock[0] = self.now
            self.assertTrue(
                mgr.publish_recommendation(self._selected_result(), session_id="rt-1", conversation_id="conv-1")
            )
            offer4 = ctx.emitted[-1][2]
            dismissed = mgr.dismiss({"offer_id": offer4["offer_id"], "outcome": "dismissed"}, session_id="conv-1")
            self.assertEqual(dismissed, {"ok": True, "dismissed": True, "outcome": "dismissed"})
            replayed = mgr.authorize_apply(
                {"offer_id": offer4["offer_id"], "model": offer4["model"], "provider": offer4["provider"], "registry_version": "2026-12"},
                session_id="conv-1",
            )
            self.assertEqual((replayed["authorized"], replayed["reason"], replayed["clear"]), (False, "offer_retired", True))

            # Abstained result supersedes & clears existing offer.
            self.assertTrue(
                mgr.publish_recommendation(self._selected_result(), session_id="rt-1", conversation_id="conv-1")
            )
            offer5 = ctx.emitted[-1][2]
            self.assertFalse(
                mgr.publish_recommendation({"status": "abstained", "applied": False}, session_id="rt-1", conversation_id="conv-1")
            )
            self.assertEqual(ctx.emitted[-1][2]["action"], "clear")
            cleared_auth = mgr.authorize_apply(
                {"offer_id": offer5["offer_id"], "model": offer5["model"], "provider": offer5["provider"], "registry_version": "2026-12"},
                session_id="conv-1",
            )
            self.assertEqual(cleared_auth["reason"], "offer_retired")

            # on_unload / close invalidates active offers.
            self.assertTrue(
                mgr.publish_recommendation(self._selected_result(), session_id="rt-1", conversation_id="conv-1")
            )
            offer6 = ctx.emitted[-1][2]
            mgr.close()
            after_close = mgr.authorize_apply(
                {"offer_id": offer6["offer_id"], "model": offer6["model"], "provider": offer6["provider"], "registry_version": "2026-12"},
                session_id="conv-1",
            )
            self.assertEqual(after_close["reason"], "offer_manager_closed")

    def test_unsafe_model_or_provider_tokens_are_refused(self):
        for bad_model, bad_provider in (
            ("gpt-5 --global", "openai-codex"),
            ("--global", "openai-codex"),
            ("reset", "openai-codex"),
            ("gpt-5\n--global", "openai-codex"),
            ("gpt-5", "openai --global"),
            ("gpt-5", "--provider"),
        ):
            with self.subTest(model=bad_model, provider=bad_provider):
                cfg = {**self.base_config, "approved_model_registry": _sample_registry(model=bad_model, provider=bad_provider)}
                ctx = _FakeDesktopContext(cfg)
                mgr = ApprovedModelDesktopOfferManager(ctx, now_fn=lambda: self.now)
                with patch("hermes_switchyard.desktop_model_apply.redact_for_jev", side_effect=lambda s: (s, None)):
                    delivered = mgr.publish_recommendation(
                        self._selected_result(model=bad_model, provider=bad_provider),
                        session_id="s1",
                        conversation_id="c1",
                    )
                self.assertFalse(delivered)
                self.assertEqual(ctx.emitted, [])

    def test_undelivered_emit_does_not_leave_orphan_offer(self):
        ctx = _FakeDesktopContext(self.base_config, emit_return=False)
        mgr = ApprovedModelDesktopOfferManager(ctx, now_fn=lambda: self.now)
        with patch("hermes_switchyard.desktop_model_apply.redact_for_jev", side_effect=lambda s: (s, None)):
            self.assertFalse(
                mgr.publish_recommendation(self._selected_result(), session_id="s1", conversation_id="c1")
            )
        offer = ctx.emitted[0][2]
        auth = mgr.authorize_apply(
            {"offer_id": offer["offer_id"], "model": offer["model"], "provider": offer["provider"], "registry_version": "2026-12"},
            session_id="c1",
        )
        self.assertFalse(auth["authorized"])
        self.assertEqual(auth["reason"], "offer_retired")


class DesktopModelApplyNodeFixtureTests(unittest.TestCase):
    def test_node_desktop_model_route_apply_fixture(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node runtime unavailable")
        proc = subprocess.run(
            [node, "--experimental-vm-modules", str(NODE_FIXTURE)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node Desktop model-route apply fixture failed:\nstdout={proc.stdout}\nstderr={proc.stderr}",
        )


class NativePinnedHermesDesktopApplyContractTests(unittest.TestCase):
    def test_pinned_hermes_desktop_surface_lint_clean(self):
        try:
            from hermes_cli.plugin_validate_desktop import desktop_review_findings, desktop_surface_hits
        except ModuleNotFoundError as exc:
            if exc.name in {"hermes_cli", "hermes_cli.plugin_validate_desktop"}:
                if os.environ.get("SWITCHYARD_REQUIRE_HERMES") == "1":
                    self.fail(f"Required Hermes desktop validator unavailable: {exc}")
                self.skipTest("Hermes desktop surface validator unavailable")
            raise

        self.assertEqual(desktop_surface_hits(REPO_ROOT), [])
        self.assertEqual(desktop_surface_hits(REPO_ROOT, desktop_review_findings), [])

    def test_pinned_hermes_config_set_value_parses_strictly_session_only(self):
        try:
            from hermes_cli.model_switch import parse_model_switch_args, resolve_persist_behavior
        except ModuleNotFoundError as exc:
            if exc.name in {"hermes_cli", "hermes_cli.model_switch"}:
                if os.environ.get("SWITCHYARD_REQUIRE_HERMES") == "1":
                    self.fail(f"Required Hermes model_switch parser unavailable: {exc}")
                self.skipTest("Hermes model_switch module unavailable")
            raise

        value = "gpt-5.6-luna-900k --provider openai-codex --session"
        parsed = parse_model_switch_args(value)
        self.assertEqual(parsed.errors, ())
        self.assertEqual(parsed.target, "gpt-5.6-luna-900k")
        self.assertEqual(parsed.explicit_provider, "openai-codex")
        self.assertTrue(parsed.is_session)
        self.assertFalse(parsed.is_global)
        self.assertFalse(parsed.is_once)
        self.assertFalse(parsed.is_reset)
        self.assertFalse(
            resolve_persist_behavior(
                parsed.is_global,
                parsed.is_session,
                is_once=parsed.is_once,
                explicit_provider=parsed.explicit_provider,
            )
        )

    def test_pinned_hermes_plugin_rpc_end_to_end_dispatch_and_profile_isolation(self):
        try:
            from gateway.session_contract import SessionRef
            from gateway.session_plugin_rpc import call_plugin_rpc
            from hermes_cli.plugin_events import plugin_event_name
            from hermes_cli.plugins import PluginManager
            from hermes_cli.plugins_context import PluginContext
        except ModuleNotFoundError as exc:
            if exc.name in {
                "gateway",
                "gateway.session_contract",
                "gateway.session_plugin_rpc",
                "hermes_cli",
                "hermes_cli.plugin_events",
                "hermes_cli.plugins",
                "hermes_cli.plugins_context",
            }:
                if os.environ.get("SWITCHYARD_REQUIRE_HERMES") == "1":
                    self.fail(f"Required Hermes plugin RPC modules unavailable: {exc}")
                self.skipTest("Hermes plugin RPC modules unavailable")
            raise
        from persistence.core.errors import AuthorityRefusal

        self.assertEqual(
            plugin_event_name("hermes-switchyard", DESKTOP_MODEL_ROUTE_EVENT),
            DESKTOP_MODEL_ROUTE_WIRE_EVENT,
        )
        self.assertEqual(
            plugin_event_name("hermes-switchyard", RPC_AUTHORIZE_APPLY, kind="RPC method"),
            RPC_AUTHORIZE_APPLY_WIRE,
        )
        self.assertEqual(
            plugin_event_name("hermes-switchyard", RPC_DISMISS, kind="RPC method"),
            RPC_DISMISS_WIRE,
        )

        with tempfile.TemporaryDirectory() as tmp:
            hermes_home = Path(tmp) / "hermes-home"
            hermes_home.mkdir(mode=0o700)
            now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)
            valid_until = (now + timedelta(hours=2)).isoformat()
            config = {
                "approved_model_desktop_apply": True,
                "approved_model_registry": _sample_registry(),
                "approved_model_registry_version": "2026-12",
                "approved_model_registry_valid_until": valid_until,
            }

            manager = PluginManager()
            manifest = SimpleNamespace(name="hermes-switchyard", key="hermes-switchyard")
            ctx = PluginContext(manifest, manager)

            emitted: list[tuple[str, str, dict]] = []
            with patch.object(ctx, "get_config", side_effect=lambda k, default=None: config.get(k, default)), patch.object(
                ctx, "emit_to_session", side_effect=lambda sid, ev, payload: (emitted.append((sid, ev, payload)) or True)
            ), patch.object(ctx, "session_surface", return_value="desktop"), patch.object(
                ctx, "turn_client", return_value={"kind": "desktop"}
            ), patch.object(ctx, "in_delegated_child", return_value=False), patch.object(
                ctx, "fork_origin", return_value=""
            ), patch("hermes_switchyard.desktop_model_apply.redact_for_jev", side_effect=lambda s: (s, None)):
                mgr, status = register_desktop_model_route_apply(ctx, enabled=True)
                self.assertIsNotNone(mgr)
                self.assertTrue(status["registered"])
                mgr._now = lambda: now
                self.assertIn(RPC_AUTHORIZE_APPLY_WIRE, manager._plugin_rpc_methods)
                self.assertIn(RPC_DISMISS_WIRE, manager._plugin_rpc_methods)

                delivered = mgr.publish_recommendation(
                    {
                        "status": "selected",
                        "selected": "routine-worker",
                        "recommendation": {
                            "id": "routine-worker",
                            "provider": "openai-codex",
                            "model": "gpt-5.6-luna-900k",
                            "account": "included",
                        },
                        "applied": False,
                        "registry_version": "2026-12",
                    },
                    session_id="conv-native-1",
                    conversation_id="conv-native-1",
                )
                self.assertTrue(delivered)
                offer = emitted[0][2]

                class _FakeAuthority:
                    def __init__(self, profile_dir: Path):
                        self.profile_id = str(profile_dir)
                        self.runner = None
                        self.authorized_calls: list[tuple] = []

                    def authorize(self, actor, ref, capability):
                        self.authorized_calls.append((actor, ref, capability))

                authority = _FakeAuthority(hermes_home)
                connection = SimpleNamespace(
                    authority=authority,
                    actor=SimpleNamespace(capabilities=frozenset({"session:control"})),
                )
                handler = manager._plugin_rpc_methods[RPC_AUTHORIZE_APPLY_WIRE]
                ref = SessionRef(str(hermes_home), "conv-native-1")

                # Authorized call through real gateway.session_plugin_rpc.call_plugin_rpc succeeds.
                result = asyncio.run(
                    call_plugin_rpc(
                        connection,
                        ref,
                        RPC_AUTHORIZE_APPLY_WIRE,
                        handler,
                        {
                            "session_id": "conv-native-1",
                            "offer_id": offer["offer_id"],
                            "model": "gpt-5.6-luna-900k",
                            "provider": "openai-codex",
                            "registry_version": "2026-12",
                        },
                    )
                )
                self.assertTrue(result["authorized"])
                self.assertEqual(result["config_set_value"], "gpt-5.6-luna-900k --provider openai-codex --session")

                # Cross-profile call fails closed inside real Hermes gateway authorize().
                with self.assertRaises(AuthorityRefusal) as exc_info:
                    asyncio.run(
                        call_plugin_rpc(
                            connection,
                            ref,
                            RPC_AUTHORIZE_APPLY_WIRE,
                            handler,
                            {
                                "session_id": "conv-native-1",
                                "profile": "other-profile",
                                "offer_id": offer["offer_id"],
                                "model": "gpt-5.6-luna-900k",
                                "provider": "openai-codex",
                                "registry_version": "2026-12",
                            },
                        )
                    )
                self.assertEqual(exc_info.exception.reason, "profile_mismatch")


if __name__ == "__main__":
    unittest.main()
