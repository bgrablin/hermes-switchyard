"""Measure automatic routing on the public full-catalog examples from issue #224."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import benchmark
from collect_switchyard import _reset_runtime_secret_scope, _runtime_key
from evaluation.two_stage.benchmark import FieldBoundOracle
from hermes_switchyard.automatic import AutomaticSkillRecommender
from hermes_switchyard.client import DecisionClient
from hermes_switchyard.two_stage_routing import TwoStageConfig

FIXTURES = Path(__file__).with_name("full_catalog_cases.json")


class LiveClient(DecisionClient):
    def _take_retry(self, reason):
        # Each frozen case gets at most one HTTP attempt, including on failure.
        return False


class ObserveOffer:
    def __init__(self, client):
        self.client = client
        self.names = None

    def decide(self, state, questions, **kwargs):
        if self.names is not None:
            raise RuntimeError("unexpected second ballot")
        self.names = set(questions["skill"]["criteria"])
        return self.client.decide(state, questions, **kwargs)


def measure(case, catalog, client):
    observed = ObserveOffer(client)
    router = AutomaticSkillRecommender(
        configured_candidates=[{"name": name} for name in catalog],
        routing_mode="hosted_sanitized", hosted_mode="always",
        two_stage=TwoStageConfig(parallel_requests=1), client_factory=lambda: observed,
    )
    result = router.recommend(case["task"])
    receipt = router.last_receipt
    expected = case["expected"]
    offered = observed.names or set()
    full = offered == set(catalog)
    status = result["routing_status"]
    if status not in {"hosted_selection", "hosted_abstention"}:
        outcome = "unmeasured"
    elif expected is None:
        outcome = "correct_abstention" if result["selected"] is None else "false_selection"
    elif expected not in offered:
        outcome = "candidate_omitted"
    elif result["selected"] is None:
        outcome = "hosted_abstention"
    else:
        outcome = "correct_selection" if result["selected"] == expected else "wrong_selection"
    return {
        "id": case["id"], "expected": expected, "selected": result["selected"],
        "outcome": outcome, "routing_status": status, "full_catalog": full,
        "offered_count": len(offered), "expected_offered": expected in offered if expected else None,
        "shortlist_policy": receipt["shortlist_policy"], "hosted_gate": receipt.get("hosted_gate"),
        "model": receipt["jev_model"], "usage": receipt["total_usage"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--public-synthetic-ack", action="store_true")
    parser.add_argument("--max-requests", type=int)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    raw = FIXTURES.read_bytes()
    book = json.loads(raw)
    cases, catalog = book["cases"], book["catalog"]
    if len(cases) != 4 or len(catalog) != 72 or len(set(catalog)) != 72:
        parser.error("expected four frozen cases and 72 distinct skills")
    if args.live and (not args.public_synthetic_ack or args.max_requests != len(cases)):
        parser.error("live collection requires --public-synthetic-ack --max-requests 4")

    # Resolve the provider through the active Hermes profile before isolating receipt storage.
    client = LiveClient(api_key=_runtime_key()) if args.live else FieldBoundOracle({})
    try:
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"HERMES_HOME": home}):
            rows = []
            for case in cases:
                if args.live:
                    with client.request_budget(1):
                        rows.append(measure(case, catalog, client))
                else:
                    rows.append(measure(case, catalog, client))
    finally:
        if args.live:
            client.close()
            _reset_runtime_secret_scope()

    report = {"mode": "live" if args.live else "simulated", "catalog_size": len(catalog),
              "fixture_sha256": hashlib.sha256(raw).hexdigest(),
              "collector_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              "plugin_source_hash": benchmark.source_hashes(FIXTURES.parents[2])["plugin"], "rows": rows}
    output = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(output, encoding="utf-8")
    else:
        print(output, end="")
    return int(any(not row["full_catalog"] or row["outcome"] == "unmeasured" for row in rows))


if __name__ == "__main__":
    raise SystemExit(main())
