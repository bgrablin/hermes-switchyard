"""Offline invariant tests for plugin.yaml metadata, CLI alias, trimmed guide, and catalog docs."""
from __future__ import annotations

import argparse
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import hermes_switchyard
from hermes_switchyard import egress, receipt_state
from hermes_switchyard.reasoning_effort_adapter import EFFORT_MODES

ROOT = Path(__file__).resolve().parent.parent


def _load_manifest() -> dict:
    text = (ROOT / "plugin.yaml").read_text(encoding="utf-8")
    try:
        from ruamel.yaml import YAML

        parser = YAML(typ="safe", pure=True)
        parser.version = (1, 1)
        return parser.load(text)
    except ImportError:
        import yaml

        return yaml.safe_load(text)


class PluginManifestSchemaTests(unittest.TestCase):
    def test_manifest_yaml_parses_cleanly_without_stray_keys_and_matches_contract(self):
        manifest = _load_manifest()
        self.assertEqual(manifest["name"], "hermes-switchyard")
        self.assertEqual(manifest["manifest_version"], 1)
        self.assertEqual(manifest["requires_hermes"], ">=0.21.3")
        self.assertEqual(
            manifest["provides_tools"],
            [
                "jev_assess",
                "jev_computer_use",
                "jev_skill_select",
                "jev_skill_select_many",
                "jev_model_route",
                "jev_model_route_approved",
                "jev_session_search_rerank",
            ],
        )
        self.assertEqual(
            manifest["provides_hooks"],
            [
                "pre_tool_call",
                "transform_tool_result",
                "pre_llm_call",
                "post_llm_call",
                "post_tool_call",
                "post_api_request",
                "on_tool_start",
                "on_skill_lifecycle",
                "on_session_delete",
                "subagent_start",
                "subagent_stop",
            ],
        )
        self.assertEqual(manifest["provides_middleware"], ["llm_request", "tool_execution"])
        self.assertNotIn("capabilities", manifest)

        schema = manifest["config_schema"]
        self.assertIn("approved_model_registry", schema)
        registry_spec = schema["approved_model_registry"]
        self.assertNotIn("never inferred", registry_spec)
        self.assertEqual(
            set(registry_spec), {"type", "default", "description", "label"}
        )
        self.assertTrue(registry_spec["description"].endswith("never inferred"))

        allowed_spec_keys = {
            "type",
            "default",
            "description",
            "label",
            "choices",
            "secret",
            "env",
            "required",
        }
        # Keep config_schema types compatible with CI pin dad0057 (Hermes 0.21.3).
        allowed_types = {"str", "int", "float", "bool", "list", "dict"}
        for key, spec in schema.items():
            with self.subTest(setting=key):
                self.assertIsInstance(spec, dict)
                self.assertTrue(set(spec).issubset(allowed_spec_keys), set(spec))
                self.assertIn(spec.get("type"), allowed_types)
                self.assertIs(type(spec.get("label")), str)
                self.assertTrue(spec["label"].strip())
                self.assertIs(type(spec.get("description")), str)
                self.assertTrue(spec["description"].strip())
                if "choices" in spec:
                    choices = spec["choices"]
                    self.assertIsInstance(choices, list)
                    self.assertTrue(choices)
                    self.assertEqual(spec["type"], "str")
                    for item in choices:
                        self.assertIs(
                            type(item),
                            str,
                            f"{key} choice {item!r} parsed as {type(item).__name__}, not str",
                        )
                    self.assertIn(spec["default"], choices)

        self.assertEqual(schema["jev_provider"]["choices"], ["auto", "typesafe", "openrouter"])
        self.assertEqual(schema["activity_notice_style"]["choices"], ["inline", "toast"])
        self.assertEqual(
            set(schema["automatic_skill_routing_mode"]["choices"]),
            set(egress.ROUTING_MODES),
        )
        self.assertEqual(
            schema["automatic_skill_consumer_mode"]["choices"], ["load", "advisory"]
        )
        self.assertEqual(
            schema["automatic_skill_jev_mode"]["choices"], ["always", "uncertain_only"]
        )
        self.assertEqual(
            schema["automatic_skill_hosted_detail"]["choices"],
            ["names", "descriptions", "excerpt", "compact_descriptions"],
        )
        self.assertEqual(
            set(schema["adaptive_reasoning_effort_mode"]["choices"]),
            set(EFFORT_MODES),
        )
        self.assertEqual(
            schema["adaptive_reasoning_effort_receipt_mode"]["choices"],
            ["auto", "always", "off"],
        )
        for freeform_key in (
            "api_endpoint",
            "jev_model",
            "adaptive_reasoning_effort_default",
        ):
            self.assertNotIn("choices", schema[freeform_key])

        for key, env_name in (
            ("typesafe_api_key", "TYPESAFE_API_KEY"),
            ("openrouter_api_key", "OPENROUTER_API_KEY"),
        ):
            self.assertIn(key, schema)
            spec = schema[key]
            self.assertEqual(spec["type"], "str")
            self.assertIs(spec.get("secret"), True)
            self.assertEqual(spec.get("env"), env_name)
            self.assertNotIn("default", spec)
            self.assertIsNot(spec.get("required"), True)

    def test_hermes_settings_fields_renders_secrets_and_choices_when_hermes_available(self):
        try:
            from hermes_cli.plugins_settings.fields import (
                plugin_settings_fields,
                save_plugin_settings,
            )
        except ModuleNotFoundError as exc:
            if exc.name not in {
                "hermes_cli",
                "hermes_cli.plugins_settings",
                "hermes_cli.plugins_settings.fields",
            }:
                raise
            self.skipTest(f"Hermes plugins_settings is unavailable on this host: {exc}")

        with mock.patch("hermes_cli.config.load_config_readonly", return_value={}), \
             mock.patch("hermes_cli.config.get_env_value", return_value=""):
            fields = plugin_settings_fields("hermes-switchyard", ROOT)

        by_key = {field["key"]: field for field in fields}
        notices = by_key["activity_notice_enabled"]
        self.assertEqual(notices["type"], "boolean")
        self.assertIs(notices["default"], True)
        self.assertIs(notices["value"], True)
        self.assertIs(notices["required"], False)
        self.assertEqual(by_key["activity_notice_style"]["value"], "inline")

        for key, env_name in (
            ("typesafe_api_key", "TYPESAFE_API_KEY"),
            ("openrouter_api_key", "OPENROUTER_API_KEY"),
        ):
            self.assertEqual(by_key[key]["type"], "secret")
            self.assertEqual(by_key[key]["env"], env_name)
            self.assertIs(by_key[key]["has_value"], False)
            self.assertIs(by_key[key]["required"], False)
            with self.assertRaises(ValueError):
                save_plugin_settings("hermes-switchyard", ROOT, {key: "fixture-key"})

        self.assertEqual(by_key["adaptive_reasoning_effort_receipt_mode"]["type"], "enum")
        self.assertEqual(
            by_key["adaptive_reasoning_effort_receipt_mode"]["choices"],
            ["auto", "always", "off"],
        )
        self.assertEqual(by_key["automatic_skill_routing_mode"]["type"], "enum")
        self.assertEqual(
            by_key["automatic_skill_routing_mode"]["choices"],
            ["hosted_sanitized", "local_only", "off"],
        )

        gate = by_key["consequential_tool_gate"]
        self.assertIs(gate["default"], False)
        self.assertTrue(gate["label"].startswith("Experimental"))
        self.assertTrue(gate["description"].startswith("Experimental"))
        self.assertIn("leave off for everyday use", gate["description"].lower())

        smart = by_key["smart_approval_provider"]
        self.assertIs(smart["default"], False)
        self.assertTrue(smart["label"].startswith("Experimental"))
        self.assertTrue(smart["description"].startswith("Experimental"))
        self.assertIn("leave off for everyday use", smart["description"].lower())

    def test_smart_approval_provider_manifest_marks_experimental_and_warns(self):
        spec = _load_manifest()["config_schema"]["smart_approval_provider"]
        self.assertEqual(spec["type"], "bool")
        self.assertIs(spec["default"], False)
        self.assertTrue(spec["label"].startswith("Experimental"))

        description = spec["description"]
        lowered = description.lower()
        self.assertTrue(description.startswith("Experimental"))
        self.assertIn("leave off for everyday use", lowered)
        self.assertIn("switchyard-approvals", description)
        self.assertIn("auxiliary.approval", description)
        self.assertIn("TYPESAFE_API_KEY", description)
        self.assertIn("OPENROUTER_API_KEY", description)
        self.assertIn("strict per-provider credential isolation", lowered)
        self.assertIn("does not change the host approval provider automatically", lowered)
        self.assertIn("extra human escalations", lowered)
        self.assertIn("blocking jev network call", lowered)

    def test_consequential_tool_gate_manifest_marks_experimental_and_warns(self):
        spec = _load_manifest()["config_schema"]["consequential_tool_gate"]
        self.assertEqual(spec["type"], "bool")
        self.assertIs(spec["default"], False)
        self.assertTrue(spec["label"].startswith("Experimental"))

        description = spec["description"]
        lowered = description.lower()
        self.assertTrue(description.startswith("Experimental"))
        self.assertIn("leave off for everyday use", lowered)
        self.assertIn("repeated", lowered)
        self.assertIn("safe preview", lowered)
        self.assertIn("only to this invocation", lowered)
        self.assertIn("session", lowered)
        self.assertIn("always", lowered)
        self.assertIn("pre_tool_call", description)
        for tool_name in ("terminal", "execute_code", "write_file", "patch", "delegate_task"):
            self.assertIn(tool_name, description)
        self.assertIn("inspects arguments on every tool call", lowered)
        self.assertIn("does not grant execution or replace native authorization", lowered)


class SecondaryCliAliasAndGuideTests(unittest.TestCase):
    def setUp(self):
        hermes_switchyard.reset_runtime_status()
        self.addCleanup(hermes_switchyard.reset_runtime_status)

    def test_secondary_cli_alias_hermes_switchyard_registers_alongside_switchyard(self):
        cli_commands = {}
        tools = []
        hooks = []

        class Context:
            def get_config(self, _key, default=None):
                return default

            def register_cli_command(self, **kwargs):
                cli_commands[kwargs["name"]] = kwargs

            def register_tool(self, **kwargs):
                tools.append(kwargs["name"])

            def register_hook(self, name, _cb):
                hooks.append(name)

            def register_middleware(self, *_args, **_kwargs):
                pass

            def register_skill(self, *_args, **_kwargs):
                pass

            def register_auxiliary_task(self, *_args, **_kwargs):
                pass

        with tempfile.TemporaryDirectory(prefix="switchyard-alias-") as home, \
             mock.patch.dict(os.environ, {"HERMES_HOME": home}):
            hermes_switchyard.register(Context())

        self.assertEqual(set(cli_commands), {"switchyard", "hermes-switchyard"})
        for alias in ("switchyard", "hermes-switchyard"):
            self.assertIs(cli_commands[alias]["setup_fn"], hermes_switchyard._setup_cli)
            self.assertIs(cli_commands[alias]["handler_fn"], hermes_switchyard._cli_handler)

        manifest = _load_manifest()
        self.assertEqual(sorted(tools), sorted(manifest["provides_tools"]))
        self.assertTrue(set(hooks).issubset(set(manifest["provides_hooks"])))

        with tempfile.TemporaryDirectory(prefix="switchyard-alias-data-") as data_dir:
            data_path = Path(data_dir)
            (data_path / "receipt-history.jsonl").write_text("", encoding="utf-8")
            (data_path / "effort-history.jsonl").write_text("", encoding="utf-8")
            with mock.patch.object(receipt_state, "_plugin_data_dir", return_value=data_path):
                outputs = {}
                for alias in ("switchyard", "hermes-switchyard"):
                    parser = argparse.ArgumentParser()
                    cli_commands[alias]["setup_fn"](parser)
                    for argv in (
                        ["status", "--json"],
                        ["setup", "--provider", "typesafe"],
                    ):
                        parsed = parser.parse_args(argv)
                        self.assertEqual(parsed.switchyard_command, argv[0])
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        code = cli_commands[alias]["handler_fn"](parser.parse_args(["wow", "--json"]))
                    self.assertEqual(code, 0)
                    payload = json.loads(buf.getvalue())
                    # Drop wall-clock window timestamps so a 1-second rollover between calls cannot flake.
                    window = payload.get("window")
                    if isinstance(window, dict):
                        self.assertEqual(set(window), {"days", "from", "to"})
                        payload["window"] = {"days": window["days"]}
                    outputs[alias] = payload
                self.assertEqual(outputs["switchyard"], outputs["hermes-switchyard"])

    def test_after_install_guide_is_trimmed_and_preserves_disclosures(self):
        path = ROOT / "after-install.md"
        text = path.read_text(encoding="utf-8").strip()
        lines = text.splitlines()
        self.assertTrue(lines)
        self.assertLessEqual(len(lines), 45)
        self.assertEqual(text, hermes_switchyard._after_install_text())
        for required in (
            "hermes switchyard setup --provider typesafe",
            "hermes switchyard setup --provider openrouter",
            "hermes gateway restart",
            "public_or_sanitized_data_ack",
            "automatic_skill_routing_mode local_only",
            "adaptive_reasoning_effort false",
            "hermes switchyard guide",
            "hermes hermes-switchyard",
            "ensure-toolsets",
            "README.md",
            "docs/SETUP.md",
        ):
            self.assertIn(required, text)

    def test_install_docs_lead_with_catalog_install_and_secondary_source_install(self):
        catalog_cli = "hermes plugins install hermes-switchyard --enable"
        catalog_uri = "hermes://plugin/install?catalog=hermes-switchyard"
        source_repo = "bgrablin/hermes-switchyard"

        checks = (
            (ROOT / "README.md", "## Quickstart", "## What you'll see"),
            (ROOT / "docs/SETUP.md", "## Step 1: Install and enable", "## Step 2: Add a Jev key"),
            (ROOT / "docs/RELEASE.md", "## Installation choices", "## OpenRouter and Jev access"),
        )
        for doc_path, start_heading, end_heading in checks:
            with self.subTest(doc=doc_path.name):
                full = doc_path.read_text(encoding="utf-8")
                start = full.index(start_heading)
                end = full.index(end_heading, start)
                section = full[start:end]
                self.assertIn(catalog_cli, section)
                self.assertIn(catalog_uri, section)
                self.assertIn(source_repo, section)
                self.assertLess(section.index(catalog_cli), section.index(source_repo))

        release_text = (ROOT / "docs/RELEASE.md").read_text(encoding="utf-8")
        self.assertNotIn("future catalog admission", release_text)


if __name__ == "__main__":
    unittest.main()
