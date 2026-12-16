"""Cross-turn pre-load dedup and opt-in second-skill delivery in the automatic hook.

Synthetic skills and in-memory loaders only; no provider is contacted.
"""
from __future__ import annotations

import unittest
from unittest import mock

from hermes_switchyard import egress_redaction
from hermes_switchyard.client import EXPECTED_MODEL, DecisionClient
from hermes_switchyard.two_stage_routing import HOSTED_DETAIL_DESCRIPTIONS, TwoStageConfig
from hermes_switchyard.automatic import (
    DEFAULT_HOOK_CONTEXT_MAX_CHARS,
    SHORTLIST_POLICY_FULL_FAN_OUT,
    SHORTLIST_POLICY_PREFILTER,
    AutomaticSkillRecommender,
    SkillAlreadyLoaded,
    _rank_candidates,
    build_pre_llm_call_hook,
    format_already_loaded_skill,
    format_preloaded_skill,
    plan_hosted_prefilter,
)
from test_support import HermesHomeTestCase

NONE = "__jev_none_of_these__"
SKILL = "docker-management"
EXTRA = "compose-debugging"
CANDIDATES = [
    {"name": SKILL, "description": "Manage Docker containers and Compose services."},
    {"name": EXTRA, "description": "Debug Compose service startup order."},
]
TASK = "Diagnose an exiting Docker Compose container"
BODIES = {SKILL: "# Docker management\nSynthetic body.", EXTRA: "# Compose debugging\nSynthetic body."}


def _hook(bodies=BODIES, **overrides):
    options = {
        "enabled": True,
        "configured_candidates": CANDIDATES,
        "routing_mode": "local_only",
        "consumer_mode": "load",
        "skill_loader": lambda name, task_id=None: bodies[name],
        "context_max_chars": lambda: DEFAULT_HOOK_CONTEXT_MAX_CHARS,
    }
    options.update(overrides)
    return build_pre_llm_call_hook(**options)


def _history(context: str | None) -> list[dict]:
    """Hermes-shaped history: injected context lives on the api_content sidecar."""
    user = {"role": "user", "content": TASK}
    if context is not None:
        user["api_content"] = f"{TASK}\n\n{context}"
    return [user, {"role": "assistant", "content": "Done."}, {"role": "user", "content": TASK}]


class CrossTurnDedupTests(HermesHomeTestCase):
    def _turn(self, hook, turn, history, session="s1"):
        return hook(user_message=TASK, session_id=session, turn_id=turn, conversation_history=history)

    def test_live_repeat_gets_the_short_note_and_a_removed_copy_is_reinjected(self):
        hook = _hook()
        first = self._turn(hook, "t1", [{"role": "user", "content": TASK}])
        self.assertEqual(first["context"], format_preloaded_skill(SKILL, BODIES[SKILL]))

        repeat = self._turn(hook, "t2", _history(first["context"]))
        self.assertEqual(repeat["context"], format_already_loaded_skill(SKILL))
        self.assertEqual(repeat["metadata"]["skill_recommendation"]["status"], "already_loaded")

        compacted = self._turn(hook, "t3", _history(None))
        self.assertEqual(compacted["context"], first["context"])
        other_session = self._turn(hook, "t4", _history(first["context"]), session="s2")
        self.assertEqual(other_session["context"], first["context"])

    def test_changed_body_or_unknown_history_sends_the_body(self):
        hook = _hook()
        first = self._turn(hook, "t1", [])
        no_history = hook(user_message=TASK, session_id="s1", turn_id="t2")
        self.assertEqual(no_history["context"], first["context"])

        changed = dict(BODIES, **{SKILL: "# Docker management\nEdited body."})
        hook = _hook(bodies=changed)
        self._turn(hook, "t1", [])
        stale = _history(format_preloaded_skill(SKILL, BODIES[SKILL]))
        self.assertEqual(self._turn(hook, "t2", stale)["context"], format_preloaded_skill(SKILL, changed[SKILL]))

    def test_edited_body_is_resent_once_then_deduplicated(self):
        bodies = dict(BODIES)
        hook = _hook(bodies=bodies)
        first = self._turn(hook, "t1", [])
        self.assertEqual(first["context"], format_preloaded_skill(SKILL, BODIES[SKILL]))

        bodies[SKILL] = "# Docker management\nEdited body."
        second = self._turn(hook, "t2", _history(first["context"]))
        self.assertEqual(second["context"], format_preloaded_skill(SKILL, bodies[SKILL]))
        third = self._turn(hook, "t3", _history(second["context"]))
        self.assertEqual(third["context"], format_already_loaded_skill(SKILL))

    def test_recorder_stub_does_not_hide_a_copy_the_live_context_lost(self):
        def recorder(name, task_id):
            raise SkillAlreadyLoaded(name)

        hook = _hook(skill_view_recorder=recorder)
        # Untracked skill: Hermes' stub still wins, as before.
        self.assertEqual(self._turn(hook, "t1", [])["context"], format_already_loaded_skill(SKILL))

        # Like Hermes: the first view is recorded, later views get the stub.
        recorded = []

        def hermes_like(name, task_id):
            if name in recorded:
                raise SkillAlreadyLoaded(name)
            recorded.append(name)

        hook = _hook(skill_view_recorder=hermes_like)
        first = self._turn(hook, "t1", [])
        self.assertEqual(first["context"], format_preloaded_skill(SKILL, BODIES[SKILL]))
        # Compaction removed the copy; the stub must not replace the body.
        self.assertEqual(self._turn(hook, "t2", _history(None))["context"], first["context"])
        # Still live: Switchyard's own dedup sends the note.
        self.assertEqual(
            self._turn(hook, "t3", _history(first["context"]))["context"], format_already_loaded_skill(SKILL)
        )


def _two_skill_transport(payload):
    answers = {}
    for key, question in payload["questions"].items():
        if question["type"] == "noul":
            answers[key] = {"noul": 0.95}
            continue
        keys = list(question["criteria"])
        weights = {SKILL: 0.97} if payload["state"].get("stage") == 2 else {SKILL: 0.6, EXTRA: 0.3}
        weights[NONE] = 1.0 - sum(weights.values())
        answers[key] = {"choice": SKILL, "probabilities": {k: weights.get(k, 0.0) for k in keys}, "confidence": 0.97}
    return {"model": EXPECTED_MODEL, "answers": answers, "usage": {"cost": 0.0001}, "latency_ms": 5.0}


class SecondSkillTests(HermesHomeTestCase):
    def test_recommender_passes_through_the_hosted_extra_skill(self):
        egress_redaction.use_host_redactor(lambda text: text)
        self.addCleanup(egress_redaction._reset_for_tests)
        recommender = AutomaticSkillRecommender(
            configured_candidates=CANDIDATES,
            routing_mode="hosted_sanitized",
            client_factory=lambda: DecisionClient(api_key="fixture-key", transport=_two_skill_transport),
            two_stage=TwoStageConfig(hosted_detail=HOSTED_DETAIL_DESCRIPTIONS, max_preloaded_skills=2),
            adoption_capable=True,
            cache_seconds=0.0,
        )
        result = recommender.recommend(TASK)
        self.assertEqual((result["selected"], result["also_selected"]), (SKILL, [EXTRA]))

    def _run(self, also_selected, *, limit=DEFAULT_HOOK_CONTEXT_MAX_CHARS, mandatory=()):
        result = {"status": "selected", "selected": SKILL, "source": "jev", "also_selected": also_selected}
        hook = _hook(context_max_chars=lambda: limit, mandatory_skills=list(mandatory))
        with mock.patch.object(AutomaticSkillRecommender, "recommend", return_value=result):
            return hook(user_message=TASK, session_id="s1", turn_id="t1", conversation_history=[])

    def test_extra_skill_is_preloaded_beside_the_primary(self):
        response = self._run([EXTRA])
        primary = format_preloaded_skill(SKILL, BODIES[SKILL])
        self.assertEqual(response["context"], f"{primary}\n\n{format_preloaded_skill(EXTRA, BODIES[EXTRA])}")
        self.assertEqual(
            response["metadata"]["skill_recommendation"]["also_loaded"], [{"name": EXTRA, "status": "loaded"}]
        )

    def test_extra_skill_is_dropped_when_the_context_would_spill_or_conflicts(self):
        primary = format_preloaded_skill(SKILL, BODIES[SKILL])
        for kwargs in ({"limit": len(primary) + 350}, {"mandatory": (SKILL,)}):
            with self.subTest(**kwargs):
                response = self._run([EXTRA], **kwargs)
                self.assertEqual(response["context"], primary)
                self.assertNotIn("also_loaded", response["metadata"]["skill_recommendation"])
        duplicate = self._run([SKILL])
        self.assertEqual(duplicate["context"], primary)
        self.assertNotIn("also_loaded", duplicate["metadata"]["skill_recommendation"])


class HybridNeedTests(HermesHomeTestCase):
    def setUp(self):
        super().setUp()
        egress_redaction._reset_for_tests(lambda text: text, loaded=True)
        self.addCleanup(egress_redaction._reset_for_tests)

    def _turn(self, *, need=0.51, confidence=0.97, choice=SKILL, recheck=0.89, second_choice=None,
              hybrid=True, winning=0.97):
        catalog = [
            {"name": SKILL, "description": "Manage Docker containers, images, volumes, and Compose."},
            *({"name": f"report-{i}", "description": f"Prepare weekly report {i}"} for i in range(39)),
        ]
        stager = mock.Mock()
        stager.resolve_for_turn.return_value = ("shortlist", None, tuple(catalog[:24]))
        stager.last_resolution.return_value = {
            "mode": "shortlist", "reason": "hybrid_shortlist_hit", "narrowed_count": 24,
            "fallback_reason": "outside_outscored",
        }
        calls = []

        def transport(payload):
            calls.append(payload)
            if len(calls) > 1 and recheck is None:
                raise TimeoutError("synthetic recheck timeout")
            questions = payload["questions"]
            key = next(k for k in questions if k != "needs_skill")
            options = questions[key]["criteria"]
            pick = second_choice if len(calls) == 2 and second_choice else choice
            probs = {k: winning if k == pick else (1 - winning) / (len(options) - 1) for k in options}
            return {
                "model": EXPECTED_MODEL, "latency_ms": 10, "usage": {"total_tokens": 20},
                "answers": {
                    key: {"choice": pick, "confidence": confidence, "probabilities": probs},
                    "needs_skill": {"noul": need if len(calls) == 1 else recheck},
                },
            }

        hook = _hook(
            configured_candidates=catalog if hybrid else catalog[:24], predictive_stager=stager if hybrid else None,
            routing_mode="hosted_sanitized",
            client_factory=lambda: DecisionClient(api_key="fixture-key", transport=transport),
            two_stage=TwoStageConfig(single_pass=not hybrid), cache_seconds=0,
        )
        result = hook(
            user_message="How do I inspect a stopped Docker container's logs, check its mounted volumes, "
                         "and restart the Compose service cleanly?",
            session_id="hybrid", turn_id="t2",
        )
        return calls, result, hook.last_receipt

    def test_hybrid_rechecks_only_the_agreed_winner_before_preloading(self):
        calls, result, receipt = self._turn()
        self.assertEqual(receipt["staging"]["reason"], "hybrid_shortlist_hit")
        self.assertEqual(len(calls), 2)
        self.assertEqual(set(calls[1]["questions"]["skill"]["criteria"]), {SKILL, NONE})
        self.assertEqual(result["context"], format_preloaded_skill(SKILL, BODIES[SKILL]))
        self.assertEqual(receipt["request_count"], 2)
        self.assertEqual(receipt["total_usage"]["total_tokens"], 40)
        self.assertEqual(calls[0]["state"]["task"], calls[1]["state"]["task"])
        self.assertEqual(calls[1]["state"]["skills"][0]["description"],
                         calls[0]["questions"]["skill_chunk_0"]["criteria"][SKILL])

    def test_single_pass_and_other_abstentions_stay_at_one_request(self):
        for kwargs in ({"hybrid": False}, {"need": 0.5}, {"need": 0.1}, {"choice": NONE},
                       {"confidence": 0.79}, {"winning": 0.79}, {"choice": "report-2"}):
            with self.subTest(**kwargs):
                calls, result, receipt = self._turn(**kwargs)
                self.assertEqual(len(calls), 1)
                self.assertIsNone(receipt["selected"])
                self.assertFalse(result.get("context"))
        calls, _, receipt = self._turn(need=0.8)
        self.assertEqual(len(calls), 1)
        self.assertEqual(receipt["selected"], SKILL)

    def test_failed_or_abstaining_recheck_cannot_authorize_a_load_or_a_catalog_retry(self):
        for kwargs in ({"recheck": 0.79}, {"recheck": None}, {"second_choice": NONE}):
            with self.subTest(**kwargs):
                calls, result, receipt = self._turn(**kwargs)
                self.assertEqual(len(calls), 2)
                self.assertIsNone(receipt["selected"])
                self.assertFalse(result.get("context"))
                self.assertEqual(receipt["request_count"], 1 if kwargs.get("recheck", 1) is None else 2)


class SessionLoadedExclusionTests(HermesHomeTestCase):
    def setUp(self):
        super().setUp()
        egress_redaction._reset_for_tests(lambda text: text, loaded=True)
        self.addCleanup(egress_redaction._reset_for_tests)

    def _hosted_hook(self, candidates, offered_log, *, selected_name=SKILL):
        bodies = {item["name"]: f"# {item['name']}\nBody text." for item in candidates}

        def transport(payload):
            questions = payload["questions"]
            criteria = dict(questions["skill"]["criteria"])
            offered = [k for k in criteria if k != NONE]
            offered_log.append(offered)
            pick = selected_name if selected_name in offered else (offered[0] if offered else NONE)
            probs = {k: 0.92 if k == pick else 0.08 / max(1, len(criteria) - 1) for k in criteria}
            answers = {
                "needs_skill": {"noul": 0.95},
                "skill": {"choice": pick, "confidence": 0.92, "probabilities": probs},
            }
            return {
                "model": EXPECTED_MODEL,
                "request_id": "req-session-excl",
                "latency_ms": 12.0,
                "usage": {"total_tokens": 30, "cost": 0.00001},
                "answers": answers,
            }

        return build_pre_llm_call_hook(
            enabled=True,
            configured_candidates=candidates,
            routing_mode="hosted_sanitized",
            hosted_mode="always",
            consumer_mode="load",
            client_factory=lambda: DecisionClient(api_key="fixture-key", transport=transport),
            skill_loader=lambda name, task_id=None: bodies[name],
            context_max_chars=lambda: DEFAULT_HOOK_CONTEXT_MAX_CHARS,
            cache_seconds=0.0,
        )

    def test_loaded_docker_skill_enables_a_clean_single_pass_cut_on_follow_up(self):
        task = (
            "Diagnose Docker Compose container restart healthcheck dependency volumes networks startup "
            "migration service logs environment configuration outage rollback retries timeout recovery"
        )
        loaded = {
            "name": SKILL,
            "description": "Docker Compose container tooling build image registry port process filesystem inspection maintenance tutorial",
        }
        repair = {
            "name": "compose-repair",
            "description": "Compose healthcheck probe readiness inspection troubleshooting guidance checklist utility diagnostics documentation walkthrough",
        }
        description = "Service orchestration playbook example review reference tool execution verification"
        peers = [
            {"name": f"runtime-helper-{i:03d}", "description": description} for i in range(19)
        ]
        tail = [
            {"name": f"system-helper-{i:03d}", "description": f"{description} sample staging handbook commands"}
            for i in range(228)
        ]
        audit = {"name": "audit-helper", "description": "Audit Switchyard routing receipts"}
        catalog = [loaded, audit, repair, *peers, *tail]
        remaining = (repair, *peers, *tail)
        ranked = _rank_candidates(task, remaining)
        self.assertEqual(len(catalog), 250)
        self.assertLess(ranked[0][0], 0.15)
        self.assertGreater(_rank_candidates(task, (loaded,))[0][0], 0.15)
        self.assertEqual(
            plan_hosted_prefilter(ranked, catalog_size=len(remaining), single_pass_shortlist=True),
            (SHORTLIST_POLICY_FULL_FAN_OUT, None),
        )
        offered = []

        def transport(payload):
            questions = payload["questions"]
            choice_key = next(key for key, spec in questions.items() if spec["type"] == "choice")
            in_context = payload["state"].get("already_loaded_skills", [])
            criteria = questions[choice_key]["criteria"]
            offered.append((in_context, set(criteria) - {NONE}))
            choice = NONE if SKILL in in_context else repair["name"]
            return {
                "model": EXPECTED_MODEL,
                "answers": {
                    choice_key: {
                        "choice": choice, "confidence": 0.98,
                        "probabilities": {key: float(key == choice) for key in criteria},
                    },
                    "needs_skill": {"noul": 0.05 if SKILL in in_context else 0.95},
                },
                "latency_ms": 10,
            }

        hook = build_pre_llm_call_hook(
            enabled=True, configured_candidates=catalog, consumer_mode="load",
            routing_mode="hosted_sanitized", hosted_mode="always",
            client_factory=lambda: DecisionClient(api_key="fixture-key", transport=transport),
            skill_loader=lambda name, **_: f"# {name}\nSynthetic body.",
            two_stage=TwoStageConfig(hosted_detail=HOSTED_DETAIL_DESCRIPTIONS, single_pass=True),
        )
        history = _history(format_preloaded_skill(SKILL, "# Docker"))
        history += _history(format_preloaded_skill("infra/audit-helper", "# Audit"))
        response = hook(user_message=task, session_id="s1", turn_id="t3", conversation_history=history)
        self.assertEqual(offered, [([SKILL, "audit-helper"], {row["name"] for row in (repair, *peers)})])
        self.assertEqual(response["metadata"]["skill_recommendation"]["status"], "abstained")
        self.assertEqual(hook.last_receipt["shortlist_policy"], SHORTLIST_POLICY_PREFILTER)
        self.assertEqual(hook.last_receipt["request_count"], 1)
        self.assertEqual(hook.last_receipt["offered_count"], 20)
        self.assertEqual(hook.last_receipt["excluded_count"], 230)

    def test_already_loaded_context_caps_large_session_by_task_relevance(self):
        from hermes_switchyard.routing import MAX_ALREADY_LOADED_CONTEXT

        states = []

        def transport(payload):
            states.append(payload["state"])
            return {
                "model": EXPECTED_MODEL,
                "answers": {
                    "skill": {
                        "choice": NONE, "confidence": 0.98,
                        "probabilities": {name: float(name == NONE) for name in payload["questions"]["skill"]["criteria"]},
                    },
                    "needs_skill": {"noul": 0.05},
                },
            }

        irrelevant_loaded = [
            {"name": f"aaa-loaded-{idx:02d}", "description": "Unrelated ledger bookkeeping utility"}
            for idx in range(MAX_ALREADY_LOADED_CONTEXT + 8)
        ]
        relevant_loaded = {
            "name": "zzz-docker-helper",
            "description": "Docker Compose container restart healthcheck diagnostics",
        }
        recommender = AutomaticSkillRecommender(
            configured_candidates=[*irrelevant_loaded, relevant_loaded, {"name": EXTRA, "description": "Network printing"}],
            routing_mode="hosted_sanitized",
            hosted_mode="always",
            client_factory=lambda: DecisionClient(api_key="fixture-key", transport=transport),
        )
        exclude = tuple(item["name"] for item in irrelevant_loaded) + (relevant_loaded["name"],)
        result = recommender.recommend(
            "Check Docker Compose container healthcheck restart loop",
            exclude_names=exclude,
        )
        self.assertIsNone(result["selected"])
        self.assertEqual(len(states), 1)
        sent = states[0]["already_loaded_skills"]
        self.assertEqual(len(sent), MAX_ALREADY_LOADED_CONTEXT)
        self.assertEqual(sent[0], "zzz-docker-helper")

    def test_loaded_catalog_names_are_sanitized_and_isolate_staged_cache_entries(self):
        states = []

        def transport(payload):
            states.append(payload["state"])
            return {
                "model": EXPECTED_MODEL,
                "answers": {
                    "skill": {
                        "choice": EXTRA, "confidence": 0.98,
                        "probabilities": {name: float(name == EXTRA) for name in payload["questions"]["skill"]["criteria"]},
                    },
                    "needs_skill": {"noul": 0.95},
                },
            }

        recommender = AutomaticSkillRecommender(
            configured_candidates=[
                *CANDIDATES,
                {"name": "audit-helper", "description": "Audit routing receipts"},
                {"name": "unshareable label", "description": "Synthetic catalog row"},
            ],
            routing_mode="hosted_sanitized",
            client_factory=lambda: DecisionClient(api_key="fixture-key", transport=transport),
        )
        restricted = [{"name": EXTRA}]
        first = ("infra/docker-management", "uncataloged-helper", "unshareable label")
        recommender.recommend(TASK, restrict_to=restricted, exclude_names=first)
        recommender.recommend(TASK, restrict_to=restricted, exclude_names=("audit-helper",))
        result = recommender.recommend(TASK, restrict_to=restricted, exclude_names=first)
        self.assertEqual([state["already_loaded_skills"] for state in states], [[SKILL], ["audit-helper"]])
        self.assertTrue(result["cache_hit"])
        self.assertEqual(result["selected"], EXTRA)

    def test_live_skill_view_preload_and_slash_skills_are_excluded_until_compacted(self):
        import json as _json

        audit_skill = {"name": "audit-helper", "description": "Audit Switchyard routing behavior."}
        candidates = [audit_skill, *CANDIDATES]
        offered_log: list[list[str]] = []
        hook = self._hosted_hook(candidates, offered_log, selected_name=SKILL)

        # Turn 2 after Turn 1 model skill_view("audit-helper"): audit-helper is excluded from Jev candidates!
        tool_loaded_history = [
            {"role": "user", "content": "Run the audit helper first"},
            {
                "role": "tool",
                "name": "skill_view",
                "content": _json.dumps({"success": True, "name": "audit-helper", "content": "# Audit\nSteps."}),
            },
            {"role": "assistant", "content": "Audit done."},
        ]
        turn2 = hook(
            user_message="Continue the audit and diagnose an exiting Docker Compose container",
            session_id="s-excl",
            turn_id="t2",
            conversation_history=tool_loaded_history,
        )
        self.assertEqual(turn2["metadata"]["skill_recommendation"]["selected"], SKILL)
        self.assertEqual(len(offered_log), 1)
        self.assertNotIn("audit-helper", offered_log[0])
        self.assertIn(SKILL, offered_log[0])
        self.assertEqual(hook.last_receipt["excluded_count"], 1)
        self.assertEqual(hook.last_receipt["candidate_count"], 3)

        # Linked-file skill_view does NOT falsely exclude SKILL.md.
        linked_only_history = [
            {
                "role": "tool",
                "name": "skill_view",
                "content": _json.dumps(
                    {"success": True, "name": "audit-helper", "file_path": "references/guide.md", "content": "ref"}
                ),
            },
        ]
        offered_log.clear()
        hook(
            user_message="Diagnose an exiting Docker Compose container",
            session_id="s-excl",
            turn_id="t2b",
            conversation_history=linked_only_history,
        )
        self.assertIn("audit-helper", offered_log[0])

        # Switchyard preloaded block + Hermes /skill slash invocation are both excluded too.
        slash_and_preload_history = [
            {
                "role": "user",
                "content": (
                    '[IMPORTANT: The user has invoked the "audit-helper" skill, indicating they want '
                    "you to follow its instructions. The full skill content is loaded below.]\n# Audit"
                ),
            },
            {
                "role": "user",
                "content": "Next turn",
                "api_content": f"Next turn\n\n{format_preloaded_skill(SKILL, BODIES[SKILL])}",
            },
        ]
        offered_log.clear()
        hook(
            user_message="Diagnose an exiting Docker Compose container",
            session_id="s-excl",
            turn_id="t3",
            conversation_history=slash_and_preload_history,
        )
        self.assertEqual(offered_log[0], [EXTRA])
        self.assertEqual(hook.last_receipt["excluded_count"], 2)

        # Once compaction or pruning clears those messages, all candidates become eligible again.
        pruned_history = [
            {"role": "tool", "name": "skill_view", "content": "[Old tool output cleared to save context]"},
        ]
        offered_log.clear()
        hook(
            user_message="Diagnose an exiting Docker Compose container",
            session_id="s-excl",
            turn_id="t4",
            conversation_history=pruned_history,
        )
        self.assertIn("audit-helper", offered_log[0])
        self.assertIn(SKILL, offered_log[0])

        # Explicit user override still honors an already-loaded skill without calling Jev.
        offered_log.clear()
        override = hook(
            user_message="Use audit-helper to double check this",
            session_id="s-excl",
            turn_id="t5",
            conversation_history=tool_loaded_history,
        )
        self.assertEqual(override["metadata"]["skill_recommendation"]["status"], "explicit_override")
        self.assertEqual(offered_log, [])

    def test_nameless_tool_result_counts_only_when_it_answers_a_skill_view_call(self):
        import json as _json

        from hermes_switchyard.automatic import _live_session_loaded_skills

        audit = "audit-helper"
        payload = _json.dumps({"success": True, "name": audit, "content": "# Audit\nSteps."})

        def calls(*entries):
            return {"role": "assistant", "content": "", "tool_calls": list(entries)}

        def answer(call_id, key="tool_call_id"):
            return {"role": "tool", key: call_id, "content": payload}

        view = {"id": "call-view", "type": "function", "function": {"name": "skill_view", "arguments": "{}"}}
        search = {"id": "call-search", "type": "function", "function": {"name": "web_search", "arguments": "{}"}}
        not_loaded = {
            "needs setup despite content": [calls(view), {
                "role": "tool", "tool_call_id": "call-view",
                "content": _json.dumps({"success": True, "name": audit, "content": "Setup instructions",
                                        "readiness_status": "setup_needed"}),
            }],
            "no call id": [{"role": "tool", "content": payload}],
            "no matching skill_view call": [calls(view), answer("call-other")],
            "answers a web_search call": [calls(search), answer("call-search")],
            "answer before its call": [answer("call-view"), calls(view)],
            "malformed tool calls": [
                calls(
                    None, 1, "skill_view", {"id": "m1", "function": "skill_view"},
                    {"function": {"name": "skill_view"}}, {"id": 7, "name": "skill_view"},
                    {"id": "", "name": "skill_view"}, {"id": "m2", "function": None, "name": ["skill_view"]},
                ),
                {"role": "assistant", "tool_calls": "skill_view"},
                {"role": "assistant", "tool_calls": {"id": "m3", "name": "skill_view"}},
                answer("m1"), answer(7), answer(""), answer("m2"), answer("m3"),
            ],
        }
        for label, history in not_loaded.items():
            with self.subTest(label):
                self.assertEqual(_live_session_loaded_skills(history), frozenset())

        loaded = {
            "function shape": [calls(search, view), answer("call-search"), answer("call-view")],
            "flat name shape": [calls({"id": "call-flat", "name": "skill_view"}), answer("call-flat")],
            "call_id shape": [
                calls({"call_id": "call-resp", "name": "skill_view"}),
                answer("call-resp", key="call_id"),
            ],
        }
        for label, history in loaded.items():
            with self.subTest(label):
                self.assertEqual(_live_session_loaded_skills(history), frozenset({audit}))

        # Through the hook: only the answered skill_view call removes the candidate from routing.
        offered_log: list[list[str]] = []
        hook = self._hosted_hook(
            [{"name": audit, "description": "Audit Switchyard routing behavior."}, *CANDIDATES], offered_log
        )
        for turn, label in enumerate(not_loaded):
            hook(
                user_message="Diagnose an exiting Docker Compose container",
                session_id="s-nameless",
                turn_id=f"miss-{turn}",
                conversation_history=not_loaded[label],
            )
            self.assertIn(audit, offered_log[-1], label)
            self.assertEqual(hook.last_receipt["excluded_count"], 0, label)
        hook(
            user_message="Diagnose an exiting Docker Compose container",
            session_id="s-nameless",
            turn_id="hit",
            conversation_history=loaded["function shape"],
        )
        self.assertNotIn(audit, offered_log[-1])
        self.assertIn(SKILL, offered_log[-1])
        self.assertEqual(hook.last_receipt["excluded_count"], 1)

    def test_all_candidates_already_loaded_skips_hosted_call_cleanly(self):
        offered_log: list[list[str]] = []
        hook = self._hosted_hook(CANDIDATES, offered_log)
        all_loaded = [
            {"role": "user", "content": "t1", "api_content": format_preloaded_skill(SKILL, BODIES[SKILL])},
            {"role": "user", "content": "t2", "api_content": format_preloaded_skill(EXTRA, BODIES[EXTRA])},
        ]
        res = hook(
            user_message="Diagnose an exiting Docker Compose container",
            session_id="s-all",
            turn_id="t3",
            conversation_history=all_loaded,
        )
        self.assertEqual(offered_log, [])
        self.assertEqual(res["metadata"]["skill_recommendation"]["status"], "abstained")
        self.assertFalse(hook.last_receipt["hosted_attempted"])
        self.assertEqual(hook.last_receipt["hosted_skip_reason"], "all_candidates_loaded")
        self.assertEqual(hook.last_receipt["excluded_count"], 2)
        self.assertEqual(hook.last_receipt["candidate_count"], 2)

    def test_untrusted_deeply_nested_json_and_many_markers_never_crash_or_stall(self):
        import time

        from hermes_switchyard import automatic
        from hermes_switchyard.automatic import _extract_marker_names, _live_session_loaded_skills

        nested_tool = '{"success": true, "content": ' + ("[" * 1200) + "0" + ("]" * 1200) + "}"
        nested_marker = "[Switchyard pre-loaded skill: " + ("[" * 1200) + "]"
        view_call = {"id": "call-nested", "type": "function", "function": {"name": "skill_view", "arguments": "{}"}}
        poisoned_history = [
            {"role": "tool", "content": nested_tool},
            {"role": "tool", "name": "skill_view", "content": nested_tool},
            {"role": "assistant", "content": "", "tool_calls": [view_call]},
            {"role": "tool", "tool_call_id": "call-nested", "content": nested_tool},
            {"role": "user", "content": nested_marker},
        ]
        with mock.patch.object(
            automatic, "_extract_tool_skill_view_name", wraps=automatic._extract_tool_skill_view_name
        ) as parse:
            self.assertEqual(_live_session_loaded_skills(poisoned_history), frozenset())
        # The named result and the nameless result answering the skill_view call both reach
        # the parser and fail open; the nameless result with no call id is never parsed.
        self.assertEqual(parse.call_count, 2)

        offered_log: list[list[str]] = []
        hook = self._hosted_hook(CANDIDATES, offered_log)
        res = hook(
            user_message="Diagnose an exiting Docker Compose container",
            session_id="s-nested",
            turn_id="t1",
            conversation_history=poisoned_history,
        )
        self.assertIn("metadata", res)
        self.assertEqual(len(offered_log), 1)

        # Thousands of pasted preload markers must scan in linear O(n) time.
        noisy = ("[Switchyard pre-loaded skill: \"fake-skill\"] " * 8000) + format_preloaded_skill(
            SKILL, BODIES[SKILL]
        )
        start = time.perf_counter()
        found = _extract_marker_names(noisy)
        self.assertLess(time.perf_counter() - start, 0.5)
        self.assertEqual(found, {SKILL})


if __name__ == "__main__":
    unittest.main()
