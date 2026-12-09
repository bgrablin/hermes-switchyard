"""OpenRouter and TypeSafe Jev model-alias validation and resolution matrix."""

from __future__ import annotations

import unittest
from unittest.mock import patch

import hermes_switchyard
from hermes_switchyard import approval_review, client


class OpenRouterModelAliasTests(unittest.TestCase):
    def test_constructor_accepts_admitted_openrouter_models_and_rejects_others(self):
        for model in (
            "typesafe/jev-1.13",
            "typesafe/jev-1.13-20260917",
            "typesafe/jev-1.14",
            "typesafe/jev-1.14-20261014",
        ):
            with self.subTest(accepted=model):
                decider = client.DecisionClient(
                    api_key="fixture-key",
                    endpoint=client.DEFAULT_ENDPOINT,
                    model=model,
                )
                self.assertEqual(decider.model, model)

        for endpoint, bad_model in (
            (client.DEFAULT_ENDPOINT, "typesafe/jev-1.14-20261015"),
            (client.DEFAULT_ENDPOINT, "typesafe/jev-1.15"),
            (client.DEFAULT_ENDPOINT, "jev-1.14"),
            (client.TYPESAFE_ENDPOINT, "typesafe/jev-1.14"),
        ):
            with self.subTest(endpoint=endpoint, rejected=bad_model):
                with self.assertRaises(ValueError):
                    client.DecisionClient(
                        api_key="fixture-key",
                        endpoint=endpoint,
                        model=bad_model,
                    )

    def test_openrouter_resolution_matrix_prevents_cross_version_drift(self):
        accepted = {
            "typesafe/jev-1.13": {"typesafe/jev-1.13", "typesafe/jev-1.13-20260917"},
            "typesafe/jev-1.13-20260917": {"typesafe/jev-1.13-20260917"},
            "typesafe/jev-1.14": {"typesafe/jev-1.14", "typesafe/jev-1.14-20261014"},
            "typesafe/jev-1.14-20261014": {"typesafe/jev-1.14-20261014"},
        }
        all_openrouter = sorted(client.OPENROUTER_MODELS)
        for requested, valid_resolved in accepted.items():
            decider = client.DecisionClient(
                api_key="fixture-key",
                endpoint=client.DEFAULT_ENDPOINT,
                model=requested,
            )
            for resolved in all_openrouter:
                with self.subTest(requested=requested, resolved=resolved):
                    if resolved in valid_resolved:
                        self.assertEqual(
                            decider._validate_resolved_model(resolved), resolved
                        )
                    else:
                        with self.assertRaisesRegex(
                            ValueError, "different allowed alias"
                        ):
                            decider._validate_resolved_model(resolved)

    def test_dated_openrouter_pins_reject_bare_aliases(self):
        for pinned, bare in (
            ("typesafe/jev-1.13-20260917", "typesafe/jev-1.13"),
            ("typesafe/jev-1.14-20261014", "typesafe/jev-1.14"),
        ):
            decider = client.DecisionClient(
                api_key="fixture-key",
                endpoint=client.DEFAULT_ENDPOINT,
                model=pinned,
            )
            with self.subTest(pinned=pinned, bare=bare):
                with self.assertRaisesRegex(ValueError, "different allowed alias"):
                    decider._validate_resolved_model(bare)

    def test_typesafe_resolution_matrix_and_openrouter_slug_rejection(self):
        latest = client.DecisionClient(
            api_key="fixture-key",
            endpoint=client.TYPESAFE_ENDPOINT,
            model="jev-latest",
        )
        for resolved in ("jev-latest", "jev-1.13", "jev-1.13.0", "jev-1.14", "jev-1.14.0"):
            with self.subTest(requested="jev-latest", resolved=resolved):
                self.assertEqual(latest._validate_resolved_model(resolved), resolved)

        for pinned in ("jev-1.13", "jev-1.14"):
            decider = client.DecisionClient(
                api_key="fixture-key",
                endpoint=client.TYPESAFE_ENDPOINT,
                model=pinned,
            )
            for candidate in ("jev-1.13", "jev-1.13.0", "jev-1.14", "jev-1.14.0", "jev-latest"):
                with self.subTest(requested=pinned, resolved=candidate):
                    if candidate == pinned:
                        self.assertEqual(
                            decider._validate_resolved_model(candidate), candidate
                        )
                    else:
                        with self.assertRaisesRegex(
                            ValueError, "different allowed alias"
                        ):
                            decider._validate_resolved_model(candidate)

        with self.assertRaisesRegex(ValueError, "outside the allowed aliases"):
            latest._validate_resolved_model("typesafe/jev-1.14")

    def test_non_string_resolved_values_raise_value_error(self):
        decider = client.DecisionClient(
            api_key="fixture-key",
            endpoint=client.DEFAULT_ENDPOINT,
            model="typesafe/jev-1.14",
        )
        for bad in (None, [], {}):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, "outside the allowed aliases"):
                    decider._validate_resolved_model(bad)

    def test_default_openrouter_model_remains_frozen_baseline(self):
        # Moving EXPECTED_MODEL from typesafe/jev-1.13 requires a frozen comparison.
        self.assertEqual(client.EXPECTED_MODEL, "typesafe/jev-1.13")
        decider = client.DecisionClient(api_key="fixture-key")
        self.assertEqual(decider.model, client.EXPECTED_MODEL)

    def test_decide_end_to_end_with_jev_114_and_dated_response(self):
        seen_payloads = []

        def fake_transport(payload):
            seen_payloads.append(payload)
            return {
                "model": "typesafe/jev-1.14-20261014",
                "answers": {
                    "route": {
                        "choice": "docs",
                        "probabilities": {"docs": 0.9, "code": 0.1},
                        "confidence": 0.9,
                    }
                },
                "usage": {"prompt_tokens": 10, "completion_tokens": 2, "cost": 0.0001},
            }

        decider = client.DecisionClient(
            api_key="fixture-key",
            endpoint=client.DEFAULT_ENDPOINT,
            model="typesafe/jev-1.14",
            transport=fake_transport,
        )
        result = decider.decide(
            {"task": "Synthetic route check", "data_class": "public_synthetic"},
            {
                "route": {
                    "type": "choice",
                    "criteria": {"docs": "Documentation task", "code": "Coding task"},
                    "instructions": "Pick one.",
                }
            },
            public_or_sanitized_data_ack=True,
        )
        self.assertEqual(len(seen_payloads), 1)
        self.assertEqual(seen_payloads[0]["model"], "typesafe/jev-1.14")
        self.assertEqual(seen_payloads[0]["provider"], {"allow_fallbacks": False})
        self.assertEqual(result["model"], "typesafe/jev-1.14-20261014")

    def test_decide_rejects_cross_version_resolved_model(self):
        def fake_transport(_payload):
            return {
                "model": "typesafe/jev-1.14-20261014",
                "answers": {
                    "route": {
                        "choice": "docs",
                        "probabilities": {"docs": 0.9, "code": 0.1},
                        "confidence": 0.9,
                    }
                },
                "usage": {"prompt_tokens": 10, "completion_tokens": 2, "cost": 0.0001},
            }

        decider = client.DecisionClient(
            api_key="fixture-key",
            endpoint=client.DEFAULT_ENDPOINT,
            model="typesafe/jev-1.13",
            transport=fake_transport,
        )
        with self.assertRaisesRegex(ValueError, "different allowed alias"):
            decider.decide(
                {"task": "Synthetic route check", "data_class": "public_synthetic"},
                {
                    "route": {
                        "type": "choice",
                        "criteria": {"docs": "Documentation task", "code": "Coding task"},
                        "instructions": "Pick one.",
                    }
                },
                public_or_sanitized_data_ack=True,
            )

    def test_resolution_table_invariants(self):
        self.assertTrue(client.OPENROUTER_MODELS.isdisjoint(client.TYPESAFE_MODELS))
        for endpoint, table in client._RESOLUTIONS.items():
            allowed = set(table.keys())
            for requested, valid in table.items():
                with self.subTest(endpoint=endpoint, requested=requested):
                    self.assertIn(requested, valid)
                    self.assertTrue(valid.issubset(allowed))

    def test_approval_client_routes_each_slug_to_its_provider_and_keeps_keys_apart(self):
        messages = [
            {
                "role": "system",
                "content": "You are a security reviewer for an AI coding agent.",
            },
            {"role": "user", "content": "<command>\npwd\n</command>"},
        ]
        secrets = {"TYPESAFE_API_KEY": "ts-key", "OPENROUTER_API_KEY": "or-key"}
        approver = approval_review.ApprovalClient(
            api_key="ts-key", enabled=lambda: True
        )
        with (
            patch("agent.secret_scope.get_secret", side_effect=lambda name: secrets.get(name, "")),
            patch(
                "hermes_switchyard.approval_review.DecisionClient",
                wraps=client.DecisionClient,
            ) as mock_client,
            patch(
                "hermes_switchyard.approval_review.review_command",
                return_value={
                    "verdict": "ESCALATE",
                    "review_attempted": False,
                    "request_count": 0,
                    "reason": "synthetic",
                },
            ),
        ):
            for model, endpoint, key in (
                ("typesafe/jev-1.14", client.DEFAULT_ENDPOINT, "or-key"),
                ("jev-1.14", client.TYPESAFE_ENDPOINT, "ts-key"),
                (None, client.TYPESAFE_ENDPOINT, "ts-key"),
            ):
                with self.subTest(model=model):
                    result = approver.create(messages=messages, model=model)
                    kwargs = mock_client.call_args.kwargs
                    self.assertEqual((kwargs["endpoint"], kwargs["api_key"]), (endpoint, key))
                    self.assertEqual(result.model, kwargs["model"])
            del secrets["OPENROUTER_API_KEY"]
            with self.assertRaisesRegex(ValueError, "no approval credential"):
                approver.create(messages=messages, model="typesafe/jev-1.14")
            with self.assertRaisesRegex(ValueError, "unsupported approval model"):
                approver.create(messages=messages, model="other")
            # Explicit base_url binds its api_key to that endpoint even when secret_scope is empty.
            secrets.clear()
            bound = approval_review.ApprovalClient(
                api_key="ts-only", base_url=client.TYPESAFE_ENDPOINT, enabled=lambda: True
            )
            bound.create(messages=messages, model=None)
            self.assertEqual(
                (mock_client.call_args.kwargs["endpoint"], mock_client.call_args.kwargs["api_key"]),
                (client.TYPESAFE_ENDPOINT, "ts-only"),
            )
            with self.assertRaisesRegex(ValueError, "no approval credential"):
                bound.create(messages=messages, model="typesafe/jev-1.14")
            unbound = approval_review.ApprovalClient(api_key="fixture-key", enabled=lambda: True)
            with self.assertRaisesRegex(ValueError, "no approval credential"):
                unbound.create(messages=messages, model="jev-1.14")
        with self.assertRaisesRegex(ValueError, "unsupported approval endpoint"):
            approval_review.ApprovalClient(base_url="https://example.invalid/v1")

    def test_constructor_error_lists_endpoint_and_allowed_without_echoing_input(self):
        secret_like = "sk-or-secret-value"
        for endpoint, label, expected_allowed in (
            (client.DEFAULT_ENDPOINT, "OpenRouter", "typesafe/jev-1.14"),
            (client.TYPESAFE_ENDPOINT, "TypeSafe", "jev-latest"),
        ):
            with self.subTest(endpoint=endpoint):
                with self.assertRaises(ValueError) as ctx:
                    client.DecisionClient(
                        api_key="fixture-key",
                        endpoint=endpoint,
                        model=secret_like,
                    )
                message = str(ctx.exception)
                self.assertIn(label, message)
                self.assertIn(expected_allowed, message)
                self.assertNotIn(secret_like, message)

    def test_registered_client_factory_routes_openrouter_114_and_rejects_auto_with_typesafe_key(
        self,
    ):
        class Context:
            def __init__(self, settings):
                self.settings = settings

            def get_config(self, key, default=None):
                return self.settings.get(key, default)

            def register_auxiliary_task(self, *_args, **_kwargs):
                pass

            def register_tool(self, **_kwargs):
                pass

            def register_skill(self, *_args, **_kwargs):
                pass

            def register_hook(self, *_args, **_kwargs):
                pass

        def register_factory(settings):
            captured = {}

            def fake_hook(**kwargs):
                captured.update(kwargs)
                return None

            with patch.object(
                hermes_switchyard,
                "build_pre_llm_call_hook",
                side_effect=fake_hook,
            ):
                hermes_switchyard.register(Context(settings))
                return captured["client_factory"]

        secrets = {"typesafe": "ts-secret-fixture", "openrouter": "or-secret-fixture"}
        with patch.object(
            hermes_switchyard,
            "_secret",
            side_effect=lambda provider: secrets.get(provider),
        ):
            client_114 = register_factory(
                {"jev_provider": "openrouter", "jev_model": "typesafe/jev-1.14"}
            )()
            try:
                self.assertEqual(client_114.endpoint, client.DEFAULT_ENDPOINT)
                self.assertEqual(client_114.model, "typesafe/jev-1.14")
            finally:
                client_114.close()

            client_default = register_factory(
                {"jev_provider": "openrouter", "jev_model": ""}
            )()
            try:
                self.assertEqual(client_default.endpoint, client.DEFAULT_ENDPOINT)
                self.assertEqual(client_default.model, client.EXPECTED_MODEL)
            finally:
                client_default.close()

            factory_auto = register_factory(
                {"jev_provider": "auto", "jev_model": "typesafe/jev-1.14"}
            )
            with self.assertRaises(ValueError) as ctx:
                factory_auto()
            message = str(ctx.exception)
            self.assertIn("TypeSafe", message)
            self.assertIn("jev-latest", message)
            self.assertNotIn("ts-secret-fixture", message)


if __name__ == "__main__":
    unittest.main()
