"""Hermes PluginContext host compatibility for get_config-less 0.19 hosts."""

from __future__ import annotations

import ast
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest import mock

from hermes_switchyard import egress_redaction, host_compat
import hermes_switchyard as plugin

HOST_PACKAGES = frozenset({
    "agent",
    "approval",
    "tools",
    "hermes_cli",
    "gateway",
    "model_tools",
    "providers",
    "toolsets",
    "tui_gateway",
    "hermes_constants",
})


def _install_fake_hermes_cli(fake_cfg: dict):
    """Install a temporary hermes_cli.config.load_config for fallback tests."""
    hermes_cli = ModuleType("hermes_cli")
    config = ModuleType("hermes_cli.config")

    def load_config():
        return fake_cfg

    config.load_config = load_config  # type: ignore[attr-defined]
    hermes_cli.config = config  # type: ignore[attr-defined]
    return {
        "hermes_cli": hermes_cli,
        "hermes_cli.config": config,
    }


class CtxGetConfigTests(unittest.TestCase):
    def test_prefers_native_get_config(self):
        ctx = SimpleNamespace(
            get_config=lambda key, default=None: f"native:{key}:{default}"
        )
        self.assertEqual(
            host_compat.ctx_get_config(ctx, "jev_provider", default="auto"),
            "native:jev_provider:auto",
        )

    def test_default_when_host_lacks_get_config(self):
        ctx = SimpleNamespace(
            manifest=SimpleNamespace(key="hermes-switchyard", name="hermes-switchyard")
        )
        with mock.patch.dict(sys.modules, _install_fake_hermes_cli({"plugins": {"entries": {}}})):
            self.assertEqual(
                host_compat.ctx_get_config(ctx, "computer_max_steps", default=100),
                100,
            )

    def test_settings_from_entry_prefers_settings_then_legacy_config(self):
        self.assertEqual(
            host_compat._settings_from_entry(
                {
                    "allow_tool_override": False,
                    "settings": {"computer_max_steps": 7},
                    "config": {"computer_max_steps": 9},
                }
            ),
            {"computer_max_steps": 7},
        )
        self.assertEqual(
            host_compat._settings_from_entry(
                {"config": {"jev_provider": "typesafe"}, "allow_tool_override": True}
            ),
            {"jev_provider": "typesafe"},
        )
        self.assertEqual(
            host_compat._settings_from_entry({"allow_tool_override": False}),
            {},
        )

    def test_reads_nested_settings_from_load_config(self):
        """Fallback must use plugins.entries.<id>.settings, not the outer entry."""
        ctx = SimpleNamespace(
            manifest=SimpleNamespace(key="hermes-switchyard", name="hermes-switchyard")
        )
        fake_cfg = {
            "plugins": {
                "entries": {
                    "hermes-switchyard": {
                        "enabled": True,
                        "allow_tool_override": False,
                        "settings": {
                            "jev_provider": "openrouter",
                            "computer_max_steps": 42,
                            "public_or_sanitized_data_ack": False,
                        },
                    }
                }
            }
        }
        with mock.patch.dict(sys.modules, _install_fake_hermes_cli(fake_cfg)):
            self.assertEqual(
                host_compat.ctx_get_config(ctx, "computer_max_steps", default=100),
                42,
            )
            self.assertEqual(
                host_compat.ctx_get_config(ctx, "jev_provider", default="auto"),
                "openrouter",
            )
            self.assertIs(
                host_compat.ctx_get_config(
                    ctx, "public_or_sanitized_data_ack", default=True
                ),
                False,
            )
            self.assertEqual(
                host_compat.ctx_get_config(ctx, "missing", default="x"),
                "x",
            )
            # Outer host field must not be treated as a plugin setting.
            self.assertEqual(
                host_compat.ctx_get_config(ctx, "allow_tool_override", default="unset"),
                "unset",
            )

    def test_reads_legacy_config_mapping(self):
        ctx = SimpleNamespace(
            manifest=SimpleNamespace(key="hermes-switchyard", name="hermes-switchyard")
        )
        fake_cfg = {
            "plugins": {
                "entries": {
                    "hermes-switchyard": {
                        "config": {"computer_max_steps": 3},
                    }
                }
            }
        }
        with mock.patch.dict(sys.modules, _install_fake_hermes_cli(fake_cfg)):
            self.assertEqual(
                host_compat.ctx_get_config(ctx, "computer_max_steps", default=100),
                3,
            )

    def test_legacy_notice_opt_out_survives_unrelated_current_settings(self):
        ctx = SimpleNamespace(manifest=SimpleNamespace(name="hermes-switchyard"))
        entry = {
            "settings": {"activity_notice_style": "inline"},
            "config": {
                "activity_notice_enabled": False,
                "activity_notice_style": "toast",
                "adaptive_reasoning_effort": True,
            },
        }
        fake_cfg = {"plugins": {"entries": {"hermes-switchyard": entry}}}
        with mock.patch.dict(sys.modules, _install_fake_hermes_cli(fake_cfg)):
            self.assertIs(host_compat.ctx_get_config(ctx, "activity_notice_enabled", default=True), False)
            self.assertEqual(host_compat.ctx_get_config(ctx, "activity_notice_style"), "inline")
            self.assertIs(host_compat.ctx_get_config(ctx, "adaptive_reasoning_effort", default=False), False)
            entry["settings"]["activity_notice_enabled"] = None
            self.assertIsNone(host_compat.ctx_get_config(ctx, "activity_notice_enabled", default=True))


class RegisterWithoutGetConfigTests(unittest.TestCase):
    def setUp(self):
        if hasattr(plugin, "reset_runtime_status"):
            plugin.reset_runtime_status()
            self.addCleanup(plugin.reset_runtime_status)

    def test_register_completes_without_get_config(self):
        registered = {"tools": [], "hooks": [], "cli": []}

        class Context:
            manifest = SimpleNamespace(key="hermes-switchyard", name="hermes-switchyard")

            def register_tool(self, **kwargs):
                registered["tools"].append(kwargs["name"])

            def register_hook(self, name, callback):
                registered["hooks"].append(name)

            def register_cli_command(self, **kwargs):
                registered["cli"].append(kwargs["name"])

            def register_command(self, name, handler, **kwargs):
                registered.setdefault("slash", {})[name] = handler

            def register_auxiliary_task(self, *args, **kwargs):
                registered["aux"] = args[0] if args else True

            def register_skill(self, *args, **kwargs):
                pass

        with mock.patch.object(
            plugin, "_secret", side_effect=RuntimeError("no secret in unit test")
        ):
            plugin.register(Context())

        self.assertIn("switchyard", registered["cli"])
        self.assertIs(registered["slash"]["hermes-switchyard"], registered["slash"]["switchyard"])
        self.assertGreaterEqual(len(registered["tools"]), 5)
        for name in (
            "jev_assess",
            "jev_computer_use",
            "jev_skill_select",
            "jev_skill_select_many",
            "jev_model_route",
            "jev_session_search_rerank",
        ):
            self.assertIn(name, registered["tools"])


class RegisterAuxiliaryTaskTests(unittest.TestCase):
    def test_returns_false_when_host_lacks_api(self):
        self.assertFalse(
            host_compat.register_auxiliary_task(SimpleNamespace(), "writer")
        )

    def test_calls_register_auxiliary_task_once(self):
        calls = []

        class Ctx:
            def register_auxiliary_task(self, key, **kwargs):
                calls.append((key, kwargs))

        ok = host_compat.register_auxiliary_task(
            Ctx(), "hermes_switchyard_writer", display_name="x"
        )
        self.assertTrue(ok)
        self.assertEqual(calls, [("hermes_switchyard_writer", {"display_name": "x"})])


class HostSeamTests(unittest.TestCase):
    def test_missing_module_or_name_degrades_to_none(self):
        self.assertIsNone(host_compat.host_attr("switchyard_absent_host_module", "anything"))
        self.assertIsNone(host_compat.host_attr("json", "switchyard_absent_name"))
        with self.assertRaises(ImportError):
            host_compat.require_host_attr("json", "switchyard_absent_name")

    def test_private_helpers_absorb_signature_drift(self):
        module = ModuleType("hermes_cli.tools_config")
        module._get_platform_tools = lambda config: {"web"}  # drifted: no platform argument
        codex = ModuleType("agent.transports.codex")
        codex._reasoning_fields = lambda model, params, *, effort: {"reasoning": {"effort": effort}}
        approval = ModuleType("tools.approval")
        approval.detect_hardline_command = lambda command: (command == "rm -rf /", None)
        approval.hardline_scan_incomplete = lambda command: command == "budget-exhausted"
        with mock.patch.dict(sys.modules, {
            "hermes_cli.tools_config": module,
            "agent.transports.codex": codex,
            "tools.approval": approval,
        }):
            self.assertIsNone(host_compat.platform_tools({}, "cli"))
            fields = host_compat.codex_reasoning_fields("m", {}, effort="low", profile_reasoning=False)
            self.assertEqual(fields, {"reasoning": {"effort": "low"}})
            self.assertIs(host_compat.detect_hardline_command("rm -rf /"), True)
            self.assertIs(host_compat.detect_hardline_command("ls"), False)
            self.assertIsNone(host_compat.detect_hardline_command("budget-exhausted"))
            from hermes_switchyard import approval_review

            self.assertEqual(approval_review.local_command_policy("ls"), (None, None))
            self.assertEqual(
                approval_review.local_command_policy("budget-exhausted"),
                ("ESCALATE", "native_policy_unavailable"),
            )
        with mock.patch.dict(sys.modules, {"tools.approval": None}):
            self.assertIsNone(host_compat.detect_hardline_command("ls"))

    def test_private_host_symbols_are_imported_only_through_host_compat(self):
        root = Path(__file__).resolve().parents[1]
        offenders = []
        for path in [*root.glob("hermes_switchyard/*.py"), *root.glob("scripts/**/*.py")]:
            if path.name == "host_compat.py":
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            host_bindings: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        parts = alias.name.split(".")
                        if parts[0] in HOST_PACKAGES:
                            host_bindings.add(alias.asname or parts[0])
                            if any(part.startswith("_") for part in parts):
                                offenders.append(f"{path.relative_to(root)}:{node.lineno}")
                elif (isinstance(node, ast.ImportFrom) and node.level == 0 and node.module
                        and node.module.split(".")[0] in HOST_PACKAGES):
                    for alias in node.names:
                        host_bindings.add(alias.asname or alias.name)
                    if (any(part.startswith("_") for part in node.module.split("."))
                            or any(alias.name.startswith("_") for alias in node.names)):
                        offenders.append(f"{path.relative_to(root)}:{node.lineno}")
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Attribute)
                    and node.attr.startswith("_")
                    and not (node.attr.startswith("__") and node.attr.endswith("__"))
                ):
                    base = node.value
                    while isinstance(base, ast.Attribute):
                        base = base.value
                    if isinstance(base, ast.Name) and base.id in host_bindings:
                        offenders.append(f"{path.relative_to(root)}:{node.lineno}")
        self.assertEqual(offenders, [])


class HostRedactorTests(unittest.TestCase):
    def setUp(self):
        egress_redaction._reset_for_tests()
        self.addCleanup(egress_redaction._reset_for_tests)

    def test_register_adopts_ctx_redact_text_forced_for_egress(self):
        calls = []

        class Context:
            def redact_text(self, text, *, force=False):
                calls.append(force)
                return text.replace("hunter2", "[host]")

        egress_redaction.use_host_redactor(host_compat.host_redactor(Context()))
        bearer = "Bearer " + "a1B2c3D4" * 4
        spaced = "Bearer         " + "z9Y8x7W6" * 4
        long_jwt = "a1B2c3D4e5" * 30  # 300 chars (> 256)
        text, reason = egress_redaction.redact_for_jev(
            f"pw hunter2 header {bearer} wide {spaced} "
            f"Authorization: Bearer short99 Authorization: Bearer         {long_jwt}"
        )
        self.assertIsNone(reason)
        self.assertEqual(
            text,
            "pw [host] header Bearer [redacted] wide Bearer         [redacted] "
            "Authorization: Bearer [redacted] Authorization: Bearer         [redacted]",
        )
        self.assertNotIn(long_jwt[-20:], text)
        self.assertTrue(calls and all(calls))

    def test_session_search_rerank_redacts_before_truncation_and_caps_scan_size(self):
        from hermes_switchyard import session_search_rerank

        egress_redaction._reset_for_tests(lambda text: text, loaded=True)
        seen_states = []

        class StubClient:
            def decide(self, state, _questions, **_kwargs):
                seen_states.append(state)
                return {
                    "answers": {
                        "session": {
                            "choice": "s1",
                            "confidence": 0.95,
                            "probabilities": {"s1": 0.95, "s2": 0.05},
                        }
                    }
                }

        candidates = [{"session_id": "s1", "title": "alpha"}, {"session_id": "s2", "title": "beta"}]
        opaque = "fixture-" + "a1B2c3D4" * 3
        straddling = "x" * 1180 + " Bearer " + opaque
        selected = session_search_rerank.rerank_session_search(
            query=straddling, candidates=candidates, client=StubClient()
        )
        self.assertEqual(selected["query_chars"], len(straddling))
        self.assertEqual(len(seen_states), 1)
        self.assertNotIn(opaque[:8], seen_states[0]["recall_question"])
        self.assertIn("Bearer [redacted]", seen_states[0]["recall_question"])

        oversized = "x" * (session_search_rerank.MAX_QUERY_SCAN_CHARS + 1)
        out = session_search_rerank.rerank_session_search(
            query=oversized, candidates=candidates, client=StubClient()
        )
        self.assertEqual(out["fail_open_reason"], "request_too_large")
        self.assertEqual(out["query_chars"], len(oversized))
        self.assertEqual(len(seen_states), 1)

    def test_context_without_usable_redact_text_keeps_fallback(self):
        class OldContext:
            def redact_text(self, text):
                return text

        self.assertIsNone(host_compat.host_redactor(OldContext()))
        self.assertIsNone(host_compat.host_redactor(mock.MagicMock()))
        self.assertIsNone(host_compat.host_redactor(SimpleNamespace()))

    def test_reset_and_reregister_clear_previous_host_redactor(self):
        egress_redaction._reset_for_tests(lambda text: f"fallback:{text}", loaded=True)
        egress_redaction.use_host_redactor(lambda text: f"host:{text}")
        self.assertEqual(egress_redaction.redact_for_jev("hi"), ("host:hi", None))
        plugin.reset_runtime_status()
        self.assertEqual(egress_redaction.redact_for_jev("hi"), ("fallback:hi", None))
        egress_redaction.use_host_redactor(lambda text: f"host:{text}")
        egress_redaction.use_host_redactor(None)
        self.assertEqual(egress_redaction.redact_for_jev("hi"), ("fallback:hi", None))

    def test_slash_alias_registers_even_when_switchyard_name_collides(self):
        from hermes_switchyard.reasoning_effort_adapter import register_reasoning_effort_adapter

        registered = {}

        class CollidingCtx:
            def register_command(self, name, handler, **_kwargs):
                if name == "switchyard":
                    raise ValueError("already registered")
                registered[name] = handler

        receipt = register_reasoning_effort_adapter(CollidingCtx(), enabled=False)
        self.assertTrue(receipt["command_registered"])
        self.assertIn("hermes-switchyard", registered)
        reply = registered["hermes-switchyard"]("effort status")
        self.assertIn("Adaptive reasoning effort is disabled", reply)
        self.assertIn("/hermes-switchyard wow", reply)


if __name__ == "__main__":
    unittest.main()
