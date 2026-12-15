"""Shared public-synthetic 250-skill fixture and field-bound synthetic transport (#302 / #303).

Every skill entry and task prompt is synthetic and self-contained. No network,
hosted Jev endpoint, real profile, or user data is used.
"""
from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from hermes_switchyard import predictive_skill_stager as pss
from hermes_switchyard.client import DecisionClient, EXPECTED_MODEL
from hermes_switchyard.routing import _SKILL_NONE

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    {
        "a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "for", "from", "how", "i",
        "in", "is", "it", "me", "my", "of", "on", "or", "that", "the", "this", "to", "use", "with",
        "you", "your", "why", "what", "when", "check", "whether", "while", "needs", "fixing",
    }
)

DOCKER_SHORTLIST_SKILLS: tuple[dict[str, str], ...] = (
    {
        "name": "docker-management",
        "description": "Manage Docker containers, images, services, and compose stacks cleanly",
    },
    {
        "name": "docker-networking",
        "description": "Inspect Docker bridge networks, ports, DNS resolution, and container iptables",
    },
    {
        "name": "docker-storage",
        "description": "Configure Docker volumes, bind mounts, and overlay storage drivers",
    },
    {
        "name": "docker-logs",
        "description": "Stream and filter Docker container stdout logs and rotation",
    },
    {
        "name": "docker-compose-override",
        "description": "Merge compose override YAML files for local overrides",
    },
    {
        "name": "docker-buildkit",
        "description": "Optimize multi-stage Dockerfile builds and BuildKit layer caches",
    },
    {
        "name": "docker-registry-auth",
        "description": "Authenticate Docker CLI pushes and pulls against container registries",
    },
    {
        "name": "docker-daemon-tuning",
        "description": "Tune dockerd daemon JSON options, ulimits, and runtime defaults",
    },
)

SPECIALIST_SKILLS: tuple[dict[str, str], ...] = (
    {
        "name": "uptime-ping",
        "description": "Monitor HTTP endpoint startup and healthcheck ping alerts",
    },
    {
        "name": "container-healthcheck",
        "description": "Diagnose container healthcheck timeouts, probes, and restart loops",
    },
    {
        "name": "registry-credentials",
        "description": "Configure OCI image registry pulls, tags, and mirror caches",
    },
    {
        "name": "himalaya",
        "description": "Read, search, and send email over IMAP and SMTP from the terminal",
    },
    {
        "name": "kubernetes-helm",
        "description": "Deploy Kubernetes Helm charts and cluster ingress manifests",
    },
    {
        "name": "postgres-queries",
        "description": "Write and tune PostgreSQL SQL queries for reporting and analytics",
    },
    {
        "name": "terraform-aws",
        "description": "Provision AWS VPC subnets, IAM roles, and S3 buckets with Terraform",
    },
)

AUDIT_CLUSTER_SKILLS: tuple[dict[str, str], ...] = (
    {
        "name": "hermes-switchyard-operations",
        "description": "Check Switchyard plugin status and troubleshoot its setup.",
    },
    *(
        {
            "name": f"hermes-plugin-{index:02d}",
            "description": "Review Hermes agent plugin capability and activity reports.",
        }
        for index in range(23)
    ),
    {
        "name": "switchyard-effectiveness-audit",
        "description": (
            "Audit Jev decisions, compaction gains, routing accuracy, latency, and "
            "intervention outcomes across profiles, configuration, workflows, and settings."
        ),
    },
)

FILLER_SKILLS: tuple[dict[str, str], ...] = tuple(
    {
        "name": f"synthetic-utility-{index:03d}",
        "description": f"Synthetic generic batch utility {index} for local archive indexing",
    }
    for index in range(210)
)

CATALOG_250: tuple[dict[str, str], ...] = (
    DOCKER_SHORTLIST_SKILLS
    + SPECIALIST_SKILLS
    + AUDIT_CLUSTER_SKILLS
    + FILLER_SKILLS
)
assert len(CATALOG_250) == 250


def _tokens(text: str) -> set[str]:
    return {
        tok
        for tok in _TOKEN_RE.findall(text.casefold())
        if tok not in _STOPWORDS and len(tok) > 1
    }


@dataclass(frozen=True)
class MultiTurn250Case:
    """One synthetic multi-turn 250-skill benchmark scenario."""

    case_id: str
    category: str
    prior_prompt: str
    staged_choice: str
    staged_fit: float
    staged_shortlist: tuple[str, ...]
    turn_prompt: str
    expected_skill: str | None
    expected_baseline_mode: str
    expected_baseline_reason: str
    expected_candidate_mode: str
    expected_candidate_reason: str
    expected_fallback_reason: str | None = None
    semantic_target: str | None = None
    force_no_fit: bool = False
    early_light_bypass: bool = True


MULTI_TURN_250_CASES: tuple[MultiTurn250Case, ...] = (
    MultiTurn250Case(
        case_id="steady_zero_rtt",
        category="steady",
        prior_prompt="Rebuild the docker compose stack",
        staged_choice="docker-management",
        staged_fit=0.92,
        staged_shortlist=tuple(item["name"] for item in DOCKER_SHORTLIST_SKILLS),
        turn_prompt="manage docker compose services images and stacks",
        expected_skill="docker-management",
        expected_baseline_mode="zero_rtt",
        expected_baseline_reason="zero_rtt_hit",
        expected_candidate_mode="zero_rtt",
        expected_candidate_reason="zero_rtt_hit",
    ),
    MultiTurn250Case(
        case_id="steady_shortlist",
        category="steady",
        prior_prompt="Rebuild the docker compose stack",
        staged_choice="docker-daemon-tuning",
        staged_fit=0.55,
        staged_shortlist=tuple(item["name"] for item in DOCKER_SHORTLIST_SKILLS),
        turn_prompt="tune dockerd daemon runtime defaults",
        expected_skill="docker-daemon-tuning",
        expected_baseline_mode="shortlist",
        expected_baseline_reason="shortlist_hit",
        expected_candidate_mode="shortlist",
        expected_candidate_reason="shortlist_hit",
    ),
    MultiTurn250Case(
        case_id="soft_pivot_adjacent_specialist",
        category="soft_pivot",
        prior_prompt="Rebuild the docker compose stack",
        staged_choice="docker-management",
        staged_fit=0.60,
        staged_shortlist=tuple(item["name"] for item in DOCKER_SHORTLIST_SKILLS),
        turn_prompt="check docker container healthcheck timeouts and alerts",
        expected_skill="container-healthcheck",
        expected_baseline_mode="fallback",
        expected_baseline_reason="pivot_fallback",
        expected_candidate_mode="shortlist",
        expected_candidate_reason="hybrid_shortlist_hit",
        expected_fallback_reason="outside_outscored",
    ),
    MultiTurn250Case(
        case_id="soft_pivot_staged_winner",
        category="soft_pivot",
        prior_prompt="Rebuild the docker compose stack",
        staged_choice="docker-management",
        staged_fit=0.60,
        staged_shortlist=tuple(item["name"] for item in DOCKER_SHORTLIST_SKILLS),
        turn_prompt="check why compose startup ping alerts break images",
        expected_skill="docker-management",
        expected_baseline_mode="fallback",
        expected_baseline_reason="pivot_fallback",
        expected_candidate_mode="shortlist",
        expected_candidate_reason="hybrid_shortlist_hit",
        expected_fallback_reason="outside_outscored",
        semantic_target="docker-management",
    ),
    MultiTurn250Case(
        case_id="soft_pivot_unmet_need_retry",
        category="soft_pivot",
        prior_prompt="Rebuild the docker compose stack",
        staged_choice="docker-management",
        staged_fit=0.60,
        staged_shortlist=tuple(item["name"] for item in DOCKER_SHORTLIST_SKILLS),
        turn_prompt="check why compose startup ping alerts fail for relational ledger tables",
        expected_skill="postgres-queries",
        expected_baseline_mode="fallback",
        expected_baseline_reason="pivot_fallback",
        expected_candidate_mode="fallback",
        expected_candidate_reason="shortlist_miss_fallback",
        expected_fallback_reason="outside_outscored",
        semantic_target="postgres-queries",
    ),
    MultiTurn250Case(
        case_id="hard_pivot_no_inside_match",
        category="hard_pivot",
        prior_prompt="Rebuild the docker compose stack",
        staged_choice="docker-management",
        staged_fit=0.92,
        staged_shortlist=tuple(item["name"] for item in DOCKER_SHORTLIST_SKILLS),
        turn_prompt="Write PostgreSQL SQL queries for monthly revenue analytics",
        expected_skill="postgres-queries",
        expected_baseline_mode="fallback",
        expected_baseline_reason="pivot_fallback",
        expected_candidate_mode="fallback",
        expected_candidate_reason="pivot_fallback",
        expected_fallback_reason="no_inside_match",
    ),
    MultiTurn250Case(
        case_id="hard_pivot_overwhelming_lead",
        category="hard_pivot",
        prior_prompt="Rebuild the docker compose stack",
        staged_choice="docker-management",
        staged_fit=0.92,
        staged_shortlist=tuple(item["name"] for item in DOCKER_SHORTLIST_SKILLS),
        turn_prompt="Deploy Kubernetes Helm charts and cluster ingress manifests for compose",
        expected_skill="kubernetes-helm",
        expected_baseline_mode="fallback",
        expected_baseline_reason="pivot_fallback",
        expected_candidate_mode="fallback",
        expected_candidate_reason="pivot_fallback",
        expected_fallback_reason="outside_outscored",
    ),
    MultiTurn250Case(
        case_id="near_miss_dense_rank25_fail_closed",
        category="near_miss",
        prior_prompt="Rebuild the docker compose stack",
        staged_choice="docker-management",
        staged_fit=0.60,
        staged_shortlist=tuple(item["name"] for item in DOCKER_SHORTLIST_SKILLS),
        turn_prompt="Check Switchyard plugin status and activity for docker containers compose",
        expected_skill="switchyard-effectiveness-audit",
        expected_baseline_mode="fallback",
        expected_baseline_reason="pivot_fallback",
        expected_candidate_mode="fallback",
        expected_candidate_reason="pivot_fallback",
        expected_fallback_reason="outside_outscored",
        semantic_target="switchyard-effectiveness-audit",
    ),
    MultiTurn250Case(
        case_id="vocab_mismatch_soft_pivot",
        category="vocabulary_mismatch",
        prior_prompt="Rebuild the docker compose stack",
        staged_choice="docker-management",
        staged_fit=0.60,
        staged_shortlist=tuple(item["name"] for item in DOCKER_SHORTLIST_SKILLS),
        turn_prompt="read imap smtp email inside docker container",
        expected_skill="himalaya",
        expected_baseline_mode="fallback",
        expected_baseline_reason="pivot_fallback",
        expected_candidate_mode="shortlist",
        expected_candidate_reason="hybrid_shortlist_hit",
        expected_fallback_reason="outside_outscored",
    ),
    MultiTurn250Case(
        case_id="no_fit_no_shortlist_tokens",
        category="no_fit",
        prior_prompt="Rebuild the docker compose stack",
        staged_choice="docker-management",
        staged_fit=0.60,
        staged_shortlist=tuple(item["name"] for item in DOCKER_SHORTLIST_SKILLS),
        turn_prompt="xylophone orchestration topology verification",
        expected_skill=None,
        expected_baseline_mode="fallback",
        expected_baseline_reason="pivot_fallback",
        expected_candidate_mode="fallback",
        expected_candidate_reason="pivot_fallback",
        expected_fallback_reason="no_shortlist_tokens",
        force_no_fit=True,
    ),
    MultiTurn250Case(
        case_id="no_fit_soft_distractor",
        category="no_fit",
        prior_prompt="Rebuild the docker compose stack",
        staged_choice="docker-management",
        staged_fit=0.60,
        staged_shortlist=tuple(item["name"] for item in DOCKER_SHORTLIST_SKILLS),
        turn_prompt="check why compose startup ping endpoint alerts fire",
        expected_skill=None,
        expected_baseline_mode="fallback",
        expected_baseline_reason="pivot_fallback",
        expected_candidate_mode="shortlist",
        expected_candidate_reason="hybrid_shortlist_hit",
        expected_fallback_reason="outside_outscored",
        force_no_fit=True,
    ),
    MultiTurn250Case(
        case_id="no_fit_tokenless_bypass",
        category="no_fit",
        prior_prompt="Rebuild the docker compose stack",
        staged_choice="docker-management",
        staged_fit=0.92,
        staged_shortlist=tuple(item["name"] for item in DOCKER_SHORTLIST_SKILLS),
        turn_prompt="---",
        expected_skill=None,
        expected_baseline_mode="fallback",
        expected_baseline_reason="pivot_fallback",
        expected_candidate_mode="fallback",
        expected_candidate_reason="pivot_fallback",
        expected_fallback_reason="bypass_or_empty",
        force_no_fit=True,
        early_light_bypass=False,
    ),
    MultiTurn250Case(
        case_id="no_fit_light_turn_bypass",
        category="no_fit",
        prior_prompt="Rebuild the docker compose stack",
        staged_choice="docker-management",
        staged_fit=0.92,
        staged_shortlist=tuple(item["name"] for item in DOCKER_SHORTLIST_SKILLS),
        turn_prompt="thanks",
        expected_skill=None,
        expected_baseline_mode="early_bypass",
        expected_baseline_reason="trivial_turn",
        expected_candidate_mode="early_bypass",
        expected_candidate_reason="trivial_turn",
        expected_fallback_reason=None,
        force_no_fit=True,
    ),
)


class ScriptedStagerJev:
    """Deterministic off-path stager stub producing explicit staged shortlists."""

    def __init__(self, *, choice: str, fit: float, domain: float = 0.9) -> None:
        self.choice = choice
        self.fit = fit
        self.domain = domain
        self.calls: list[tuple[dict[str, Any], dict[str, Any]]] = []

    def factory(self) -> "ScriptedStagerJev":
        return self

    def decide(
        self,
        state: dict[str, Any],
        questions: dict[str, Any],
        *,
        public_or_sanitized_data_ack: bool = True,
    ) -> dict[str, Any]:
        del public_or_sanitized_data_ack
        self.calls.append((state, questions))
        answers: dict[str, Any] = {}
        for qid in questions:
            if qid == "next_skill":
                answers[qid] = {"choice": self.choice, "confidence": 0.95, "probabilities": {}}
            elif qid == "next_fit":
                answers[qid] = {"noul": self.fit}
            elif qid.startswith("domain_"):
                answers[qid] = {"noul": self.domain}
            else:
                answers[qid] = {"noul": 0.0}
        return {"answers": answers}

    def close(self) -> None:
        return None


class FieldBoundRoutingTransport:
    """Field-bound synthetic Jev transport reading only transmitted request fields.

    Every candidate's score is computed strictly from the fields present on the
    wire (criteria / ``state.skills`` descriptions when sent, or bare skill name
    otherwise), never peeking at local catalog metadata that did not cross the
    wire.
    """

    def __init__(
        self,
        *,
        semantic_target: str | None = None,
        force_no_fit: bool = False,
        alias_bonus: Mapping[str, float] | None = None,
    ) -> None:
        self.semantic_target = semantic_target
        self.force_no_fit = force_no_fit
        self.alias_bonus = dict(alias_bonus or {})
        self.calls: list[dict[str, Any]] = []

    def _offered_text(
        self,
        name: str,
        criterion: str,
        state_rows: Mapping[str, Mapping[str, Any]],
    ) -> str:
        row = state_rows.get(name) or {}
        parts = [name]
        if isinstance(criterion, str) and criterion and criterion != name:
            parts.append(criterion)
        for field in ("description", "excerpt"):
            value = row.get(field)
            if isinstance(value, str) and value and value != name and value != criterion:
                parts.append(value)
        return " ".join(parts)

    def _score_candidate(self, task_tokens: set[str], name: str, visible_text: str) -> float:
        if self.force_no_fit:
            return 0.05
        if self.semantic_target is not None and name == self.semantic_target:
            return 0.95
        cand_tokens = _tokens(visible_text)
        if not task_tokens or not cand_tokens:
            return 0.0
        overlap = task_tokens & cand_tokens
        if not overlap:
            return float(self.alias_bonus.get(name, 0.0))
        coverage = 0.65 * (len(overlap) / len(task_tokens)) + 0.35 * (len(overlap) / len(cand_tokens))
        return min(0.92, coverage + float(self.alias_bonus.get(name, 0.0)))

    def __call__(self, payload: dict[str, Any]) -> dict[str, Any]:
        state = payload.get("state") or {}
        questions = payload.get("questions") or {}
        task_text = state.get("task") or ""
        task_tokens = _tokens(task_text)
        state_rows = {
            row["name"]: row
            for row in (state.get("skills") or ())
            if isinstance(row, Mapping) and isinstance(row.get("name"), str)
        }
        choice_key = next(key for key, spec in questions.items() if spec.get("type") == "choice")
        criteria = questions[choice_key]["criteria"]
        offered_names = tuple(name for name in criteria if name != _SKILL_NONE)
        has_snippet_text = any(
            (isinstance(criteria[name], str) and criteria[name] != name)
            or bool((state_rows.get(name) or {}).get("description"))
            for name in offered_names
        )
        self.calls.append(
            {
                "choice_key": choice_key,
                "offered_count": len(offered_names),
                "offered_names": set(offered_names),
                "has_snippet_text": has_snippet_text,
                "stage": state.get("stage", 1),
            }
        )

        scores: dict[str, float] = {}
        for name in criteria:
            if name == _SKILL_NONE:
                scores[name] = 0.05 if (self.force_no_fit or self.semantic_target is not None) else 0.16
            else:
                visible = self._offered_text(name, criteria[name], state_rows)
                scores[name] = self._score_candidate(task_tokens, name, visible)
        if self.force_no_fit:
            scores[_SKILL_NONE] = 0.90
        elif self.semantic_target is not None and self.semantic_target not in criteria:
            scores[_SKILL_NONE] = 0.85

        peak = max(scores.values())
        temp = 30.0
        weights = {name: math.exp((val - peak) * temp) for name, val in scores.items()}
        total = sum(weights.values())
        probs = {name: weight / total for name, weight in weights.items()}
        winner = max(probs, key=lambda key: probs[key])

        best_candidate = max((scores[name] for name in offered_names), default=0.0)
        needs_val = 0.35 if self.force_no_fit else (
            0.94 if (self.semantic_target is not None or best_candidate >= 0.25) else 0.35
        )
        answers: dict[str, Any] = {
            choice_key: {
                "choice": winner,
                "confidence": probs[winner],
                "probabilities": probs,
            }
        }
        for qid, spec in questions.items():
            if spec.get("type") != "noul":
                continue
            if qid == "needs_skill":
                answers[qid] = {"noul": needs_val}
            elif qid.startswith("fit_"):
                idx = int(qid.split("_", 1)[1])
                row_name = (state.get("skills") or [])[idx]["name"]
                answers[qid] = {"noul": 0.92 if row_name == winner else 0.1}
            else:
                answers[qid] = {"noul": needs_val}
        return {
            "model": EXPECTED_MODEL,
            "answers": answers,
            "latency_ms": 15.0 if len(offered_names) <= pss.MAX_HYBRID_SHORTLIST else 90.0,
            "usage": {"total_tokens": 50 if len(offered_names) <= pss.MAX_HYBRID_SHORTLIST else 320, "cost": 0.00001},
        }


def make_client_factory(transport: Any):
    def factory() -> DecisionClient:
        return DecisionClient(api_key="fixture-key", transport=transport)

    return factory


def summarize_comparison(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Summarize deterministic synthetic baseline-vs-candidate metrics."""
    items = list(rows)
    positives = [row for row in items if row["expected_skill"] is not None]
    controls = [row for row in items if row["expected_skill"] is None]
    return {
        "cases": len(items),
        "routing_requests": sum(row["routing_requests"] for row in items),
        "offered_slots": sum(row.get("offered_slots", 0) for row in items),
        "full_catalog_scans": sum(1 for row in items if row["full_catalog_scan"]),
        "pivot_fallbacks": sum(1 for row in items if row["staging_reason"] == "pivot_fallback"),
        "hybrid_shortlist_hits": sum(1 for row in items if row["staging_reason"] == "hybrid_shortlist_hit"),
        "shortlist_miss_fallbacks": sum(1 for row in items if row["staging_reason"] == "shortlist_miss_fallback"),
        "recall_hits": sum(1 for row in positives if row["selected"] == row["expected_skill"]),
        "recall_total": len(positives),
        "false_positives": sum(1 for row in controls if row["selected"] is not None),
        "controls_total": len(controls),
        "synthetic_cpu_ms": round(sum(row["synthetic_cpu_ms"] for row in items), 3),
    }
