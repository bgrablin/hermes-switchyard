"""Integration tests for the issue #94 wiring patch (automatic.py hook path).

Synthetic DecisionClient transports only. No network or private text.
"""
from __future__ import annotations

import json
import threading
import unittest
from pathlib import Path
from unittest import mock

from ruamel.yaml import YAML

from hermes_switchyard import egress_redaction, receipt_history, receipt_state
from hermes_switchyard.automatic import AutomaticSkillRecommender, build_pre_llm_call_hook
from test_support import HermesHomeTestCase
from hermes_switchyard.client import EXPECTED_MODEL, DecisionClient
from hermes_switchyard.two_stage_routing import (
    HOSTED_DETAIL_DESCRIPTIONS,
    SHORTLIST_POLICY_TWO_STAGE,
    TwoStageConfig,
)

NONE = "__jev_none_of_these__"
MARKER = "SYNTHETIC_CANDIDATE_DESCRIPTION_MARKER"


def catalog():
    rows = [{"name": f"filler-skill-{i:03d}", "description": f"{MARKER} filler {i}"} for i in range(403)]
    rows[350] = {"name": "songsee", "description": f"{MARKER} audio spectrogram"}
    return rows


class Transport:
    def __init__(self, target="songsee"):
        self.target = target
        self.payloads = []
        self.lock = threading.Lock()

    def __call__(self, payload):
        with self.lock:
            self.payloads.append(json.loads(json.dumps(payload)))
        answers = {}
        for name, question in payload["questions"].items():
            if question["type"] == "noul":
                answers[name] = {"noul": 0.95}
                continue
            keys = list(question["criteria"])
            pick = self.target if self.target in keys else NONE
            rest = [key for key in keys if key != pick]
            probabilities = {key: 0.02 / len(rest) for key in rest} if rest else {}
            probabilities[pick] = 0.98 if rest else 1.0
            answers[name] = {"choice": pick, "probabilities": probabilities, "confidence": 0.98}
        return {"model": EXPECTED_MODEL, "answers": answers, "usage": {}, "latency_ms": 5.0}


def hook(transport, *, two_stage=None, environ=None):
    return build_pre_llm_call_hook(
        enabled=True,
        configured_candidates=catalog(),
        routing_mode="hosted_sanitized",
        hosted_mode="always",
        client_factory=lambda: DecisionClient(api_key="test-key", transport=transport),
        consumer_mode="load",
        skill_loader=lambda name, task_id=None: f"SYNTHETIC SKILL BODY {name}",
        cache_seconds=0.0,
        two_stage=two_stage,
        environ=environ if environ is not None else {},
    )


class TwoStageWiringTests(HermesHomeTestCase):
    def test_noninteractive_platform_skips_with_zero_requests(self):
        transport = Transport()
        callback = hook(transport, two_stage=TwoStageConfig())
        for platform in ("api_server", "cron"):
            response = callback(user_message="Render a mel spectrogram", platform=platform)
            self.assertNotIn("context", response)
            self.assertEqual(response["metadata"]["skill_recommendation"]["status"], "platform_skipped")
        self.assertEqual(transport.payloads, [])
        self.assertEqual(callback.last_receipt["hosted_skip_reason"], "noninteractive_platform")

    def test_platform_skip_records_history_and_replays_one_turn(self):
        transport = Transport()
        callback = hook(transport, two_stage=TwoStageConfig())
        kwargs = {
            "user_message": "A synthetic machine-generated poll",
            "platform": "cron",
            "session_id": "synthetic-session",
            "turn_id": "synthetic-turn",
        }
        first = callback(**kwargs)
        records = receipt_history.read_history(session_id="synthetic-session")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["turn_id"], "synthetic-turn")
        self.assertEqual(records[0]["receipt"]["hosted_skip_reason"], "noninteractive_platform")
        with mock.patch.object(receipt_history, "record_turn_receipt", side_effect=AssertionError("replayed turn")):
            self.assertEqual(callback(**kwargs), first)
        self.assertEqual(len(receipt_history.read_history(session_id="synthetic-session")), 1)
        self.assertEqual(transport.payloads, [])

    def test_platform_skip_reports_persistence_failure(self):
        callback = hook(Transport(), two_stage=TwoStageConfig())
        with mock.patch.object(receipt_state, "store_latest_receipt", return_value=False):
            result = callback(
                user_message="A synthetic machine-generated poll", platform="cron",
                session_id="synthetic-session", turn_id="failed-save",
            )
        self.assertIs(result["metadata"].get("receipt_persist_failed"), True)
        self.assertIs(callback.last_metadata.get("receipt_persist_failed"), True)
        self.assertIs(callback.last_routing_metadata.get("receipt_persist_failed"), True)
        self.assertEqual(len(receipt_history.read_history(session_id="synthetic-session")), 1)

    def test_kanban_worker_skips_and_platform_override_routes(self):
        transport = Transport()
        callback = hook(transport, two_stage=TwoStageConfig(), environ={"HERMES_KANBAN_TASK": "t_1"})
        callback(user_message="Render a mel spectrogram", platform="cli")
        self.assertEqual(transport.payloads, [])
        forced = hook(
            transport,
            two_stage=TwoStageConfig.from_mapping({"automatic_skill_platforms": "all"}),
            environ={"HERMES_KANBAN_TASK": "t_1"},
        )
        response = forced(user_message="Render a mel spectrogram", platform="api_server")
        self.assertEqual(response["metadata"]["skill_recommendation"]["selected"], "songsee")
        self.assertGreater(len(transport.payloads), 0)

    def test_full_catalog_turn_uses_two_stage_names_only_when_configured(self):
        # No lexical overlap: the #20 prefilter keeps the full catalog.
        transport = Transport()
        callback = hook(transport, two_stage=TwoStageConfig(hosted_detail="names"))
        response = callback(user_message="Picture how this recording sounds", platform="cli")
        self.assertEqual(response["metadata"]["skill_recommendation"]["status"], "loaded")
        self.assertEqual(response["metadata"]["skill_recommendation"]["source"], "jev")
        self.assertNotIn(MARKER, json.dumps(transport.payloads))
        self.assertEqual(callback.last_receipt["shortlist_policy"], SHORTLIST_POLICY_TWO_STAGE)
        self.assertEqual(callback.last_receipt["request_count"], len(transport.payloads))
        self.assertTrue(any(p["state"].get("stage") == 2 for p in transport.payloads))

    def test_prefilter_shortlist_then_single_two_stage_request(self):
        transport = Transport()
        callback = hook(transport, two_stage=TwoStageConfig(hosted_detail="names"))
        response = callback(user_message="Render a mel spectrogram", platform="cli")
        self.assertEqual(response["metadata"]["skill_recommendation"]["status"], "loaded")
        self.assertEqual(len(transport.payloads), 1)
        self.assertEqual(callback.last_receipt["shortlist_policy"], "local_prefilter_shortlist")
        self.assertNotIn(MARKER, json.dumps(transport.payloads))

    def test_descriptions_opt_in_reaches_stage2_only(self):
        transport = Transport()
        callback = hook(transport, two_stage=TwoStageConfig(hosted_detail=HOSTED_DETAIL_DESCRIPTIONS))
        callback(user_message="Picture how this recording sounds", platform="cli")
        stage1 = [p for p in transport.payloads if p["state"].get("stage") != 2]
        stage2 = [p for p in transport.payloads if p["state"].get("stage") == 2]
        self.assertNotIn(MARKER, json.dumps(stage1))
        self.assertIn(MARKER, json.dumps(stage2))

    def test_disabled_two_stage_keeps_legacy_fan_out(self):
        for two_stage in (None, TwoStageConfig(enabled=False)):
            transport = Transport()
            callback = hook(transport, two_stage=two_stage)
            callback(user_message="Picture how this recording sounds", platform="cli")
            self.assertGreater(len(transport.payloads), 0)
            self.assertTrue(all(p["state"].get("stage") != 2 for p in transport.payloads))
            self.assertNotEqual(callback.last_receipt["shortlist_policy"], SHORTLIST_POLICY_TWO_STAGE)
            self.assertNotIn(MARKER, json.dumps(transport.payloads))

    def test_register_reads_two_stage_config_keys(self):
        from hermes_switchyard import two_stage_routing

        self.assertIn("automatic_skill_platforms", two_stage_routing.TWO_STAGE_CONFIG_KEYS)
        self.assertIn("automatic_skill_hosted_detail", two_stage_routing.TWO_STAGE_CONFIG_KEYS)
        parsed = TwoStageConfig.from_mapping({key: None for key in two_stage_routing.TWO_STAGE_CONFIG_KEYS})
        self.assertEqual(parsed, TwoStageConfig())

    def test_manifest_exposes_every_runtime_two_stage_setting(self):
        from hermes_switchyard.two_stage_routing import TWO_STAGE_CONFIG_KEYS

        yaml = YAML(typ="safe", pure=True)
        yaml.version = (1, 1)
        manifest = yaml.load((Path(__file__).resolve().parents[1] / "plugin.yaml").read_text(encoding="utf-8"))
        schema = manifest["config_schema"]
        expected_types = {
            "automatic_skill_two_stage": "bool",
            "automatic_skill_platforms": "list",
            "automatic_skill_hosted_detail": "str",
            "automatic_skill_recheck_top_k": "int",
            "automatic_skill_early_stop": "bool",
            "automatic_skill_early_stop_threshold": "float",
            "automatic_skill_stage1_min_probability": "float",
            "automatic_skill_parallel_requests": "int",
            "automatic_skill_stage1_single_round": "bool",
            "automatic_skill_max_preloaded_skills": "int",
            "automatic_skill_single_pass": "bool",
        }
        self.assertEqual(set(TWO_STAGE_CONFIG_KEYS), set(expected_types))
        for key, expected_type in expected_types.items():
            with self.subTest(key=key):
                self.assertIn(key, schema)
                self.assertEqual(schema[key]["type"], expected_type)
        defaults = {key: schema[key]["default"] for key in TWO_STAGE_CONFIG_KEYS}
        self.assertEqual(TwoStageConfig.from_mapping(defaults), TwoStageConfig())


SINGLE_PASS_TASK = "Diagnose a Docker container restart loop"


def single_pass_catalog(overlapping):
    """249 skills; ``overlapping`` container helpers share task words, fillers share none."""
    rows = [{"name": f"filler-skill-{i:03d}", "description": f"{MARKER} filler {i}"} for i in range(249)]
    for i in range(overlapping):
        rows[100 + i] = {"name": f"container-tool-{i:02d}", "description": f"{MARKER} Docker container helper {i}"}
    rows[200] = {"name": "docker-management", "description": f"{MARKER} Diagnose Docker container restart loops"}
    return rows


class SinglePassTests(HermesHomeTestCase):
    """Opt-in automatic_skill_single_pass on a catalog that fits one stage-1 request."""

    def setUp(self):
        super().setUp()
        egress_redaction._reset_for_tests(lambda text: text.replace("hunter2", "[REDACTED]"), loaded=True)
        self.addCleanup(egress_redaction._reset_for_tests)

    def recommend(self, rows, *, restrict_to=None, **config):
        transport = Transport(target="docker-management")
        recommender = AutomaticSkillRecommender(
            configured_candidates=rows,
            routing_mode="hosted_sanitized",
            hosted_mode="always",
            client_factory=lambda: DecisionClient(api_key="test-key", transport=transport),
            two_stage=TwoStageConfig(**{"single_pass": True, **config}),
            adoption_capable=True,
            cache_seconds=0.0,
        )
        result = recommender.recommend(SINGLE_PASS_TASK, restrict_to=restrict_to)
        return result, recommender.last_receipt, transport.payloads

    def test_clean_local_cut_routes_249_skills_in_one_request(self):
        rows = single_pass_catalog(20)
        rows[105] = {"name": "container-tool-05", "description": "Docker container helper; rotate the hunter2 fixture value"}
        result, receipt, payloads = self.recommend(rows)
        self.assertEqual(result["selected"], "docker-management")
        self.assertEqual(len(payloads), 1)
        # 21 overlapping skills plus the none option; the zero-overlap tail is cut.
        self.assertEqual(len(payloads[0]["questions"]["skill_chunk_0"]["criteria"]), 22)
        self.assertNotIn("skills", payloads[0]["state"])
        blob = json.dumps(payloads)
        self.assertIn(MARKER, blob)
        self.assertNotIn("hunter2", blob)
        self.assertIn("[REDACTED]", blob)
        self.assertEqual(
            (receipt["shortlist_policy"], receipt["offered_count"], receipt["excluded_count"], receipt["request_count"]),
            ("local_prefilter_shortlist", 21, 228, 1),
        )
        self.assertNotIn(MARKER, json.dumps(receipt))

    def test_sparse_or_flat_local_signal_keeps_the_full_catalog(self):
        # 4 overlapping skills: padding to the 16-skill floor would split the zero-overlap tie.
        # 41 overlapping skills: every cut from 16 to 24 falls inside a near tie.
        for overlapping in (3, 40):
            with self.subTest(overlapping=overlapping):
                result, receipt, payloads = self.recommend(single_pass_catalog(overlapping))
                self.assertEqual(result["selected"], "docker-management")
                self.assertEqual(len(payloads), 2)
                self.assertEqual(len(payloads[0]["questions"]["skill_chunk_0"]["criteria"]), 250)
                self.assertNotIn(MARKER, json.dumps(payloads[0]))
                self.assertEqual(
                    (receipt["shortlist_policy"], receipt["offered_count"], receipt["excluded_count"]),
                    (SHORTLIST_POLICY_TWO_STAGE, 249, 0),
                )

    def test_staged_pool_completes_in_one_request_instead_of_two(self):
        staged = ["docker-management"] + [f"container-tool-{i:02d}" for i in range(7)]
        for single_pass, requests in ((True, 1), (False, 2)):
            with self.subTest(single_pass=single_pass):
                result, receipt, payloads = self.recommend(
                    single_pass_catalog(20), restrict_to=staged, single_pass=single_pass
                )
                self.assertEqual(result["selected"], "docker-management")
                self.assertEqual((len(payloads), receipt["request_count"]), (requests, requests))
                self.assertIs(MARKER in json.dumps(payloads[0]), single_pass)

    def test_names_detail_never_sends_descriptions(self):
        result, receipt, payloads = self.recommend(single_pass_catalog(20), hosted_detail="names")
        self.assertEqual(result["selected"], "docker-management")
        self.assertEqual(len(payloads), 1)
        self.assertEqual(len(payloads[0]["questions"]["skill"]["criteria"]), 249)
        self.assertNotIn(MARKER, json.dumps(payloads))
        self.assertEqual(receipt["offered_count"], 249)


if __name__ == "__main__":
    unittest.main()
