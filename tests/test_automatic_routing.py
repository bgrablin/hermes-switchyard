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
    AutomaticSkillRecommender,
    SkillAlreadyLoaded,
    build_pre_llm_call_hook,
    format_already_loaded_skill,
    format_preloaded_skill,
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


if __name__ == "__main__":
    unittest.main()
