from __future__ import annotations

import unittest
from datetime import datetime, timezone

from hermes_switchyard import tool_history
from hermes_switchyard.model_policy import recommend_approved_model


class FakeClient:
    def __init__(self, *, score=0.95, error=None):
        self.score = score
        self.error = error
        self.calls = []

    def decide(self, state, questions, *, public_or_sanitized_data_ack=False):
        self.calls.append((state, questions, public_or_sanitized_data_ack))
        if self.error is not None:
            raise self.error
        return {
            "model": "typesafe/jev-1.13",
            "answers": {name: {"noul": self.score} for name in questions},
            "usage": {"cost": 0.001},
            "latency_ms": 1,
        }


REGISTRY = [
    {
        "id": "cheap-qualified",
        "provider": "openai-codex",
        "model": "gpt-5.6-luna-900k",
        "account": "included",
        "approved": True,
        "data_classes_allowed": ["public"],
        "tool_capabilities": ["terminal"],
        "context_limit": 900000,
        "cost": 0.0,
        "description": "Approved routine worker",
    },
    {
        "id": "expensive-qualified",
        "provider": "openai-codex",
        "model": "gpt-5.6-sol-900k",
        "account": "included",
        "approved": True,
        "data_classes_allowed": ["public"],
        "tool_capabilities": ["terminal"],
        "context_limit": 900000,
        "cost": 1.0,
        "description": "Approved coordinator",
    },
]


class ApprovedModelPolicyTests(unittest.TestCase):
    def test_selects_cheapest_qualified_registry_entry_without_switching(self):
        client = FakeClient()
        result = recommend_approved_model(
            task="public terminal task",
            requirements={"data_classes": ["public"], "tool_capabilities": ["terminal"]},
            registry=REGISTRY,
            registry_version="2026-09",
            valid_until="2026-12-31T00:00:00+00:00",
            client=client,
            public_or_sanitized_data_ack=True,
            now=datetime(2026, 9, 19, tzinfo=timezone.utc),
        )
        self.assertEqual(result["status"], "selected")
        self.assertEqual(result["selected"], "cheap-qualified")
        self.assertEqual(result["recommendation"]["provider"], "openai-codex")
        self.assertEqual(result["recommendation"]["model"], "gpt-5.6-luna-900k")
        self.assertEqual(result["recommendation"]["account"], "included")
        self.assertFalse(result["applied"])
        self.assertEqual(result["registry_version"], "2026-09")
        self.assertEqual(len(client.calls), 1)

    def test_stale_registry_abstains_without_provider_call(self):
        client = FakeClient()
        result = recommend_approved_model(
            task="public task",
            requirements={},
            registry=REGISTRY,
            registry_version="2026-09",
            valid_until="2026-09-01T00:00:00+00:00",
            client=client,
            public_or_sanitized_data_ack=True,
            now=datetime(2026, 9, 19, tzinfo=timezone.utc),
        )
        self.assertEqual(result["status"], "stale_registry")
        self.assertEqual(result["abstention_reason"], "registry_expired")
        self.assertEqual(client.calls, [])

    def test_invalid_or_unauthorized_registry_fails_before_provider(self):
        for registry in (
            [{**REGISTRY[0], "approved": False}],
            [{**REGISTRY[0], "provider": ""}],
            [{**REGISTRY[0], "account": ""}],
            [{**REGISTRY[0], "model": ""}],
        ):
            client = FakeClient()
            result = recommend_approved_model(
                task="public task",
                requirements={},
                registry=registry,
                registry_version="2026-09",
                valid_until="2026-12-31T00:00:00+00:00",
                client=client,
                public_or_sanitized_data_ack=True,
                now=datetime(2026, 9, 19, tzinfo=timezone.utc),
            )
            self.assertEqual(result["status"], "invalid_registry")
            self.assertEqual(client.calls, [])

    def test_provider_failure_is_distinct_and_never_falls_back(self):
        client = FakeClient(error=RuntimeError("synthetic provider failure"))
        result = recommend_approved_model(
            task="public task",
            requirements={},
            registry=REGISTRY,
            registry_version="2026-09",
            valid_until="2026-12-31T00:00:00+00:00",
            client=client,
            public_or_sanitized_data_ack=True,
            now=datetime(2026, 9, 19, tzinfo=timezone.utc),
        )
        self.assertEqual(result["status"], "provider_unavailable")
        self.assertIsNone(result["selected"])
        self.assertNotIn("synthetic provider failure", str(result))
        self.assertEqual(len(client.calls), 1)


    def test_bad_registry_field_types_fail_closed_as_invalid_registry(self):
        for overrides in (
            {"tool_capabilities": "terminal"},
            {"context_limit": 0},
            {"context_limit": "900k"},
            {"cost": float("nan")},
            {"cost": float("inf")},
            {"data_classes_allowed": ["public", "public"]},
        ):
            registry = [{**REGISTRY[0], **overrides}]
            client = FakeClient()
            result = recommend_approved_model(
                task="public task",
                requirements={},
                registry=registry,
                registry_version="2026-09",
                valid_until="2026-12-31T00:00:00+00:00",
                client=client,
                public_or_sanitized_data_ack=True,
                now=datetime(2026, 9, 19, tzinfo=timezone.utc),
            )
            self.assertEqual(result["status"], "invalid_registry", overrides)
            self.assertEqual(result["abstention_reason"], "registry_validation_failed")
            self.assertEqual(client.calls, [])

    def test_malformed_jev_response_is_provider_unavailable_not_generic_error(self):
        class MalformedClient:
            def decide(self, state, questions, *, public_or_sanitized_data_ack=False):
                return {"unexpected": True}

        result = recommend_approved_model(
            task="public task",
            requirements={},
            registry=REGISTRY,
            registry_version="2026-09",
            valid_until="2026-12-31T00:00:00+00:00",
            client=MalformedClient(),
            public_or_sanitized_data_ack=True,
            now=datetime(2026, 9, 19, tzinfo=timezone.utc),
        )
        self.assertEqual(result["status"], "provider_unavailable")
        self.assertEqual(result["abstention_reason"], "invalid_response")

    def test_fit_miss_keeps_abstained_even_when_others_were_over_budget(self):
        over_budget = [
            {**REGISTRY[0], "id": "over-budget", "cost": 10.0},
            {**REGISTRY[1], "id": "over-budget-2", "cost": 20.0},
        ]

        class FailingFitClient(FakeClient):
            def __init__(self):
                super().__init__(score=0.05)

        # Over-budget-only registry: budget_exhausted is correct.
        client_a = FailingFitClient()
        result_a = recommend_approved_model(
            task="public terminal task",
            requirements={"data_classes": ["public"], "tool_capabilities": ["terminal"], "budget": 0.001},
            registry=over_budget,
            registry_version="2026-09",
            valid_until="2026-12-31T00:00:00+00:00",
            client=client_a,
            public_or_sanitized_data_ack=True,
            now=datetime(2026, 9, 19, tzinfo=timezone.utc),
        )
        self.assertEqual(result_a["status"], "budget_exhausted")

        # Mixed registry: an eligible candidate was evaluated and missed fit; abstained, not budget_exhausted.
        client_b = FailingFitClient()
        result_b = recommend_approved_model(
            task="public terminal task",
            requirements={"data_classes": ["public"], "tool_capabilities": ["terminal"], "budget": 0.001},
            registry=REGISTRY + over_budget,
            registry_version="2026-09",
            valid_until="2026-12-31T00:00:00+00:00",
            client=client_b,
            public_or_sanitized_data_ack=True,
            now=datetime(2026, 9, 19, tzinfo=timezone.utc),
        )
        self.assertEqual(result_b["status"], "abstained")


class BatchFailingClient(FakeClient):
    """Answer the first ``succeed`` batches, then fail like a provider transport."""

    def __init__(self, *, succeed, **kwargs):
        super().__init__(**kwargs)
        self.succeed = succeed

    def decide(self, state, questions, *, public_or_sanitized_data_ack=False):
        if len(self.calls) >= self.succeed:
            self.calls.append((state, questions, public_or_sanitized_data_ack))
            raise RuntimeError("synthetic provider failure detail")
        return super().decide(state, questions, public_or_sanitized_data_ack=public_or_sanitized_data_ack)


def _wide_registry(count=201):
    """More approved entries than one Jev routing batch holds."""
    return [{**REGISTRY[0], "id": f"routine-{index}", "cost": float(index)} for index in range(count)]


class ApprovedModelAccountingTests(unittest.TestCase):
    NOW = datetime(2026, 9, 19, tzinfo=timezone.utc)
    REQUIREMENTS = {"data_classes": ["public"], "tool_capabilities": ["terminal"]}

    def _recommend(self, client, **overrides):
        kwargs = {
            "task": "public terminal task",
            "requirements": self.REQUIREMENTS,
            "registry": REGISTRY,
            "registry_version": "2026-09",
            "valid_until": "2026-12-31T00:00:00+00:00",
            "client": client,
            "public_or_sanitized_data_ack": True,
            "now": self.NOW,
        }
        kwargs.update(overrides)
        return recommend_approved_model(**kwargs)

    def test_fit_miss_abstention_keeps_billed_request_accounting(self):
        client = FakeClient(score=0.05)
        result = self._recommend(client)
        self.assertEqual(result["status"], "abstained")
        self.assertEqual(result["abstention_reason"], "no_candidate_met_capability_fit_threshold")
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(result["request_count"], 1)
        self.assertEqual(result["latency_ms"], 1)
        self.assertEqual(result["total_latency_ms"], 1.0)
        self.assertEqual(result["usage"], {"cost": 0.001})
        self.assertEqual(result["total_usage"], {"cost": 0.001})
        self.assertEqual(tool_history.extract_usage_metrics(result), (1, 1.0, 0.001, None, False))

    def test_multi_batch_selection_reports_totals_across_batches(self):
        client = FakeClient()
        result = self._recommend(client, registry=_wide_registry())
        self.assertEqual(result["status"], "selected")
        self.assertEqual(result["selected"], "routine-0")
        batches = len(client.calls)
        self.assertGreaterEqual(batches, 2)
        self.assertEqual(result["request_count"], batches)
        # usage/latency_ms describe the last batch; the totals cover every batch.
        self.assertEqual(result["usage"], {"cost": 0.001})
        self.assertAlmostEqual(result["total_usage"]["cost"], 0.001 * batches)
        self.assertEqual(result["total_latency_ms"], float(batches))
        request_count, latency_ms, cost, _tokens, incomplete = tool_history.extract_usage_metrics(result)
        self.assertEqual((request_count, latency_ms, incomplete), (batches, float(batches), False))
        self.assertAlmostEqual(cost, 0.001 * batches)

    def test_later_batch_failure_keeps_redacted_partial_subtotal(self):
        client = BatchFailingClient(succeed=1)
        result = self._recommend(client, registry=_wide_registry())
        self.assertEqual(len(client.calls), 2)
        self.assertEqual(result["status"], "provider_unavailable")
        self.assertEqual(result["abstention_reason"], "jev_provider_unavailable")
        self.assertIsNone(result["selected"])
        self.assertIs(result["total_usage_incomplete"], True)
        self.assertEqual(
            result["partial_accounting"],
            {
                "request_count": 1,
                "total_latency_ms": 1.0,
                "total_usage": {"cost": 0.001},
                "cost_known": True,
                "model": "typesafe/jev-1.13",
            },
        )
        self.assertNotIn("synthetic provider failure detail", str(result))
        self.assertEqual(tool_history.extract_usage_metrics(result), (1, 1.0, 0.001, None, True))

    def test_first_request_failure_is_unknown_cost_not_free(self):
        client = BatchFailingClient(succeed=0)
        result = self._recommend(client)
        self.assertEqual(result["status"], "provider_unavailable")
        self.assertNotIn("partial_accounting", result)
        self.assertEqual(
            tool_history.extract_usage_metrics(result, fallback_latency_ms=7.0),
            (0, 7.0, None, None, True),
        )

    def test_local_outcomes_record_no_request(self):
        # Local policy excludes every entry: route_model runs but sends nothing.
        client = FakeClient()
        local = self._recommend(client, requirements={"data_classes": ["private"]})
        self.assertEqual(local["status"], "abstained")
        self.assertEqual(local["abstention_reason"], "no_eligible_candidates")
        self.assertEqual(client.calls, [])
        self.assertEqual(local["request_count"], 0)
        self.assertEqual(local["usage"], {})
        self.assertEqual(
            tool_history.extract_usage_metrics(local, fallback_latency_ms=3.0),
            (0, 3.0, 0.0, None, False),
        )
        # Registry checks fail before route_model, so no accounting keys appear.
        for overrides, status in (
            ({"valid_until": "2026-01-01T00:00:00+00:00"}, "stale_registry"),
            ({"registry": []}, "invalid_registry"),
        ):
            with self.subTest(status):
                result = self._recommend(FakeClient(), **overrides)
                self.assertEqual(result["status"], status)
                self.assertFalse({"request_count", "usage", "total_usage"} & set(result))
                self.assertEqual(
                    tool_history.extract_usage_metrics(result, fallback_latency_ms=3.0),
                    (0, 3.0, 0.0, None, False),
                )


class ClosingClient(FakeClient):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.closed = 0

    def close(self):
        self.closed += 1


class ApprovedModelClientLifecycleTests(unittest.TestCase):
    NOW = datetime(2026, 9, 19, tzinfo=timezone.utc)

    def _recommend(self, factory, **overrides):
        kwargs = {
            "task": "public terminal task",
            "requirements": {"data_classes": ["public"], "tool_capabilities": ["terminal"]},
            "registry": REGISTRY,
            "registry_version": "2026-09",
            "valid_until": "2026-12-31T00:00:00+00:00",
            "client_factory": factory,
            "public_or_sanitized_data_ack": True,
            "now": self.NOW,
        }
        kwargs.update(overrides)
        return recommend_approved_model(**kwargs)

    def test_rejected_registry_never_builds_a_client(self):
        cases = {
            "missing_version": ({"registry_version": ""}, "invalid_registry"),
            "invalid_deadline": ({"valid_until": "not-a-date"}, "invalid_registry"),
            "expired": ({"valid_until": "2026-01-01T00:00:00+00:00"}, "stale_registry"),
            "empty": ({"registry": []}, "invalid_registry"),
            "malformed": ({"registry": [{"id": "x"}]}, "invalid_registry"),
        }
        for name, (overrides, status) in cases.items():
            with self.subTest(name):
                built = []
                result = self._recommend(lambda: built.append(1) or ClosingClient(), **overrides)
                self.assertEqual(result["status"], status)
                self.assertEqual(built, [])

    def test_invalid_deadlines_never_build_a_client(self):
        def unexpected_client():
            self.fail("invalid deadline reached the client factory")

        for value in (None, False, True, "3", 0, -1, 601, float("inf"), float("nan")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self._recommend(unexpected_client, deadline_seconds=value)

    def test_timeout_never_selects_or_applies_a_model(self):
        client = FakeClient(error=TimeoutError("synthetic timeout"))
        result = self._recommend(lambda: client, deadline_seconds=0.5)
        self.assertEqual(result["status"], "provider_unavailable")
        self.assertIsNone(result["selected"])
        self.assertFalse(result["applied"])
        self.assertEqual(len(client.calls), 1)

    def test_valid_registry_builds_once_and_closes_on_success(self):
        clients = []

        def factory():
            clients.append(ClosingClient())
            return clients[-1]

        result = self._recommend(factory)
        self.assertEqual(result["status"], "selected")
        self.assertEqual(len(clients), 1)
        self.assertEqual(clients[0].closed, 1)

    def test_owned_client_is_closed_when_provider_fails(self):
        for error, reason in (
            (RuntimeError("down"), "jev_provider_unavailable"),
            (ValueError("bad"), "invalid_response"),
            (KeyError("unexpected"), None),
        ):
            with self.subTest(type(error).__name__):
                clients = []

                def factory(error=error):
                    clients.append(ClosingClient(error=error))
                    return clients[-1]

                if reason is None:
                    with self.assertRaises(KeyError):
                        self._recommend(factory)
                else:
                    result = self._recommend(factory)
                    self.assertEqual(result["status"], "provider_unavailable")
                    self.assertEqual(result["abstention_reason"], reason)
                self.assertEqual(len(clients), 1)
                self.assertEqual(clients[0].closed, 1)

    def test_factory_error_propagates_and_explicit_client_is_not_closed(self):
        def broken():
            raise RuntimeError("no credentials")

        with self.assertRaises(RuntimeError):
            self._recommend(broken)
        caller_owned = ClosingClient()
        result = self._recommend(lambda: self.fail("factory used"), client=caller_owned)
        self.assertEqual(result["status"], "selected")
        self.assertEqual(caller_owned.closed, 0)


if __name__ == "__main__":
    unittest.main()
