"""Offline contracts for the opt-in cohort delegation provider."""

import copy
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

from hermes_switchyard import cohort_routing as routing
from hermes_switchyard import egress_redaction

FAST = {"tier": "fast", "model": "fast-model", "service_tier": "fast"}
DEEP = {"tier": "deep", "profile": "deep-profile", "label": "Deep", "model": "ignored",
        "provider": "ignored", "service_tier": "fast", "reasoning_effort": "high"}
FAST_ROUTE = {"model": "fast-model", "service_tier": "fast"}
DEEP_ROUTE = {"profile": "deep-profile", "label": "Deep"}
DEFAULT = {"model": "default-model", "service_tier": "fast"}


def delegation(*routes, backend=routing.NAME):
    return {"backend": backend, "backends": {routing.NAME: {"routes": list(routes)}}}


def answers(*signals):
    result = {}
    for index, (kind, depth, ambiguous) in enumerate(signals):
        result[f"kind_{index}"] = {"choice": kind}
        result[f"depth_{index}"] = {"score": depth}
        result[f"ambiguous_{index}"] = {"noul": ambiguous}
    return {"answers": result}


class CohortRoutingTests(unittest.TestCase):
    def setUp(self):
        self.config = delegation(FAST, DEEP)
        self.client = Mock(spec=["decide", "close"])
        self.factory = Mock(return_value=self.client)
        self.enabled = Mock(return_value=True)
        self.clock = Mock(return_value=10.0)
        self.router = routing.CohortRouter(
            self.factory, enabled=self.enabled, delegation_config_loader=lambda: self.config, clock=self.clock,
        )
        self.tasks = [{"goal": "Summarize\n an entry", "context": "Public\t guide"},
                      {"goal": "List examples", "context": "Public\t guide"},
                      {"goal": "Resolve a complex design problem"}]
        self.easy = ("extract", 0, 0.0)
        self.hard = ("diagnose", 3, 1.0)
        self.client.decide.return_value = answers(self.easy, self.easy, self.hard)
        self.enterContext(patch.object(egress_redaction, "_load_redactor", return_value=str))
        self.scan = self.enterContext(patch.object(routing, "redact_for_jev", wraps=egress_redaction.redact_for_jev))

    def resolve(self, args):
        return [self.router.route_task({"index": i, **task}, DEFAULT) for i, task in enumerate(args["tasks"])]

    def test_three_tasks_use_one_redacted_batch_and_preserve_arguments(self):
        args = {"action": "spawn", "tasks": self.tasks, "max_iterations": 7}
        original = copy.deepcopy(args)
        next_call = Mock(side_effect=self.resolve)
        chosen = self.router.tool_execution("delegate_task", args, next_call)

        next_call.assert_called_once_with(args)
        self.assertIs(next_call.call_args.args[0], args)
        self.assertEqual(args, original)
        self.assertEqual(chosen, [FAST_ROUTE, FAST_ROUTE, DEEP_ROUTE])
        self.factory.assert_called_once_with()
        self.client.decide.assert_called_once()
        self.client.close.assert_called_once_with()
        state, questions = self.client.decide.call_args.args
        self.assertEqual(self.client.decide.call_args.kwargs, {"public_or_sanitized_data_ack": True})
        self.assertEqual(state, {"cohort": [
            {"task": 0, "goal": "Summarize an entry", "context": "Public guide"},
            {"task": 1, "goal": "List examples", "context": "Public guide"},
            {"task": 2, "goal": "Resolve a complex design problem"},
        ]})
        self.assertEqual({name: spec["type"] for name, spec in questions.items()}, {
            f"{name}_{i}": kind for i in range(3)
            for name, kind in (("kind", "choice"), ("depth", "score"), ("ambiguous", "noul"))
        })
        self.scan.assert_any_call(self.tasks[0]["goal"])
        self.scan.assert_any_call(self.tasks[0]["context"])

    def test_shared_context_changes_a_siblings_route(self):
        self.client.decide.return_value = answers(self.easy, ("implement", 2, 0.0), self.hard)
        args = {"tasks": copy.deepcopy(self.tasks)}
        self.assertEqual(self.router.tool_execution("delegate_task", args, self.resolve),
                         [FAST_ROUTE, FAST_ROUTE, DEEP_ROUTE])
        args["tasks"][1]["context"] = "Different public guide"
        self.assertEqual(self.router.tool_execution("delegate_task", args, self.resolve),
                         [FAST_ROUTE, DEEP_ROUTE, DEEP_ROUTE])

    def test_ineligible_batches_do_not_create_a_client(self):
        tasks = self.tasks
        cases = [
            ("single", {"tasks": tasks[:1]}, delegation(FAST, DEEP)),
            ("oversized", {"tasks": [tasks[0]] * 17}, delegation(FAST, DEEP)),
            ("other backend", {"tasks": tasks}, delegation(FAST, DEEP, backend="default")),
            ("one route", {"tasks": tasks}, delegation(FAST)),
            ("restricted goal", {"tasks": [tasks[0], {"goal": "CONFIDENTIAL\nDraft notes"}]}, delegation(FAST, DEEP)),
            ("masked context", {"tasks": [tasks[0], {"goal": "Review", "context": "token=" + "123456"}]},
             delegation(FAST, DEEP)),
        ]
        cases.extend((action, {"tasks": tasks, "action": action}, delegation(FAST, DEEP))
                     for action in ("list", "steer", "stop", "continue"))
        for name, args, config in cases:
            with self.subTest(name=name):
                self.config = config
                self.assertEqual(self.router.tool_execution("delegate_task", args, self.resolve),
                                 [{"model": "default-model"}] * len(args["tasks"]))
        self.factory.assert_not_called()

    def test_consent_revoked_during_scan_bypasses_jev(self):
        self.enabled.side_effect = [True, False]
        choice = self.router.tool_execution("delegate_task", {"tasks": self.tasks}, self.resolve)
        self.assertEqual(choice, [{"model": "default-model"}] * 3)
        self.assertEqual(self.enabled.call_count, 2)
        self.factory.assert_not_called()

    def test_bad_jev_answers_and_transport_errors_fall_back(self):
        args = {"tasks": self.tasks}
        for failure in (TimeoutError(), RuntimeError(), None):
            with self.subTest(failure=type(failure)):
                self.client.decide.side_effect = failure
                self.client.decide.return_value = {"answers": {}}
                self.assertEqual(self.router.tool_execution("delegate_task", args, self.resolve),
                                 [{"model": "default-model"}] * 3)
        for question, field, invalid in (
            ("depth_0", "score", float("nan")), ("depth_1", "score", True), ("depth_1", "score", 4),
            ("ambiguous_2", "noul", float("inf")), ("ambiguous_2", "noul", False), ("ambiguous_2", "noul", -0.1),
        ):
            with self.subTest(question=question, invalid=invalid):
                response = answers(self.easy, self.easy, self.hard)
                response["answers"][question][field] = invalid
                self.client.decide.return_value = response
                self.assertEqual(self.router.tool_execution("delegate_task", args, self.resolve),
                                 [{"model": "default-model"}] * 3)
        self.assertEqual(self.router.status()["jev_errors"], 9)
        self.assertEqual(self.client.close.call_count, 9)

    def test_dispatch_clears_plan_on_return_or_exception_without_retrying(self):
        args = {"tasks": self.tasks}
        failure = RuntimeError("dispatch failed")
        for error in (None, failure):
            with self.subTest(error=error):
                def dispatch(received):
                    picked = self.resolve(received)
                    self.assertEqual(picked, [FAST_ROUTE, FAST_ROUTE, DEEP_ROUTE])
                    # Each planned route is consumed once.
                    self.assertEqual(self.resolve(received), [{"model": "default-model"}] * 3)
                    if error is not None:
                        raise error
                    return picked

                next_call = Mock(side_effect=dispatch)
                if error is None:
                    self.assertEqual(self.router.tool_execution("delegate_task", args, next_call),
                                     [FAST_ROUTE, FAST_ROUTE, DEEP_ROUTE])
                else:
                    with self.assertRaises(RuntimeError) as raised:
                        self.router.tool_execution("delegate_task", args, next_call)
                    self.assertIs(raised.exception, failure)
                next_call.assert_called_once_with(args)
                self.assertEqual(self.resolve(args), [{"model": "default-model"}] * 3)
                self.assertEqual(self.router._plans, {})

    def test_cohort_plan_visible_across_threads(self):
        # Under plugins.isolation: host the provider runs on another thread than the middleware.
        args = {"tasks": self.tasks}
        with ThreadPoolExecutor(max_workers=1) as worker:
            def dispatch(received):
                return worker.submit(self.resolve, received).result(timeout=5)

            self.assertEqual(self.router.tool_execution("delegate_task", args, dispatch),
                             [FAST_ROUTE, FAST_ROUTE, DEEP_ROUTE])
            # Nothing is left behind for a later batch, and an expired plan is never served.
            self.assertEqual(worker.submit(self.resolve, args).result(timeout=5), [{"model": "default-model"}] * 3)

            def expire(received):
                self.clock.return_value = 10.0 + routing.PLAN_TTL_SECONDS + 1
                return worker.submit(self.resolve, received).result(timeout=5)

            self.assertEqual(self.router.tool_execution("delegate_task", args, expire),
                             [{"model": "default-model"}] * 3)
        self.assertEqual(self.router._plans, {})

    def test_explicit_zero_capability_and_distinct_credential_slots(self):
        cred_key = "api_" + "key"
        routes = routing.parse_routes(delegation(
            {**FAST, cred_key: "slot-a", "capability": 0.0, "cost_weight": 0.6, "latency_s": 1.0},
            {**FAST, cred_key: "slot-b", "capability": 0.0, "cost_weight": 0.6, "latency_s": 1.0},
        ))
        self.assertEqual((routes[0]["capability"], routes[0]["cost"], routes[0]["latency"]), (0.0, 0.6, 1.0))
        self.assertNotEqual(routes[0]["key"], routes[1]["key"])

    def test_observations_update_priors_and_discard_ambiguous_or_unstarted_children(self):
        args = {"tasks": [{"goal": "Fast goal"}, {"goal": "Deep goal"}]}
        self.client.decide.return_value = answers(self.easy, self.hard)
        for iteration in range(2):
            def spawn(received, it=iteration):
                picked = self.resolve(received)
                self.router.on_subagent_start(f"fast-{it}", "Fast goal", parent_session_id="s1", parent_turn_id="t1")
                self.router.on_subagent_start(f"deep-{it}", "Deep goal", parent_session_id="s1", parent_turn_id="t1")
                return picked

            self.assertEqual(
                self.router.tool_execution("delegate_task", args, spawn, session_id="s1", turn_id="t1"),
                [FAST_ROUTE, DEEP_ROUTE],
            )
            self.router.on_subagent_stop(f"fast-{iteration}", ("failed" if iteration else "completed"),
                                         60_000 + 40_000 * iteration)
            self.router.on_subagent_stop(f"deep-{iteration}", "completed", 500)
        stats = self.router.status()
        self.assertEqual((stats["observations"], stats["routes_tracked"]), (4, 2))
        fast_key = routing.parse_routes(self.config)[0]["key"]
        # Latency is stored per unit of task difficulty: (0.5 + d) for the easy task is 0.52.
        latency, failure, count = self.router._observed[fast_key]
        self.assertAlmostEqual(latency, 60 / 0.52 + 0.3 * (100 - 60) / 0.52)
        self.assertEqual((failure, count), (0.3, 2))
        self.client.decide.return_value = answers(self.easy, self.easy)
        self.assertEqual(self.router.tool_execution("delegate_task", args, self.resolve), [DEEP_ROUTE, DEEP_ROUTE])

        # Same-goal tasks assigned to different routes discard ambiguous attribution; unstarted tasks purge on return.
        self.router._observed.clear()
        dup_args = {"tasks": [{"goal": "Shared goal", "context": "A"}, {"goal": "Shared goal", "context": "B"}]}
        self.client.decide.return_value = answers(self.easy, self.hard)
        self.router.tool_execution("delegate_task", dup_args, lambda received: (
            self.resolve(received),
            self.router.on_subagent_start("ambig", "Shared goal", parent_session_id="s2", parent_turn_id="t2"),
        )[0], session_id="s2", turn_id="t2")
        self.router.on_subagent_stop("ambig", "failed", 9_000)
        # Unstarted child (subagent_start never fires inside next_call) leaves no stale attribution.
        self.router.tool_execution("delegate_task", args, self.resolve, session_id="s3", turn_id="t3")
        self.router.on_subagent_start("late", "Fast goal", parent_session_id="s3", parent_turn_id="t3")
        self.router.on_subagent_stop("late", "failed", 9_000)
        self.assertEqual(self.router.status()["observations"], 4)

    def test_register_requires_provider_and_middleware_seams(self):
        class DelegationProvider:
            pass

        ctx = Mock(spec=["register_delegation_provider", "register_middleware", "register_hook"])
        with patch.object(routing, "host_attr", return_value=DelegationProvider):
            self.assertIs(routing.register_cohort_router(ctx, self.router), True)
        ctx.register_delegation_provider.assert_called_once()
        provider = ctx.register_delegation_provider.call_args.args[0]
        self.assertIsInstance(provider, DelegationProvider)
        self.assertEqual(provider.name, routing.NAME)
        ctx.register_middleware.assert_called_once_with("tool_execution", self.router.tool_execution)
        self.assertEqual([call.args for call in ctx.register_hook.call_args_list], [
            ("subagent_start", self.router.on_subagent_start), ("subagent_stop", self.router.on_subagent_stop),
        ])
        for base, has_registrar, has_mw in (
            (None, True, True), (object(), True, True), (DelegationProvider, False, True),
            (DelegationProvider, True, False),
        ):
            with self.subTest(base=base, has_registrar=has_registrar, has_mw=has_mw):
                methods = ["register_hook"]
                if has_registrar:
                    methods.append("register_delegation_provider")
                if has_mw:
                    methods.append("register_middleware")
                ctx = Mock(spec=methods)
                with patch.object(routing, "host_attr", return_value=base):
                    self.assertIs(routing.register_cohort_router(ctx, self.router), False)
                self.assertEqual(ctx.mock_calls, [])

    def test_default_route_filters_metadata_and_concurrent_batches_keep_distinct_routes(self):
        self.assertEqual(
            routing._default_route({"backend": routing.NAME, "backends": {}, "model": "m", "service_tier": "fast"}),
            {"model": "m"},
        )
        self.assertEqual(
            routing._default_route({"profile": "p", "label": "P", "model": "ignored", "service_tier": "fast"}),
            {"profile": "p", "label": "P"},
        )
        args = {"tasks": [{"goal": "Task alpha"}, {"goal": "Task beta"}]}
        single = {"tasks": [{"goal": "Task alpha"}]}
        self.client.decide.side_effect = [answers(self.easy, self.hard), answers(self.hard, self.easy)]
        entered, release = __import__("threading").Event(), __import__("threading").Event()

        def first(received):
            entered.set()
            self.assertTrue(release.wait(timeout=5))
            return self.resolve(received)

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(self.router.tool_execution, "delegate_task", args, first)
            self.assertTrue(entered.wait(timeout=5))
            # Concurrent cohort with reversed Jev answers and concurrent bypassed single-task call stay isolated.
            self.assertEqual(self.router.tool_execution("delegate_task", args, self.resolve), [DEEP_ROUTE, FAST_ROUTE])
            self.assertEqual(self.router.tool_execution("delegate_task", single, self.resolve),
                             [{"model": "default-model"}])
            release.set()
            self.assertEqual(f1.result(timeout=5), [FAST_ROUTE, DEEP_ROUTE])

    def test_cohort_latency_learning_normalizes_by_difficulty_and_ignores_interrupted(self):
        args = {"tasks": [{"goal": "Easy goal"}, {"goal": "Hard goal"}]}
        self.config = delegation({**FAST, "latency_s": 10.0}, {**DEEP, "latency_s": 50.0})
        self.client.decide.return_value = answers(self.easy, self.hard)
        easy_d = routing.difficulty(self.easy[0], self.easy[1] / 3.0, self.easy[2])
        hard_d = routing.difficulty(self.hard[0], self.hard[1] / 3.0, self.hard[2])

        def spawn(received, suffix):
            picked = self.resolve(received)
            for goal in ("Easy", "Hard"):
                self.router.on_subagent_start(f"{goal}-{suffix}", f"{goal} goal",
                                              parent_session_id="s1", parent_turn_id=suffix)
            return picked

        self.router.tool_execution("delegate_task", args, lambda r: spawn(r, "t1"), session_id="s1", turn_id="t1")
        # The same 10 s base route latency on easy and hard tasks takes different wall times.
        self.router.on_subagent_stop("Easy-t1", "completed", 10_000 * (0.5 + easy_d))
        self.router.on_subagent_stop("Hard-t1", "completed", 50_000 * (0.5 + hard_d))
        fast_key, deep_key = (route["key"] for route in routing.parse_routes(self.config))
        self.assertAlmostEqual(self.router._observed[fast_key][0], 10.0)
        self.assertAlmostEqual(self.router._observed[deep_key][0], 50.0)
        # Interrupted or cancelled children are neither latency nor failure evidence.
        self.router.tool_execution("delegate_task", args, lambda r: spawn(r, "t2"), session_id="s1", turn_id="t2")
        self.router.on_subagent_stop("Easy-t2", "interrupted", 1)
        self.router.on_subagent_stop("Hard-t2", "failed", 1, exit_reason="cancelled")
        self.assertEqual(self.router._observed[fast_key], [10.0, 0.0, 1])
        self.assertEqual(self.router.status()["observations"], 2)
        self.assertEqual(self.router._active, {})

    def test_delegation_config_prefers_readonly_loader_and_copies_section(self):
        shared = {"delegation": {"backend": routing.NAME, "backends": {}}}
        readonly = Mock(return_value=shared)
        full = Mock(return_value=shared)
        seams = {"load_config_readonly": readonly, "load_config": full}
        with patch.object(routing, "host_attr", side_effect=lambda _m, name: seams.get(name)):
            section = routing._load_delegation_config()
        readonly.assert_called_once_with()
        full.assert_not_called()
        self.assertEqual(section, shared["delegation"])
        self.assertIsNot(section, shared["delegation"])
        seams.pop("load_config_readonly")
        with patch.object(routing, "host_attr", side_effect=lambda _m, name: seams.get(name)):
            self.assertEqual(routing._load_delegation_config(), shared["delegation"])
        full.assert_called_once_with()
