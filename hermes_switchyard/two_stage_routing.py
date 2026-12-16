"""Two-stage automatic skill routing planner (issue #94).

This module is a pure planner plus a bounded executor. It does not register a
hook, read Hermes configuration, or load a skill. ``automatic.py`` owns wiring.

Stage 1 sends exact candidate names only, in bounded partitions. Partition 0
also asks the ``needs_skill`` Noul. When that score is below the early-stop
threshold, routing stops after one request. Otherwise the remaining partitions
run in parallel inside the aggregate operation deadline.

Stage 2 re-checks the global top K stage-1 candidates in one request. The
``hosted_detail`` level decides what crosses the hosted boundary in stage 2:

- ``names`` (default): exact names only. The data boundary does not change.
- ``descriptions``: bounded local descriptions for the top K only.
- ``excerpt``: descriptions plus a bounded SKILL.md excerpt for the top K only.
- ``compact_descriptions``: stage 1 itself carries one bounded single-line
  snippet per skill as its Choice criterion, sent once. A catalog that fits
  one partition needs one request and no stage 2.

With opt-in ``single_pass`` (``automatic_skill_single_pass``), ``descriptions``
detail, and single-skill selection, a pool of at most
``MAX_SINGLE_PASS_SKILLS`` skills is planned as one ``compact_descriptions``
request instead of a names-only stage 1 plus a stage-2 recheck. Without a
Hermes redactor the usual two-stage plan runs. A hybrid staging pool can
reserve a second request to confirm one locally corroborated winner.

Detail text is opt-in. Each detail field is scanned locally with the same
restricted-pattern scan that gates task text. A field that fails the scan is
withheld and only the exact name is sent. Compact snippets also pass the
Hermes egress redactor one by one; without it no snippet is sent. Task text,
conversation history, and full skill bodies never enter this module's hosted
payloads beyond the caller-authorized ``task`` string.

With opt-in ``max_preloaded_skills=2``, stage 2 also asks one Noul fit
question per finalist and may return one extra finalist that meets the
needs-skill threshold.

The platform gate skips non-interactive turns (API server, cron, batch,
webhook, Kanban worker) by default. ``automatic_skill_platforms`` overrides it.
"""
from __future__ import annotations

import contextvars
import json
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from typing import Any

from . import egress_redaction
from .client import (
    MAX_DECISION_REQUESTS,
    MAX_REQUEST_BYTES,
    DeadlineExceeded,
    PartialAccountingError,
    operation_deadline_scope,
    operation_remaining_deadline,
    request_budget_scope,
)
from .routing import (
    DEFAULT_SKILL_CHOICE_CONFIDENCE_THRESHOLD,
    DEFAULT_SKILL_NEEDS_THRESHOLD,
    DEFAULT_SKILL_WINNING_PROBABILITY_THRESHOLD,
    _SKILL_NONE,
    _add_loaded_skill_context,
    _aggregate_metadata,
    _bounded_number,
    _choice_metrics,
    _criteria,
    _decision_metadata,
    _CHOICE_MAX_OPTIONS,
    _PARTITION_CRITERIA_BYTES,
    _SKILL_PARTITION_SIZE,
    _request_size,
    _select_skill_small,
    _skill_direct_request_fits,
    _skill_request_parts,
)

# Platform policy -----------------------------------------------------------

PLATFORM_POLICY_INTERACTIVE = "interactive"
PLATFORM_POLICY_ALL = "all"
# Machine-generated turns that never ask for a skill. Kanban workers carry a
# normal platform key, so the caller reports them through ``kanban_worker``.
NONINTERACTIVE_PLATFORMS = frozenset({"api_server", "batch", "cron", "kanban", "webhook"})
PLATFORM_REASON_ALLOWED = "platform_allowed"
PLATFORM_REASON_NONINTERACTIVE = "noninteractive_platform"
PLATFORM_REASON_NOT_LISTED = "platform_not_listed"
PLATFORM_REASON_KANBAN_WORKER = "kanban_worker"
_UNKNOWN_PLATFORM = "unknown"
MAX_PLATFORM_NAME_CHARS = 64

# Stage-2 detail --------------------------------------------------------------

HOSTED_DETAIL_NAMES = "names"
HOSTED_DETAIL_DESCRIPTIONS = "descriptions"
HOSTED_DETAIL_EXCERPT = "excerpt"
HOSTED_DETAIL_COMPACT_DESCRIPTIONS = "compact_descriptions"
HOSTED_DETAIL_LEVELS = (
    HOSTED_DETAIL_NAMES,
    HOSTED_DETAIL_DESCRIPTIONS,
    HOSTED_DETAIL_EXCERPT,
    HOSTED_DETAIL_COMPACT_DESCRIPTIONS,
)
DEFAULT_HOSTED_DETAIL = HOSTED_DETAIL_DESCRIPTIONS
MAX_DETAIL_DESCRIPTION_CHARS = 400
MAX_DETAIL_EXCERPT_CHARS = 1_200
MAX_COMPACT_DESCRIPTION_CHARS = 120
DEFAULT_MAX_PRELOADED_SKILLS = 1
MAX_PRELOADED_SKILLS = 2
# Opt-in single pass: the largest pool decided in one compact request. Matches
# the predictive-staging candidate bound.
MAX_SINGLE_PASS_SKILLS = 24

# Planner bounds --------------------------------------------------------------

DEFAULT_RECHECK_TOP_K = 3
MAX_RECHECK_TOP_K = 8
# Local policy values, not calibrated probabilities. Stop only when the hosted
# needs_skill signal is clearly low; the final gate still uses the stricter
# DEFAULT_SKILL_NEEDS_THRESHOLD.
DEFAULT_EARLY_STOP_THRESHOLD = 0.30
DEFAULT_STAGE1_MIN_PROBABILITY = 0.05
# Local description nomination floors for opt-in stage-2 detail modes
# (descriptions / excerpt). Backfill fills unused stage-2 slots; promote can
# claim the last slot (when recheck_top_k >= 2) for a strong local description
# match whose bare name stage 1 could not recognize.
DEFAULT_STAGE2_LOCAL_MIN_SCORE = 0.15
DEFAULT_STAGE2_LOCAL_PROMOTE_SCORE = 0.20
DEFAULT_PARALLEL_REQUESTS = 4
MAX_PARALLEL_REQUESTS = 8
# Stage 1 partitions plus one stage-2 request, bounded like the legacy
# select_skill operation. 403 skills need 3 partitions.
MAX_PLANNED_REQUESTS = MAX_DECISION_REQUESTS
_POLL_SECONDS = 0.05
# Headroom for model-slug and provider-field differences between the local size
# estimate and the client's authoritative payload check.
_SIZE_MARGIN_BYTES = 512
_REQUEST_LIMIT_BYTES = MAX_REQUEST_BYTES - _SIZE_MARGIN_BYTES

SHORTLIST_POLICY_TWO_STAGE = "two_stage_recheck"
SHORTLIST_POLICY_TWO_STAGE_EARLY_STOP = "two_stage_early_stop"
SHORTLIST_POLICY_TWO_STAGE_SINGLE = "two_stage_single_request"

# Plugin config keys read by ``TwoStageConfig.from_mapping``.
TWO_STAGE_CONFIG_KEYS = (
    "automatic_skill_two_stage",
    "automatic_skill_platforms",
    "automatic_skill_hosted_detail",
    "automatic_skill_recheck_top_k",
    "automatic_skill_early_stop",
    "automatic_skill_early_stop_threshold",
    "automatic_skill_stage1_min_probability",
    "automatic_skill_parallel_requests",
    "automatic_skill_stage1_single_round",
    "automatic_skill_max_preloaded_skills",
    "automatic_skill_single_pass",
)

_STAGE2_NONE_TEXT = "No offered skill materially fits the task"
# The early-stop question must judge the task against the whole catalog, not
# only partition 0. Otherwise a task whose skill sits in a later partition
# would stop early with a false "no skill needed".
_EARLY_STOP_QUESTION = {
    "type": "noul",
    "instructions": (
        "Does this task need a specialized skill from the full catalog? The state lists only "
        "one partition; candidate_count is the full catalog size. Judge the task itself, not "
        "only the listed names."
    ),
    "criteria": {
        "true": "The task needs a specialized procedure, tool, or domain constraint",
        "false": "The task is conversational, trivial, or general knowledge",
    },
}
_SINGLE_PARTITION_EARLY_STOP_QUESTION = {
    "type": "noul",
    "instructions": (
        "Does this task need a specialized skill from the full catalog? The state lists "
        "candidate names without descriptions; candidate_count is the full catalog size. "
        "Judge the task itself, not only the listed names."
    ),
    "criteria": {
        "true": "The task needs a specialized procedure, tool, or domain constraint",
        "false": "The task is conversational, trivial, or general knowledge",
    },
}
_COMPACT_EARLY_STOP_QUESTION = {
    "type": "noul",
    "instructions": (
        "Does this task need a specialized skill from the full catalog? Each skill option carries "
        "a short description and may cover only one partition; candidate_count is the full "
        "catalog size. Judge the task itself."
    ),
    "criteria": {
        "true": "The task needs a specialized procedure, tool, or domain constraint",
        "false": "The task is conversational, trivial, or general knowledge",
    },
}
_NEEDS_SKILL_QUESTION = {
    "type": "noul",
    "instructions": "Does this task need one of the offered skills?",
    "criteria": {
        "true": "A candidate provides specialized procedure or constraints needed for the task",
        "false": "The task is simple or none of the candidates adds material value",
    },
}
_FIT_CRITERIA = {
    "true": "This skill materially helps with the task, alongside any other chosen skill",
    "false": "This skill adds no material value for the task",
}


@dataclass(frozen=True)
class TwoStageConfig:
    """Validated settings. Invalid platform overrides fail closed."""

    enabled: bool = True
    platform_policy: str = PLATFORM_POLICY_INTERACTIVE
    platform_allowlist: frozenset[str] = frozenset()
    hosted_detail: str = DEFAULT_HOSTED_DETAIL
    recheck_top_k: int = DEFAULT_RECHECK_TOP_K
    early_stop: bool = True
    early_stop_threshold: float = DEFAULT_EARLY_STOP_THRESHOLD
    stage1_min_probability: float = DEFAULT_STAGE1_MIN_PROBABILITY
    parallel_requests: int = DEFAULT_PARALLEL_REQUESTS
    # True sends every stage-1 partition in one parallel round. The partition 0
    # needs-skill signal then only skips stage 2. False keeps the older
    # sequential probe (partition 0 first), which saves requests on no-fit
    # turns but adds one full request round to every other turn.
    stage1_single_round: bool = True
    # Opt-in: 2 lets stage 2 return one extra finalist that passes its own fit
    # question. 1 keeps exact single-skill behavior.
    max_preloaded_skills: int = DEFAULT_MAX_PRELOADED_SKILLS
    # Opt-in: see single_pass_enabled(). False keeps every existing plan.
    single_pass: bool = False
    needs_skill_threshold: float = DEFAULT_SKILL_NEEDS_THRESHOLD

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> "TwoStageConfig":
        """Parse ``automatic_skill_*`` keys. Unknown or invalid values use defaults."""
        raw = raw if isinstance(raw, Mapping) else {}
        policy, allowlist = _parse_platforms(raw.get("automatic_skill_platforms"))
        detail = raw.get("automatic_skill_hosted_detail", DEFAULT_HOSTED_DETAIL)
        if detail not in HOSTED_DETAIL_LEVELS:
            detail = DEFAULT_HOSTED_DETAIL
        return cls(
            enabled=_bool(raw.get("automatic_skill_two_stage"), True),
            platform_policy=policy,
            platform_allowlist=allowlist,
            hosted_detail=detail,
            recheck_top_k=_bounded_int(
                raw.get("automatic_skill_recheck_top_k"), DEFAULT_RECHECK_TOP_K, 1, MAX_RECHECK_TOP_K
            ),
            early_stop=_bool(raw.get("automatic_skill_early_stop"), True),
            early_stop_threshold=_bounded_float(
                raw.get("automatic_skill_early_stop_threshold"), DEFAULT_EARLY_STOP_THRESHOLD
            ),
            stage1_min_probability=_bounded_float(
                raw.get("automatic_skill_stage1_min_probability"), DEFAULT_STAGE1_MIN_PROBABILITY
            ),
            parallel_requests=_bounded_int(
                raw.get("automatic_skill_parallel_requests"),
                DEFAULT_PARALLEL_REQUESTS,
                1,
                MAX_PARALLEL_REQUESTS,
            ),
            stage1_single_round=_bool(raw.get("automatic_skill_stage1_single_round"), True),
            max_preloaded_skills=_bounded_int(
                raw.get("automatic_skill_max_preloaded_skills"),
                DEFAULT_MAX_PRELOADED_SKILLS,
                1,
                MAX_PRELOADED_SKILLS,
            ),
            single_pass=_bool(raw.get("automatic_skill_single_pass"), False),
        )


def single_pass_enabled(config: TwoStageConfig) -> bool:
    """True when the opt-in single pass may replace stage 1 plus stage 2.

    It needs ``descriptions`` or ``compact_descriptions`` detail and
    single-skill selection. ``names`` never sends descriptions, and ``excerpt``
    and ``max_preloaded_skills=2`` keep their stage-2 recheck.
    """
    return (
        config.single_pass
        and config.hosted_detail in (HOSTED_DETAIL_DESCRIPTIONS, HOSTED_DETAIL_COMPACT_DESCRIPTIONS)
        and config.max_preloaded_skills == 1
    )


def _bool(value: Any, default: bool) -> bool:
    return value if type(value) is bool else default


def _bounded_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    if type(value) is not int:
        return default
    return max(minimum, min(value, maximum))


def _bounded_float(value: Any, default: float) -> float:
    if type(value) not in (int, float) or value != value or value in (float("inf"), float("-inf")):
        return default
    return max(0.0, min(float(value), 1.0))


def _normalize_platform(value: Any) -> str:
    if type(value) is not str:
        return _UNKNOWN_PLATFORM
    text = value.strip().casefold()
    if not text or len(text) > MAX_PLATFORM_NAME_CHARS or not text.isprintable():
        return _UNKNOWN_PLATFORM
    return text


def _parse_platforms(value: Any) -> tuple[str, frozenset[str]]:
    # The manifest uses [] for the default interactive policy. Any non-empty
    # override that cannot be parsed must not silently expand that policy.
    if value is None or value == PLATFORM_POLICY_INTERACTIVE or (type(value) is list and not value):
        return PLATFORM_POLICY_INTERACTIVE, frozenset()
    if value == PLATFORM_POLICY_ALL:
        return PLATFORM_POLICY_ALL, frozenset()
    if isinstance(value, (list, tuple)) and value and all(type(item) is str for item in value):
        names = frozenset(_normalize_platform(item) for item in value) - {_UNKNOWN_PLATFORM}
        if names == {PLATFORM_POLICY_ALL}:
            return PLATFORM_POLICY_ALL, frozenset()
        if PLATFORM_POLICY_ALL not in names and names:
            return "allowlist", names
    return "allowlist", frozenset()


def detect_kanban_worker(environ: Mapping[str, str]) -> bool:
    """Return True when the process is a dispatcher-spawned Kanban worker."""
    value = environ.get("HERMES_KANBAN_TASK") if isinstance(environ, Mapping) else None
    return isinstance(value, str) and bool(value.strip())


def platform_decision(
    platform: Any,
    config: TwoStageConfig,
    *,
    kanban_worker: bool = False,
) -> tuple[bool, str]:
    """Return ``(route, reason_code)`` for one turn.

    ``interactive`` (default) skips ``NONINTERACTIVE_PLATFORMS`` and Kanban
    workers; unknown or empty platforms still route so older hosts keep the
    current behavior. ``all`` routes every turn. An explicit list routes only
    listed platforms; a Kanban worker routes only when ``kanban`` is listed.
    """
    name = _normalize_platform(platform)
    if config.platform_policy == PLATFORM_POLICY_ALL:
        return True, PLATFORM_REASON_ALLOWED
    if config.platform_policy == "allowlist":
        if kanban_worker and "kanban" not in config.platform_allowlist:
            return False, PLATFORM_REASON_KANBAN_WORKER
        if name in config.platform_allowlist:
            return True, PLATFORM_REASON_ALLOWED
        return False, PLATFORM_REASON_NOT_LISTED
    if kanban_worker:
        return False, PLATFORM_REASON_KANBAN_WORKER
    if name in NONINTERACTIVE_PLATFORMS:
        return False, PLATFORM_REASON_NONINTERACTIVE
    return True, PLATFORM_REASON_ALLOWED


# Planning ----------------------------------------------------------------------


@dataclass(frozen=True)
class TwoStagePlan:
    """Request layout computed before any network call.

    ``direct`` means the catalog fits one Choice request and detail is
    ``names``: the executor reuses ``routing._select_skill_small`` so the wire
    request is identical to the legacy small-catalog path.
    """

    direct: bool
    partitions: tuple[tuple[str, ...], ...]
    stage2_enabled: bool
    max_requests: int
    hosted_detail: str
    recheck_top_k: int
    # compact_descriptions only: name -> scanned, redacted snippet. A name
    # without an entry is sent bare.
    snippets: Mapping[str, str] | None = None
    snippets_withheld: int = 0
    hybrid_nominee: str | None = None

    @property
    def stage1_requests(self) -> int:
        return len(self.partitions)


def _names_only(candidates: Sequence[Any]) -> list[dict[str, Any]]:
    names: list[dict[str, Any]] = []
    for item in candidates:
        name = item if isinstance(item, str) else item.get("name") if isinstance(item, Mapping) else None
        if name == _SKILL_NONE:
            raise ValueError(f"candidate name {_SKILL_NONE!r} is reserved")
        names.append({"name": name})
    _criteria(names, "name", max_entries=None)
    return names


def _partition_parts(
    names: Sequence[str],
    *,
    task: str,
    total_count: int,
    partition: int,
    include_needs_skill: bool,
    single_partition: bool = False,
    snippets: Mapping[str, str] | None = None,
    already_loaded: tuple[str, ...] = (),
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Build the exact stage-1 state and questions for one partition.

    With ``snippets`` (compact_descriptions), each snippet is the skill's Choice
    criterion and the state carries no duplicate skill list.
    """
    state, questions = _skill_request_parts(
        [
            {"name": name} if snippets is None else {"name": name, "description": snippets.get(name, "")}
            for name in names
        ],
        task=task,
        total_count=total_count,
        partition=partition,
        include_needs_skill=False,
    )
    if snippets is not None:
        del state["skills"]
    if include_needs_skill:
        if snippets is not None:
            question = _COMPACT_EARLY_STOP_QUESTION
        elif single_partition:
            question = _SINGLE_PARTITION_EARLY_STOP_QUESTION
        else:
            question = _EARLY_STOP_QUESTION
        questions["needs_skill"] = dict(question)
    _add_loaded_skill_context(state, questions, f"skill_chunk_{partition}", already_loaded)
    return state, questions


def _partition_names(
    names: list[str], task: str, snippets: Mapping[str, str] | None = None,
    *, already_loaded: tuple[str, ...] = (),
) -> tuple[tuple[str, ...], ...]:
    """Pack names into partitions that each fit exactly one provider request.

    Sizing uses the same builder as the wire request, including the longer
    catalog-level early-stop question on partition 0.
    """
    partitions: list[tuple[str, ...]] = []
    current: list[str] = []
    total = len(names)
    if names and total <= _SKILL_PARTITION_SIZE:
        state, questions = _partition_parts(
            names,
            task=task,
            total_count=total,
            partition=0,
            include_needs_skill=True,
            single_partition=True,
            snippets=snippets,
            already_loaded=already_loaded,
        )
        criteria_bytes = len(
            json.dumps(questions["skill_chunk_0"]["criteria"], ensure_ascii=False).encode("utf-8")
        )
        if criteria_bytes <= _PARTITION_CRITERIA_BYTES and _request_size(state, questions) <= _REQUEST_LIMIT_BYTES:
            return (tuple(names),)
    for name in names:
        while True:
            index = len(partitions)
            trial = current + [name]
            state, questions = _partition_parts(
                trial,
                task=task,
                total_count=total,
                partition=index,
                include_needs_skill=index == 0,
                single_partition=index == 0,
                snippets=snippets,
                already_loaded=already_loaded,
            )
            criteria_bytes = len(
                json.dumps(questions[f"skill_chunk_{index}"]["criteria"], ensure_ascii=False).encode("utf-8")
            )
            too_large = _request_size(state, questions) > _REQUEST_LIMIT_BYTES
            if not current and too_large:
                raise ValueError("a single skill candidate exceeds the bounded serialized request budget")
            if current and (
                len(trial) > _SKILL_PARTITION_SIZE
                or criteria_bytes > _PARTITION_CRITERIA_BYTES
                or too_large
            ):
                partitions.append(tuple(current))
                current = []
                continue
            current = trial
            break
    if current:
        partitions.append(tuple(current))
    return tuple(partitions)


def plan_two_stage(
    task: str, candidates: Sequence[Any], config: TwoStageConfig, *, already_loaded: tuple[str, ...] = (),
    hybrid_nominee: str | None = None,
) -> TwoStagePlan:
    """Plan partitions and the request bound without sending anything.

    A single partition with ``names`` or ``compact_descriptions`` detail needs
    no stage 2: its stage-1 choice already covers every offered skill. The
    opt-in single pass plans a small ``descriptions`` pool that way too, and
    the plan's ``hosted_detail`` then names what is sent. A hybrid nominee
    reserves one conditional recheck in addition to that single partition.
    """
    if type(task) is not str:
        raise ValueError("task must be a string")
    if not isinstance(candidates, (list, tuple)) or not candidates:
        raise ValueError("candidates must contain at least 1 entry")
    names = _names_only(candidates)
    if (
        config.hosted_detail == HOSTED_DETAIL_NAMES
        and (config.max_preloaded_skills == 1 or len(names) <= 1)
        and len(names) <= _CHOICE_MAX_OPTIONS
        and _skill_direct_request_fits(task, names, already_loaded=already_loaded)
    ):
        return TwoStagePlan(
            direct=True,
            partitions=(tuple(item["name"] for item in names),),
            stage2_enabled=False,
            max_requests=1,
            hosted_detail=config.hosted_detail,
            recheck_top_k=config.recheck_top_k,
        )
    detail = config.hosted_detail
    if (
        detail == HOSTED_DETAIL_DESCRIPTIONS
        and single_pass_enabled(config)
        and len(names) <= MAX_SINGLE_PASS_SKILLS
        and egress_redaction.redaction_available()
    ):
        # Every pooled skill's scanned, redacted snippet rides in the one
        # request that stage 1 would have sent with bare names.
        detail = HOSTED_DETAIL_COMPACT_DESCRIPTIONS
    snippets: dict[str, str] | None = None
    withheld = 0
    if detail == HOSTED_DETAIL_COMPACT_DESCRIPTIONS:
        snippets, withheld = compact_snippets(candidates)
    partitions = _partition_names([item["name"] for item in names], task, snippets, already_loaded=already_loaded)
    stage2 = (
        len(partitions) > 1
        or detail not in (HOSTED_DETAIL_NAMES, HOSTED_DETAIL_COMPACT_DESCRIPTIONS)
        or (config.max_preloaded_skills > 1 and len(names) > 1)
    )
    # Reserve one optional recheck only for a staged hybrid pool. Reuse the
    # approved snippet verbatim, never fetch more detail for a withheld row.
    if stage2 or not single_pass_enabled(config) or not snippets or hybrid_nominee not in snippets:
        hybrid_nominee = None
    total = len(partitions) + int(stage2 or hybrid_nominee is not None)
    if total > MAX_PLANNED_REQUESTS:
        raise ValueError("two-stage plan exceeds the bounded request budget")
    return TwoStagePlan(
        direct=False,
        partitions=partitions,
        stage2_enabled=stage2,
        max_requests=total,
        hosted_detail=detail,
        recheck_top_k=config.recheck_top_k,
        snippets=snippets,
        snippets_withheld=withheld,
        hybrid_nominee=hybrid_nominee,
    )


def _scan_reason(text: str) -> str | None:
    from .automatic import _catalog_scan_reason  # late import: automatic imports routing

    return _catalog_scan_reason(text, text)


def _bounded_detail(value: Any, limit: int) -> str | None:
    """Return at most *limit* characters of whole whitespace-separated tokens.

    The local scan runs on this exact projection. A token cut in the middle
    can lose the characters that make a value recognizable, so a token that
    does not fit is dropped whole. No safe boundary sends no detail.
    """
    if type(value) is not str:
        return None
    text = " ".join(value.split())
    if len(text) > limit:
        cut = text[: limit + 1].rfind(" ")
        text = text[:cut] if cut > 0 else ""
    return text or None


def skill_excerpt(content: Any, limit: int = MAX_DETAIL_EXCERPT_CHARS) -> str | None:
    """Return a bounded SKILL.md excerpt without YAML frontmatter.

    Use as the ``excerpt_loader`` body around Hermes' ``skill_view`` content.
    """
    if type(content) is not str:
        return None
    text = content.lstrip()
    if text.startswith("---"):
        end = text.find("\n---", 3)
        text = text[end + 4:] if end != -1 else ""
    return _bounded_detail(text, limit)


def compact_snippets(candidates: Sequence[Any]) -> tuple[dict[str, str], int]:
    """Return ``(name -> compact snippet, withheld count)`` for compact_descriptions.

    Each snippet is one bounded line of the local description, checked on its
    own: a snippet that fails the local scan, or that the Hermes egress
    redactor cannot process, is withheld and only that skill's bare name is
    sent. Without a redactor every snippet is withheld.
    """
    snippets: dict[str, str] = {}
    withheld = 0
    for item in candidates:
        if not isinstance(item, Mapping):
            continue
        name = item.get("name")
        snippet = _bounded_detail(item.get("description"), MAX_COMPACT_DESCRIPTION_CHARS)
        if type(name) is not str or snippet is None or snippet == name:
            continue
        redacted = None
        if _scan_reason(snippet) is None:
            redacted, _reason = egress_redaction.redact_for_jev(snippet)
            redacted = _bounded_detail(redacted, MAX_COMPACT_DESCRIPTION_CHARS)
        if redacted is None:
            withheld += 1
        elif redacted != name:
            snippets[name] = redacted
    return snippets, withheld


def build_stage2_skills(
    names: Sequence[str],
    candidates_by_name: Mapping[str, Mapping[str, Any]],
    detail: str,
    *,
    excerpt_loader: Callable[[str], Any] | None = None,
    snippets: Mapping[str, str] | None = None,
) -> tuple[list[dict[str, str]], int]:
    """Return stage-2 skill rows and the count of withheld detail fields.

    ``names`` returns exact names only. Opt-in detail is bounded and scanned;
    a field that fails the local scan, or a loader that raises, sends no detail.
    ``compact_descriptions`` reuses the already checked stage-1 ``snippets``.
    """
    rows: list[dict[str, str]] = []
    withheld = 0
    for name in names:
        row = {"name": name}
        if detail == HOSTED_DETAIL_COMPACT_DESCRIPTIONS and snippets and name in snippets:
            row["description"] = snippets[name]
        if detail in (HOSTED_DETAIL_DESCRIPTIONS, HOSTED_DETAIL_EXCERPT):
            source = candidates_by_name.get(name) or {}
            description = _bounded_detail(source.get("description"), MAX_DETAIL_DESCRIPTION_CHARS)
            if description is not None and description != name:
                if _scan_reason(description) is None:
                    row["description"] = description
                else:
                    withheld += 1
        if detail == HOSTED_DETAIL_EXCERPT and excerpt_loader is not None:
            try:
                raw_excerpt = excerpt_loader(name)
            except Exception:  # detail is optional; fail closed to names
                raw_excerpt = None
            excerpt = _bounded_detail(raw_excerpt, MAX_DETAIL_EXCERPT_CHARS)
            if excerpt is not None:
                if _scan_reason(excerpt) is None:
                    row["excerpt"] = excerpt
                else:
                    withheld += 1
        rows.append(row)
    return rows, withheld


def stage2_request_parts(
    task: str, rows: Sequence[Mapping[str, str]], *,
    fit: bool = False, already_loaded: tuple[str, ...] = (),
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Build the exact stage-2 state and questions.

    Detail stays in ``state``; criteria carry the description when present so
    the Choice question sees the same bounded text. ``fit`` adds one Noul fit
    question per finalist (``fit_<index>``, in row order).
    """
    criteria: dict[str, str] = {}
    for row in rows:
        name = row["name"]
        if name == _SKILL_NONE or name in criteria:
            raise ValueError("stage-2 candidate names must be unique and not reserved")
        criteria[name] = row.get("description") or name
    criteria[_SKILL_NONE] = _STAGE2_NONE_TEXT
    questions = {
        "skill": {
            "type": "choice",
            "instructions": (
                "Re-check these finalists. Which offered skill best matches this task? Choose the "
                "none option when no finalist adds material value. The result is advisory."
            ),
            "criteria": criteria,
        },
        "needs_skill": dict(_NEEDS_SKILL_QUESTION),
    }
    if fit:
        for index, row in enumerate(rows):
            questions[f"fit_{index}"] = {
                "type": "noul",
                "instructions": f"Does the skill {json.dumps(row['name'])} materially help with this task?",
                "criteria": dict(_FIT_CRITERIA),
            }
    state = {"task": task, "stage": 2, "skills": [dict(row) for row in rows]}
    _add_loaded_skill_context(state, questions, "skill", already_loaded)
    return state, questions


def _fit_stage2(
    task: str, rows: list[dict[str, str]], *, fit: bool = False, already_loaded: tuple[str, ...] = ()
) -> tuple[list[dict[str, str]], int]:
    """Drop excerpts, then descriptions, until the request fits the byte bound."""
    trimmed = 0
    for field in ("excerpt", "description"):
        state, questions = stage2_request_parts(task, rows, fit=fit, already_loaded=already_loaded)
        if _request_size(state, questions) <= _REQUEST_LIMIT_BYTES:
            return rows, trimmed
        for row in reversed(rows):
            if field in row:
                del row[field]
                trimmed += 1
                state, questions = stage2_request_parts(task, rows, fit=fit, already_loaded=already_loaded)
                if _request_size(state, questions) <= _REQUEST_LIMIT_BYTES:
                    return rows, trimmed
    state, questions = stage2_request_parts(task, rows, fit=fit, already_loaded=already_loaded)
    if _request_size(state, questions) > _REQUEST_LIMIT_BYTES:
        raise ValueError("stage-2 request exceeds the bounded serialized request budget")
    return rows, trimmed


def rank_stage1(
    partition_answers: Sequence[tuple[tuple[str, ...], Mapping[str, float]]],
    *,
    top_k: int,
    min_probability: float,
) -> list[str]:
    """Merge per-partition Choice probabilities into a global top-K list.

    Probabilities are normalized within each partition, so this is a ranking
    heuristic, not a calibrated cross-partition probability. Ties keep catalog
    order. The none option never enters the list.
    """
    scored: list[tuple[float, int, int, str]] = []
    for partition_index, (names, probabilities) in enumerate(partition_answers):
        for position, name in enumerate(names):
            probability = float(probabilities.get(name, 0.0))
            if probability >= min_probability and probability > 0.0:
                scored.append((probability, partition_index, position, name))
    scored.sort(key=lambda item: (-item[0], item[1], item[2]))
    return [item[3] for item in scored[:top_k]]


def _rank_local_descriptions(
    task: str,
    candidates_by_name: Mapping[str, Mapping[str, Any]],
) -> list[tuple[float, int, str]]:
    """Score local candidate descriptions against *task* without crossing the wire.

    Only candidates whose local description adds text beyond the bare name are
    scored; stage 1 already evaluated bare names. Words are compared as
    :func:`automatic._match_terms`, so a plural matches its singular. Ties
    preserve catalog order.
    """
    from .automatic import _match_terms  # late import: automatic imports two_stage_routing

    task_tokens = _match_terms(task)
    if not task_tokens:
        return []
    scored: list[tuple[float, int, str]] = []
    for position, (name, row) in enumerate(candidates_by_name.items()):
        if name == _SKILL_NONE:
            continue
        description = row.get("description") if isinstance(row, Mapping) else None
        if not isinstance(description, str):
            continue
        stripped = description.strip()
        if not stripped or stripped == name:
            continue
        desc_tokens = _match_terms(stripped)
        if not desc_tokens:
            continue
        overlap = task_tokens & desc_tokens
        if not overlap:
            continue
        task_coverage = len(overlap) / len(task_tokens)
        desc_coverage = len(overlap) / len(desc_tokens)
        score = round((task_coverage * 0.6) + (desc_coverage * 0.4), 6)
        scored.append((score, position, name))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return scored


def local_nominee_guards_early_stop(
    task: str,
    candidates_by_name: Mapping[str, Mapping[str, Any]],
    hosted_detail: str,
    local_min_score: float = DEFAULT_STAGE2_LOCAL_MIN_SCORE,
) -> bool:
    """True when a detail mode has a local description nominee for stage 2.

    A low partition-0 ``needs_skill`` score then must not stop routing before
    stage 2 checks that nominee; the stage-2 gate still decides selection.
    """
    if hosted_detail in (HOSTED_DETAIL_NAMES, HOSTED_DETAIL_COMPACT_DESCRIPTIONS):
        return False
    ranked = _rank_local_descriptions(task, candidates_by_name)
    return bool(ranked) and ranked[0][0] >= local_min_score


def select_stage2_finalists(
    partition_answers: Sequence[tuple[tuple[str, ...], Mapping[str, float]]],
    *,
    task: str,
    candidates_by_name: Mapping[str, Mapping[str, Any]],
    hosted_detail: str,
    top_k: int,
    min_probability: float,
    local_min_score: float = DEFAULT_STAGE2_LOCAL_MIN_SCORE,
    local_promote_score: float = DEFAULT_STAGE2_LOCAL_PROMOTE_SCORE,
) -> tuple[list[str], int]:
    """Select up to *top_k* stage-2 finalists and report local-nominee count.

    Under ``names`` detail, finalists come strictly from stage-1 hosted
    probabilities (:func:`rank_stage1`). Under opt-in ``descriptions`` or
    ``excerpt`` detail, local description matches can backfill unused stage-2
    slots (``>= local_min_score``) and, when ``top_k >= 2``, a strong top-1
    local description match (``>= local_promote_score``) not already present
    claims the last slot without displacing stage-1 rank 1. The finalist list
    never exceeds *top_k*.
    """
    finalists = rank_stage1(
        partition_answers, top_k=top_k, min_probability=min_probability
    )
    if hosted_detail in (HOSTED_DETAIL_NAMES, HOSTED_DETAIL_COMPACT_DESCRIPTIONS) or top_k < 1:
        return finalists, 0
    local_ranked = _rank_local_descriptions(task, candidates_by_name)
    if not local_ranked:
        return finalists, 0
    added = 0
    seen = set(finalists)
    if len(finalists) < top_k:
        for score, _position, name in local_ranked:
            if len(finalists) >= top_k:
                break
            if score < local_min_score:
                break
            if name not in seen:
                finalists.append(name)
                seen.add(name)
                added += 1
        return finalists, added
    top_score, _position, top_name = local_ranked[0]
    if (
        (top_k >= 2 or local_promote_score <= local_min_score)
        and finalists
        and top_name not in seen
        and top_score >= local_promote_score
    ):
        finalists[-1] = top_name
        added = 1
    return finalists, added


# Execution -----------------------------------------------------------------------


class _RequestLedger:
    """Thread-safe aggregate request bound.

    Client request budgets live in ContextVars. A worker thread runs in a copied
    context, so its decrements never reach the caller. This ledger enforces the
    planned bound across every thread and pooled client.
    """

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._used = 0
        self._closed = False
        self._lock = threading.Lock()

    def claim(self) -> None:
        with self._lock:
            if self._closed:
                raise DeadlineExceeded("two-stage routing already returned")
            if self._used >= self._limit:
                raise ValueError("Jev provider-request budget exceeded")
            self._used += 1

    def close(self) -> None:
        """Refuse every later claim, so no worker sends after the caller returns."""
        with self._lock:
            self._closed = True

    @property
    def used(self) -> int:
        with self._lock:
            return self._used


@dataclass(frozen=True)
class _PartitionResult:
    probabilities: dict[str, float]
    needs: float | None
    metadata: dict[str, Any]
    choice: str
    confidence: float


def _decide_partition(
    client: Any,
    *,
    ledger: _RequestLedger,
    task: str,
    names: tuple[str, ...],
    partition: int,
    total_count: int,
    include_needs_skill: bool,
    single_partition: bool = False,
    snippets: Mapping[str, str] | None = None,
    already_loaded: tuple[str, ...] = (),
) -> _PartitionResult:
    state, questions = _partition_parts(
        names,
        task=task,
        total_count=total_count,
        partition=partition,
        include_needs_skill=include_needs_skill,
        single_partition=single_partition,
        snippets=snippets,
        already_loaded=already_loaded,
    )
    key = f"skill_chunk_{partition}"
    operation_remaining_deadline()
    ledger.claim()
    # A pooled client has no outer scope in a worker thread; bound it to one
    # request so a client-side batch split cannot overspend. The ledger is the
    # authoritative aggregate bound.
    with request_budget_scope(client, 1):
        result = client.decide(state, questions, public_or_sanitized_data_ack=True)
    operation_remaining_deadline()
    answers = result.get("answers") if isinstance(result, dict) else None
    if not isinstance(answers, dict) or set(answers) != set(questions):
        raise ValueError("Jev partition answer keys do not exactly match the request")
    choice, confidence, probabilities = _choice_metrics(
        answers.get(key), questions[key]["criteria"], key
    )
    needs: float | None = None
    if include_needs_skill:
        needs_answer = answers.get("needs_skill")
        if not isinstance(needs_answer, dict):
            raise TypeError("Jev partition response is missing needs_skill")
        needs = _bounded_number(needs_answer.get("noul"), "needs_skill.noul")
    return _PartitionResult(probabilities, needs, _decision_metadata(result), choice, confidence)


def _is_budget_error(exc: BaseException) -> bool:
    return isinstance(exc, ValueError) and "budget exceeded" in str(exc)


def _run_parallel(
    jobs: list[Callable[[Any], Any]],
    clients: Sequence[Any],
    *,
    max_workers: int,
    prior: list[dict[str, Any]],
) -> list[Any]:
    """Run jobs concurrently inside the current operation deadline.

    Each job gets its own copied context, so the aggregate deadline and host
    cancel check apply in every worker. Jobs are spread across ``clients``;
    two jobs on one pooled client still serialize on that client's connection
    lock. Late results are discarded; running HTTP requests are not killed.
    """
    if not jobs:
        return []
    executor = ThreadPoolExecutor(
        max_workers=max(1, min(max_workers, len(jobs))),
        thread_name_prefix="jev-two-stage",
    )
    futures: list[Future] = []
    try:
        for index, job in enumerate(jobs):
            context = contextvars.copy_context()
            futures.append(executor.submit(context.run, job, clients[index % len(clients)]))
        pending = set(futures)
        while pending:
            remaining = operation_remaining_deadline()
            timeout = _POLL_SECONDS if remaining is None else min(_POLL_SECONDS, remaining)
            _done, pending = wait(pending, timeout=timeout, return_when=FIRST_COMPLETED)
            if any(future.exception() is not None for future in _done):
                break
        # Deadline or cancel between polls raises from operation_remaining_deadline.
        if pending:
            operation_remaining_deadline()
    except BaseException as exc:
        successes = [
            future.result().metadata
            for future in futures
            if future.done() and not future.cancelled() and future.exception() is None
        ]
        partial = prior + successes
        if partial and isinstance(exc, (DeadlineExceeded, TimeoutError)):
            raise PartialAccountingError(
                "Jev two-stage routing stopped after successful request(s)", partial=partial
            ) from exc
        raise
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    results: list[Any] = []
    failure: BaseException | None = None
    for future in futures:
        if future.cancelled() or not future.done():
            continue
        error = future.exception()
        if error is not None and failure is None:
            failure = error
        elif error is None:
            results.append(future.result())
    if failure is not None:
        if _is_budget_error(failure):
            raise failure
        partial = prior + [item.metadata for item in results]
        if isinstance(failure, PartialAccountingError):
            partial = partial + failure.partial
        if partial:
            raise PartialAccountingError(
                "Jev two-stage partition failed after successful request(s)", partial=partial
            ) from failure
        raise failure
    return results


def _thresholds(
    choice_confidence: float, needs_skill: float, winning_probability: float
) -> dict[str, float]:
    return {
        "choice_confidence": _bounded_number(choice_confidence, "choice_confidence_threshold"),
        "needs_skill": _bounded_number(needs_skill, "needs_skill_threshold"),
        "winning_probability": _bounded_number(winning_probability, "winning_probability_threshold"),
    }


def _gate(
    choice: str,
    confidence: float,
    probabilities: Mapping[str, float],
    needs: float | None,
    thresholds: Mapping[str, float],
) -> tuple[str | None, list[str]]:
    reasons: list[str] = []
    if choice == _SKILL_NONE:
        reasons.append("hosted_none_option")
    if confidence < thresholds["choice_confidence"]:
        reasons.append("choice_confidence_below_threshold")
    if needs is None or needs < thresholds["needs_skill"]:
        reasons.append("needs_skill_below_threshold")
    if probabilities.get(choice, 0.0) < thresholds["winning_probability"]:
        reasons.append("winning_probability_below_threshold")
    return (None if reasons else choice), reasons


class HybridRecheckError(PartialAccountingError):
    """The first response abstained. A failed recheck cannot authorize a local load."""


def run_two_stage(
    *,
    task: str,
    candidates: Sequence[Any],
    client: Any,
    config: TwoStageConfig | None = None,
    client_pool: Sequence[Any] = (),
    excerpt_loader: Callable[[str], Any] | None = None,
    deadline_seconds: float | None = None,
    choice_confidence_threshold: float = DEFAULT_SKILL_CHOICE_CONFIDENCE_THRESHOLD,
    needs_skill_threshold: float | None = None,
    winning_probability_threshold: float = DEFAULT_SKILL_WINNING_PROBABILITY_THRESHOLD,
    public_or_sanitized_data_ack: bool = True,
    already_loaded: tuple[str, ...] = (),
    hybrid_nominee: str | None = None,
) -> dict[str, Any]:
    """Select an advisory skill with the two-stage pattern.

    ``task`` must already be the caller-authorized hosted payload. ``candidates``
    are local rows (``name`` and optional ``description``); stage 1 sends names
    only, or checked compact snippets under ``compact_descriptions`` and the
    opt-in single pass.
    ``also_selected`` lists at most ``max_preloaded_skills - 1`` extra stage-2
    finalists. ``client_pool`` adds clients for true parallel stage-1 partitions.
    The return value is shaped like ``routing.select_skill`` so receipts and
    ``automatic.py`` can consume it unchanged.
    """
    if public_or_sanitized_data_ack is not True:
        raise PermissionError("public_or_sanitized_data_ack is false; this call was refused")
    config = config or TwoStageConfig()
    if needs_skill_threshold is None:
        needs_skill_threshold = config.needs_skill_threshold
    thresholds = _thresholds(
        choice_confidence_threshold, needs_skill_threshold, winning_probability_threshold
    )
    plan = plan_two_stage(task, candidates, config, already_loaded=already_loaded, hybrid_nominee=hybrid_nominee)
    candidates_by_name: dict[str, Mapping[str, Any]] = {
        (item if isinstance(item, str) else item["name"]): (
            {"name": item} if isinstance(item, str) else item
        )
        for item in candidates
    }
    clients = [client, *client_pool]
    started = time.perf_counter()
    total = len(candidates_by_name)
    ledger = _RequestLedger(plan.max_requests)

    def partition_job(index: int) -> Callable[[Any], _PartitionResult]:
        def job(worker_client: Any) -> _PartitionResult:
            return _decide_partition(
                worker_client,
                ledger=ledger,
                task=task,
                names=plan.partitions[index],
                partition=index,
                total_count=total,
                include_needs_skill=index == 0,
                single_partition=len(plan.partitions) == 1,
                snippets=plan.snippets,
                already_loaded=already_loaded,
            )

        return job

    if plan.direct:
        with request_budget_scope(client, 1, deadline_seconds=deadline_seconds):
            with operation_deadline_scope(deadline_seconds):
                result = _select_skill_small(
                    task=task,
                    candidates=_names_only(candidates),
                    client=client,
                    choice_confidence_threshold=choice_confidence_threshold,
                    needs_skill_threshold=needs_skill_threshold,
                    winning_probability_threshold=winning_probability_threshold,
                    public_or_sanitized_data_ack=True,
                    already_loaded=already_loaded,
                )
        result.update(
            {
                "also_selected": [],
                "shortlist_policy": SHORTLIST_POLICY_TWO_STAGE_SINGLE,
                "hosted_detail": plan.hosted_detail,
                "stage1_request_count": 1,
                "stage1_needs_skill_noul": result.get("needs_skill_noul"),
                "early_stop": False,
                "parallel_clients": len(clients),
                "request_rounds": 1,
                "wall_latency_ms": round((time.perf_counter() - started) * 1000, 1),
                "request_count": 1,
                "total_latency_ms": result.get("latency_ms"),
                "total_usage": result.get("usage") or {},
            }
        )
        return result

    try:
        return _run_planned(
            plan=plan,
            task=task,
            client=client,
            clients=clients,
            config=config,
            ledger=ledger,
            partition_job=partition_job,
            candidates_by_name=candidates_by_name,
            excerpt_loader=excerpt_loader,
            deadline_seconds=deadline_seconds,
            thresholds=thresholds,
            started=started,
            already_loaded=already_loaded,
        )
    finally:
        # No worker may start a request after this call returns or raises.
        ledger.close()


def _run_planned(
    *,
    plan: TwoStagePlan,
    task: str,
    client: Any,
    clients: list[Any],
    config: TwoStageConfig,
    ledger: _RequestLedger,
    partition_job: Callable[[int], Callable[[Any], _PartitionResult]],
    candidates_by_name: Mapping[str, Mapping[str, Any]],
    excerpt_loader: Callable[[str], Any] | None,
    deadline_seconds: float | None,
    thresholds: Mapping[str, float],
    started: float,
    already_loaded: tuple[str, ...],
) -> dict[str, Any]:
    calls: list[dict[str, Any]] = []
    total = len(candidates_by_name)
    local_guard = False

    def should_stop(needs: float | None) -> bool:
        nonlocal local_guard
        if needs is None or needs >= config.early_stop_threshold:
            return False
        if plan.stage2_enabled and local_nominee_guards_early_stop(
            task, candidates_by_name, plan.hosted_detail
        ):
            local_guard = True
            return False
        return True

    with request_budget_scope(client, plan.max_requests, deadline_seconds=deadline_seconds):
        with operation_deadline_scope(deadline_seconds):
            stage1: list[tuple[tuple[str, ...], dict[str, float]]] = []
            first: _PartitionResult | None = None
            early_stopped = False
            rounds = 0
            if config.early_stop and not config.stage1_single_round:
                first = partition_job(0)(client)
                calls.append(first.metadata)
                stage1.append((plan.partitions[0], first.probabilities))
                rounds += 1
                early_stopped = should_stop(first.needs)
                rest = [] if early_stopped else list(range(1, len(plan.partitions)))
            else:
                rest = list(range(len(plan.partitions)))
            if rest:
                results = _run_parallel(
                    [partition_job(index) for index in rest],
                    clients,
                    max_workers=config.parallel_requests,
                    prior=list(calls),
                )
                rounds += 1
                for index, outcome in zip(rest, results):
                    calls.append(outcome.metadata)
                    stage1.append((plan.partitions[index], outcome.probabilities))
                    if index == 0:
                        first = outcome
            if first is None:
                raise RuntimeError("two-stage partition 0 produced no result")
            needs_stage1 = first.needs
            if config.early_stop and config.stage1_single_round:
                early_stopped = should_stop(needs_stage1)

            base: dict[str, Any] = {
                "thresholds": thresholds,
                "candidate_count": total,
                "offered_count": total,
                "excluded_count": 0,
                "hosted_detail": plan.hosted_detail,
                "stage1_request_count": len(calls),
                "stage1_needs_skill_noul": needs_stage1,
                "early_stop": early_stopped,
                "early_stop_local_guard": local_guard,
                "parallel_clients": len(clients),
            }
            if plan.snippets is not None:
                base["detail_sent_count"] = len(plan.snippets)
                base["detail_withheld_count"] = plan.snippets_withheld
            if early_stopped:
                return _finish(
                    base, calls, started, rounds,
                    selected=None, reasons=["needs_skill_early_stop"],
                    needs=needs_stage1, policy=SHORTLIST_POLICY_TWO_STAGE_EARLY_STOP,
                )

            if not plan.stage2_enabled:
                names = plan.partitions[0]
                selected, reasons = _gate(
                    first.choice, first.confidence, first.probabilities, needs_stage1, thresholds
                )
                if not (
                    first.choice == plan.hybrid_nominee
                    and reasons == ["needs_skill_below_threshold"]
                    and needs_stage1 is not None and needs_stage1 > 0.5
                ):
                    return _finish(
                        base, calls, started, rounds,
                        selected=selected, reasons=reasons, needs=needs_stage1,
                        policy=SHORTLIST_POLICY_TWO_STAGE_SINGLE,
                        probabilities={name: first.probabilities[name] for name in names},
                        confidence=first.confidence,
                    )
                finalists, local_nominees = [first.choice], 1
                base["hybrid_recheck"] = True
            else:
                finalists, local_nominees = select_stage2_finalists(
                    stage1,
                    task=task,
                    candidates_by_name=candidates_by_name,
                    hosted_detail=plan.hosted_detail,
                    top_k=plan.recheck_top_k,
                    min_probability=config.stage1_min_probability,
                    local_promote_score=(
                        DEFAULT_STAGE2_LOCAL_MIN_SCORE if local_guard else DEFAULT_STAGE2_LOCAL_PROMOTE_SCORE
                    ),
                )
            if (
                plan.stage2_enabled and len(plan.partitions) == 1
                and plan.hosted_detail in (HOSTED_DETAIL_NAMES, HOSTED_DETAIL_COMPACT_DESCRIPTIONS)
                and len(finalists) < 2
            ):
                # Single partition with fewer than 2 stage-1 contenders: no second
                # skill could qualify in stage 2, so gate directly at 1 request.
                names = plan.partitions[0]
                selected, reasons = _gate(
                    first.choice, first.confidence, first.probabilities, needs_stage1, thresholds
                )
                return _finish(
                    base, calls, started, rounds,
                    selected=selected, reasons=reasons, needs=needs_stage1,
                    policy=SHORTLIST_POLICY_TWO_STAGE_SINGLE,
                    probabilities={name: first.probabilities[name] for name in names},
                    confidence=first.confidence,
                )
            if not finalists:
                return _finish(
                    base, calls, started, rounds,
                    selected=None, reasons=["no_stage1_candidate"], needs=needs_stage1,
                    policy=SHORTLIST_POLICY_TWO_STAGE,
                )
            stage2_metadata: dict[str, Any] | None = None
            fit_scores: list[float] = []
            failure = HybridRecheckError if plan.hybrid_nominee else PartialAccountingError
            try:
                rows, withheld = build_stage2_skills(
                    finalists,
                    candidates_by_name,
                    plan.hosted_detail,
                    excerpt_loader=excerpt_loader,
                    snippets=plan.snippets,
                )
                fit = config.max_preloaded_skills > 1 and len(rows) > 1
                rows, trimmed = _fit_stage2(task, rows, fit=fit, already_loaded=already_loaded)
                state, questions = stage2_request_parts(task, rows, fit=fit, already_loaded=already_loaded)
                operation_remaining_deadline()
                ledger.claim()
                result = client.decide(state, questions, public_or_sanitized_data_ack=True)
                operation_remaining_deadline()
                answers = result.get("answers") if isinstance(result, dict) else None
                if not isinstance(answers, dict) or set(answers) != set(questions):
                    raise ValueError("Jev stage-2 answer keys do not exactly match the request")
                stage2_metadata = _decision_metadata(result)
                choice, confidence, probabilities = _choice_metrics(
                    answers.get("skill"), questions["skill"]["criteria"], "skill"
                )
                needs_answer = answers.get("needs_skill")
                if not isinstance(needs_answer, dict):
                    raise TypeError("Jev stage-2 response is missing needs_skill")
                needs = _bounded_number(needs_answer.get("noul"), "needs_skill.noul")
                for index in range(len(rows) if fit else 0):
                    fit_answer = answers.get(f"fit_{index}")
                    if not isinstance(fit_answer, dict):
                        raise TypeError("Jev stage-2 response is missing a fit answer")
                    fit_scores.append(_bounded_number(fit_answer.get("noul"), f"fit_{index}.noul"))
            except PartialAccountingError as exc:
                raise failure(
                    "Jev two-stage recheck failed after stage 1", partial=calls + exc.partial
                ) from exc
            except Exception as exc:
                if not plan.hybrid_nominee and _is_budget_error(exc):
                    raise
                observed = calls + ([stage2_metadata] if stage2_metadata is not None else [])
                raise failure(
                    "Jev two-stage recheck failed after stage 1", partial=observed
                ) from exc
            rounds += 1
            calls.append(stage2_metadata)
            selected, reasons = _gate(choice, confidence, probabilities, needs, thresholds)
            # An extra skill rides only on a gated primary and must pass its
            # own fit question at the needs-skill selection threshold.
            extras = sorted(
                (
                    (-score, index, rows[index]["name"])
                    for index, score in enumerate(fit_scores)
                    if selected is not None
                    and rows[index]["name"] != selected
                    and score >= thresholds["needs_skill"]
                ),
            )
            also_selected = [name for _score, _index, name in extras][: config.max_preloaded_skills - 1]
            base.update(
                {
                    "stage2_offered_count": len(rows),
                    "stage2_local_nominee_count": local_nominees,
                    "detail_trimmed_count": trimmed,
                }
            )
            if plan.snippets is None:
                base["detail_withheld_count"] = withheld
                base["detail_sent_count"] = sum(
                    1 for row in rows if "description" in row or "excerpt" in row
                )
            return _finish(
                base, calls, started, rounds,
                selected=selected, reasons=reasons, needs=needs,
                policy=SHORTLIST_POLICY_TWO_STAGE,
                probabilities={name: value for name, value in probabilities.items() if name != _SKILL_NONE},
                confidence=confidence,
                also_selected=also_selected,
            )


def _finish(
    base: dict[str, Any],
    calls: list[dict[str, Any]],
    started: float,
    rounds: int,
    *,
    selected: str | None,
    reasons: list[str],
    needs: float | None,
    policy: str,
    probabilities: Mapping[str, float] | None = None,
    confidence: float = 0.0,
    also_selected: Sequence[str] = (),
) -> dict[str, Any]:
    probabilities = dict(probabilities or {})
    aggregate = _aggregate_metadata(calls)
    last = calls[-1] if calls else {}
    return {
        "status": "selected" if selected is not None else "abstained",
        "selected": selected,
        "also_selected": list(also_selected),
        "abstention_reason": None if selected is not None else ";".join(reasons),
        "needs_skill_noul": needs,
        "needs_skill_probability": needs,
        "confidence": confidence,
        "winning_probability": probabilities.get(selected, 0.0) if selected else 0.0,
        "probabilities": probabilities,
        "shortlist_policy": policy,
        "request_rounds": rounds,
        # Provider time summed across requests; wall time reflects parallelism.
        "wall_latency_ms": round((time.perf_counter() - started) * 1000, 1),
        "model": last.get("model"),
        "request_id": last.get("request_id"),
        "latency_ms": last.get("latency_ms"),
        "usage": last.get("usage") or {},
        **base,
        **aggregate,
    }
