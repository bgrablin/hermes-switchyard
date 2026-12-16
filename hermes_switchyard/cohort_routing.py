"""Opt-in cohort routing for parallel ``delegate_task`` calls.

When a ``delegate_task`` spawn carries 2 to 16 tasks and the active delegation backend is
``switchyard-cohort``, one bounded Jev batch reads each task's kind, depth, and ambiguity.
A local optimizer then picks one configured route per task, trading the cohort's join time
against cost and repair risk. Only bounded goal and context text that the local scan and
redaction leave unchanged is sent. Tool arguments are never changed, and any miss returns
the default delegation route.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping
from typing import Any

from .client import request_budget_scope
from .egress_redaction import redact_for_jev
from .host_compat import host_attr
from .reasoning_effort_adapter import _effort_scan_reason
from .session_disposal import DeletedSessions

NAME = "switchyard-cohort"
MAX_COHORT_TASKS = 16
MAX_ROUTES = 8
MAX_GOAL_CHARS = 400
MAX_CONTEXT_CHARS = 240
ROUTE_KEYS = frozenset({
    "model", "provider", "base_url", "api_key", "api_mode", "request_overrides",
    "reasoning_effort", "service_tier", "fallback_providers", "profile", "label",
})
TIERS = {"fast": (0.35, 0.25, 12.0), "balanced": (0.68, 0.60, 28.0), "deep": (1.0, 1.0, 55.0)}
KINDS = {
    "extract": ("Look up, collect, or summarize existing information", 0.1),
    "implement": ("Write or change code or content to a known spec", 0.55),
    "diagnose": ("Find the cause of a failure or unexpected behavior", 0.75),
    "evaluate": ("Review, compare, or judge work against criteria", 0.4),
    "mixed": ("Several of the above, or unclear", 0.6),
}
DEPTH_CRITERIA = [
    "Trivial: a lookup or mechanical step",
    "Routine: a few straightforward steps",
    "Involved: multi-step reasoning across several files or sources",
    "Hard: deep reasoning, subtle trade-offs, or open-ended design",
]
AMBIGUOUS = (
    "Does this task have high ambiguity, open-ended design risk, or high repair cost "
    "if routed to a weaker/faster model?"
)
BASE_FAILURE = 0.05
LAMBDA_COST, MU_REPAIR, GAMMA_AFFINITY = 0.25, 1.5, 0.1
EWMA_ALPHA = 0.3
MAX_PLANS = 128
PLAN_TTL_SECONDS = 60.0
_UNSCORED_STATUSES = frozenset({"interrupted", "cancelled"})


def _number(value: Any, low: float, high: float) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and low <= value <= high:
        return float(value)
    return None


def _digest(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, default=str).encode("utf-8")).hexdigest()[:16]


def _default_route(config: Any) -> dict[str, Any]:
    if not isinstance(config, Mapping):
        return {}
    route = {k: v for k, v in config.items() if k in ROUTE_KEYS and k != "service_tier" and v is not None}
    if route.get("profile"):
        return {k: route[k] for k in ("profile", "label") if k in route}
    return route


def _load_delegation_config() -> Mapping[str, Any]:
    # The read-only loader skips a full-config deep copy; copy only the section we read.
    load_config = host_attr("hermes_cli.config", "load_config_readonly")
    if not callable(load_config):
        load_config = host_attr("hermes_cli.config", "load_config")
    config = load_config() if callable(load_config) else None
    section = config.get("delegation") if isinstance(config, Mapping) else None
    return copy.deepcopy(section) if isinstance(section, Mapping) else {}


def parse_routes(delegation: Any) -> list[dict[str, Any]]:
    """Return sanitized candidate routes with local priors from ``delegation.backends.<NAME>``."""
    backends = delegation.get("backends") if isinstance(delegation, Mapping) else None
    own = backends.get(NAME) if isinstance(backends, Mapping) else None
    entries = own.get("routes") if isinstance(own, Mapping) else None
    routes: list[dict[str, Any]] = []
    for slot, entry in enumerate(entries if isinstance(entries, list) else []):
        if not isinstance(entry, Mapping) or len(routes) >= MAX_ROUTES:
            continue
        route = {k: v for k, v in entry.items() if k in ROUTE_KEYS and v is not None}
        if route.get("profile"):
            route = {k: route[k] for k in ("profile", "label") if k in route}
        if not route:
            continue
        tier = entry.get("tier") if entry.get("tier") in TIERS else "balanced"
        capability, cost, latency = TIERS[tier]
        cap = _number(entry.get("capability"), 0.0, 1.0)
        weight = _number(entry.get("cost_weight"), 1e-6, 1e6)
        seconds = _number(entry.get("latency_s"), 1e-3, 86_400.0)
        capability = capability if cap is None else cap
        cost = cost if weight is None else weight
        latency = latency if seconds is None else seconds
        key = _digest(slot, tier, {k: v for k, v in route.items() if k != "api_key"})
        routes.append({"route": route, "key": key, "capability": capability, "cost": cost, "latency": latency})
    return routes


def difficulty(kind: str, depth: float, ambiguous: float) -> float:
    return min(1.0, max(0.0, 0.45 * depth + 0.35 * ambiguous + 0.2 * KINDS[kind][1]))


def optimize(tasks: list[tuple[float, str]], routes: list[dict[str, Any]], passes: int = 4) -> list[int]:
    """Pick one route index per ``(difficulty, context_digest)`` task, minimizing the cohort objective."""
    norm = max(r["latency"] for r in routes)
    buckets: dict[str, list[int]] = {}
    for i, (_, ctx_key) in enumerate(tasks):
        if ctx_key:
            buckets.setdefault(ctx_key, []).append(i)
    groups = [members for members in buckets.values() if len(members) > 1]

    def cell(d: float, r: dict[str, Any]) -> tuple[float, float, float]:
        p_repair = min(1.0, r["failure"] + (1 - r["failure"]) * min(1.0, 2.0 * max(0.0, d - r["capability"])))
        return r["latency"] * (0.5 + d) * (1 + p_repair) / norm, r["cost"] * (0.5 + d), p_repair

    table = [[cell(d, r) for r in routes] for d, _ in tasks]

    def objective(pick: list[int]) -> float:
        cells = [table[i][r] for i, r in enumerate(pick)]
        scatter = sum(len({pick[i] for i in members}) - 1 for members in groups)
        return (max(c[0] for c in cells) + LAMBDA_COST * sum(c[1] for c in cells)
                + MU_REPAIR * sum(c[2] for c in cells) + GAMMA_AFFINITY * scatter)

    pick = [min(range(len(routes)), key=lambda r, i=i: (sum(
        (table[i][r][0], LAMBDA_COST * table[i][r][1], MU_REPAIR * table[i][r][2])), r)) for i in range(len(tasks))]
    best = objective(pick)
    for _ in range(passes):
        improved = False
        for i in range(len(tasks)):
            for r in range(len(routes)):
                if r == pick[i]:
                    continue
                trial = [*pick[:i], r, *pick[i + 1:]]
                score = objective(trial)
                if score < best - 1e-9:
                    pick, best, improved = trial, score, True
        if not improved:
            break
    return pick


class CohortRouter:
    """Delegation provider, ``tool_execution`` middleware, and passive subagent observers."""

    def __init__(
        self,
        client_factory: Callable[[], Any],
        *,
        enabled: Callable[[], bool] = lambda: True,
        delegation_config_loader: Callable[[], Mapping[str, Any]] = _load_delegation_config,
        deadline_seconds: float = 0.8,
        clock: Callable[[], float] = time.monotonic,
        deleted_sessions: DeletedSessions | None = None,
    ) -> None:
        self.client_factory = client_factory
        self.enabled = enabled
        self.delegation_config_loader = delegation_config_loader
        self.deadline_seconds = min(2.0, max(0.1, float(deadline_seconds)))
        self.clock = clock
        self._lock = threading.Lock()
        # Batches dispatching on this thread; routes resolved here only ever use their own plan.
        self._local = threading.local()
        # (task index, goal+context digest) -> planned routes of in-flight batches, process-wide so a
        # provider called from another thread (``plugins.isolation: host``) still finds its plan.
        self._plans: OrderedDict[
            tuple[int, str], deque[tuple[object, tuple[str, str], dict[str, Any], str | None, float, float]]
        ] = OrderedDict()
        self._pending: OrderedDict[tuple[str, str, str], deque[tuple[object, str | None, float]]] = OrderedDict()
        self._active: OrderedDict[str, tuple[str, float, str]] = OrderedDict()
        self._observed: OrderedDict[str, list[float]] = OrderedDict()
        self._retired_sessions = deleted_sessions or DeletedSessions()
        self._counters = dict.fromkeys(("batches_routed", "tasks_routed", "bypassed", "jev_errors", "observations"), 0)

    def dispose_sessions(self, session_ids: frozenset[str]) -> None:
        """Drop pending/active cohort routing state for deleted sessions while retaining route stats."""
        with self._lock:
            self._retired_sessions.update(session_ids)
            for key, entries in list(self._plans.items()):
                kept = deque((item for item in entries if item[1][0] not in session_ids), maxlen=entries.maxlen)
                if kept:
                    self._plans[key] = kept
                else:
                    del self._plans[key]
            for pending_key in [k for k in self._pending if k[0] in session_ids]:
                self._pending.pop(pending_key, None)
            for child_sid in [
                cid for cid, entry in self._active.items() if cid in session_ids or entry[2] in session_ids
            ]:
                self._active.pop(child_sid, None)

    def _count(self, name: str, amount: int = 1) -> None:
        with self._lock:
            self._counters[name] += amount

    def status(self) -> dict[str, Any]:
        try:
            enabled = bool(self.enabled())
        except Exception:  # status never raises
            enabled = False
        with self._lock:
            return {"enabled": enabled, **self._counters, "routes_tracked": len(self._observed)}

    def provider(self, base: type) -> Any:
        router = self

        class SwitchyardCohortProvider(base):
            name = NAME
            display_name = "Switchyard Cohort"
            summary = ("Route parallel delegate_task cohorts with one bounded Jev call minimizing "
                       "join time, cost, and repair risk.")
            route_keys = ("tier", "capability", "cost_weight", "latency_s")

            def route_task(self, task: Any, config: Any) -> dict[str, Any]:
                return router.route_task(task, config)

        return SwitchyardCohortProvider()

    def _purge_expired_locked(self, now: float) -> None:
        for key, entries in list(self._plans.items()):
            kept = deque(item for item in entries if item[5] > now)
            if kept:
                self._plans[key] = kept
            else:
                del self._plans[key]

    def _take_plan(self, index: Any, digest: str) -> tuple[Any, ...] | None:
        """Pop this task's planned route: the current thread's batch, else the oldest live one."""
        stack = getattr(self._local, "stack", None)
        own = stack[-1] if stack else None
        with self._lock:
            self._purge_expired_locked(self.clock())
            entries = self._plans.get((index, digest)) if isinstance(index, int) else None
            if not entries:
                return None
            for position, item in enumerate(entries):
                if own is None or item[0] is own:
                    del entries[position]
                    if not entries:
                        del self._plans[(index, digest)]
                    return item
        return None

    def route_task(self, task: Any, config: Any) -> dict[str, Any]:
        try:
            index, goal = task.get("index"), task.get("goal")
            hit = self._take_plan(index, _digest(goal, task.get("context")))
            if hit is None:
                return _default_route(config)
            batch, scope, route, obs_key, task_difficulty, _ = hit
            pending_key = (scope[0], scope[1], _digest(goal))
            with self._lock:
                if scope[0] and scope[0] in self._retired_sessions:
                    return dict(route)
                entries = self._pending.setdefault(pending_key, deque(maxlen=MAX_COHORT_TASKS))
                if obs_key is None or any(existing_key != obs_key for _, existing_key, _ in entries):
                    entries = deque(((b, None, d) for b, _, d in entries), maxlen=MAX_COHORT_TASKS)
                    entries.append((batch, None, task_difficulty))
                    self._pending[pending_key] = entries
                else:
                    entries.append((batch, obs_key, task_difficulty))
                self._pending.move_to_end(pending_key)
                while len(self._pending) > 128:
                    self._pending.popitem(last=False)
            return dict(route)
        except Exception:  # fail open to the default route
            return _default_route(config)

    def tool_execution(
        self,
        tool_name: Any = "",
        args: Any = None,
        next_call: Any = None,
        session_id: Any = None,
        turn_id: Any = None,
        **_kwargs: Any,
    ) -> Any:
        if tool_name != "delegate_task":
            return next_call(args)
        batch = object()
        scope = (
            session_id if isinstance(session_id, str) else "",
            turn_id if isinstance(turn_id, str) else "",
        )
        with self._lock:
            session_retired = bool(scope[0] and scope[0] in self._retired_sessions)
        if session_retired:
            plan = None
        else:
            try:
                plan = self._plan(args)
            except Exception:
                # Planning failures fall through to stock tool execution.
                plan = None
        if plan is None:
            self._count("bypassed")
        else:
            with self._lock:
                if scope[0] and scope[0] in self._retired_sessions:
                    plan = None
                else:
                    now = self.clock()
                    self._purge_expired_locked(now)
                    for index, (digest, route, obs_key, task_difficulty) in plan.items():
                        self._plans.setdefault((index, digest), deque()).append(
                            (batch, scope, route, obs_key, task_difficulty, now + PLAN_TTL_SECONDS))
                        self._plans.move_to_end((index, digest))
                    while len(self._plans) > MAX_PLANS:
                        self._plans.popitem(last=False)
        stack = self._local.__dict__.setdefault("stack", [])
        stack.append(batch)
        try:
            return next_call(args)
        finally:
            stack.pop()
            if plan is not None:
                with self._lock:
                    self._drop_batch(self._plans, batch)
                    self._drop_batch(self._pending, batch)

    @staticmethod
    def _drop_batch(store: OrderedDict[Any, deque[tuple[Any, ...]]], batch: object) -> None:
        for key, entries in list(store.items()):
            kept = deque((item for item in entries if item[0] is not batch), maxlen=entries.maxlen)
            if kept:
                store[key] = kept
            else:
                del store[key]

    def _plan(self, args: Any) -> dict[int, tuple[str, dict[str, Any], str | None, float]] | None:
        if not isinstance(args, Mapping) or not self.enabled() or args.get("action") not in (None, "", "spawn"):
            return None
        tasks = args.get("tasks")
        if not isinstance(tasks, list) or not 2 <= len(tasks) <= MAX_COHORT_TASKS:
            return None
        if not all(isinstance(task, Mapping) for task in tasks):
            return None
        delegation = self.delegation_config_loader()
        if not isinstance(delegation, Mapping) or delegation.get("backend") != NAME:
            return None
        routes = parse_routes(delegation)
        if len(routes) < 2:
            return None
        items = [self._sanitize(task) for task in tasks]
        if any(item is None for item in items) or not self.enabled():
            return None
        signals = self._ask(items)
        if signals is None:
            self._count("jev_errors")
            return None
        with self._lock:
            for route in routes:
                seen = self._observed.get(route["key"])
                weight = seen[2] / (seen[2] + 3) if seen else 0.0
                route["latency"] = (1 - weight) * route["latency"] + weight * (seen[0] if seen else 0.0)
                route["failure"] = (1 - weight) * BASE_FAILURE + weight * (seen[1] if seen else 0.0)
        context_keys = [_digest(t.get("context")) if t.get("context") else "" for t in tasks]
        pick = optimize(list(zip(signals, context_keys)), routes)
        goal_routes: dict[str, set[str]] = {}
        for task, r in zip(tasks, pick):
            goal_routes.setdefault(_digest(task.get("goal")), set()).add(routes[r]["key"])
        plan = {
            i: (
                _digest(task.get("goal"), task.get("context")),
                routes[r]["route"],
                routes[r]["key"] if len(goal_routes[_digest(task.get("goal"))]) == 1 else None,
                signals[i],
            )
            for i, (task, r) in enumerate(zip(tasks, pick))
        }
        with self._lock:
            self._counters["batches_routed"] += 1
            self._counters["tasks_routed"] += len(tasks)
        return plan

    @staticmethod
    def _sanitize(task: Mapping[str, Any]) -> dict[str, str] | None:
        item: dict[str, str] = {}
        for field, limit in (("goal", MAX_GOAL_CHARS), ("context", MAX_CONTEXT_CHARS)):
            raw = task.get(field)
            if raw is None or raw == "":
                continue
            if not isinstance(raw, str) or _effort_scan_reason(raw) is not None:
                return None
            redacted, reason = redact_for_jev(raw)
            # A masked secret or personal value keeps the whole cohort local.
            if redacted is None or reason is not None or redacted != raw:
                return None
            item[field] = " ".join(redacted.split())[:limit]
        return item if item.get("goal") else None

    def _ask(self, items: list[dict[str, str]]) -> list[float] | None:
        questions: dict[str, dict[str, Any]] = {}
        for i in range(len(items)):
            questions[f"kind_{i}"] = {"type": "choice", "instructions": f"What kind of work is task {i}?",
                                      "criteria": {kind: spec[0] for kind, spec in KINDS.items()}}
            questions[f"depth_{i}"] = {"type": "score", "instructions": f"How much reasoning depth does task {i} need?",
                                       "criteria": list(DEPTH_CRITERIA)}
            questions[f"ambiguous_{i}"] = {"type": "noul", "instructions": f"Task {i}: {AMBIGUOUS}",
                                           "criteria": {"true": "Yes", "false": "No"}}
        state = {"cohort": [{"task": i, **item} for i, item in enumerate(items)]}
        client = None
        try:
            client = self.client_factory()
            if not self.enabled():
                return None
            with request_budget_scope(client, max_requests=1, deadline_seconds=self.deadline_seconds):
                response = client.decide(state, questions, public_or_sanitized_data_ack=True)
            answers = response.get("answers")
            signals = []
            for i in range(len(items)):
                kind = answers[f"kind_{i}"].get("choice")
                depth = _number(answers[f"depth_{i}"].get("score"), 0, 3)
                ambiguous = _number(answers[f"ambiguous_{i}"].get("noul"), 0.0, 1.0)
                if kind not in KINDS or depth is None or ambiguous is None:
                    return None
                signals.append(difficulty(kind, depth / 3.0, ambiguous))
            return signals
        except Exception:  # timeout, transport, or malformed answers fail open
            return None
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:  # cleanup cannot change the route
                    pass

    def on_subagent_start(
        self,
        child_session_id: Any = None,
        child_goal: Any = None,
        parent_session_id: Any = None,
        parent_turn_id: Any = None,
        **_kwargs: Any,
    ) -> None:
        if not isinstance(child_session_id, str) or not child_session_id:
            return None
        parent_sid = parent_session_id if isinstance(parent_session_id, str) else ""
        pending_key = (
            parent_sid,
            parent_turn_id if isinstance(parent_turn_id, str) else "",
            _digest(child_goal),
        )
        with self._lock:
            if child_session_id in self._retired_sessions or (parent_sid and parent_sid in self._retired_sessions):
                return None
            pending = self._pending.get(pending_key)
            if pending:
                _, obs_key, task_difficulty = pending.popleft()
                if not pending:
                    del self._pending[pending_key]
                if obs_key is not None:
                    self._active[child_session_id] = (obs_key, task_difficulty, parent_sid)
                    while len(self._active) > 256:
                        self._active.popitem(last=False)
        return None

    def on_subagent_stop(self, child_session_id: Any = None, child_status: Any = None,
                         duration_ms: Any = None, **_kwargs: Any) -> None:
        seconds = _number(duration_ms, 0, 86_400_000)
        with self._lock:
            active = self._active.pop(child_session_id, None) if isinstance(child_session_id, str) else None
            # An interrupted or cancelled child says nothing about its route.
            if active is None or seconds is None or child_status in _UNSCORED_STATUSES \
                    or _kwargs.get("exit_reason") in _UNSCORED_STATUSES:
                return None
            key, task_difficulty, _parent_sid = active
            # Store the route's base latency: the optimizer scales it by (0.5 + difficulty) per task.
            latency = seconds / 1000.0 / (0.5 + task_difficulty)
            exit_reason = _kwargs.get("exit_reason")
            failed = float(
                child_status != "completed"
                or exit_reason in {"max_iterations", "truncated", "invalid_output", "timeout"}
                or _kwargs.get("truncated") is True
            )
            seen = self._observed.get(key)
            if seen is None:
                self._observed[key] = [latency, failed, 1]
            else:
                seen[0] += EWMA_ALPHA * (latency - seen[0])
                seen[1] += EWMA_ALPHA * (failed - seen[1])
                seen[2] = min(seen[2] + 1, 1000)
            self._observed.move_to_end(key)
            while len(self._observed) > 64:
                self._observed.popitem(last=False)
            self._counters["observations"] += 1
        return None


def register_cohort_router(ctx: Any, router: CohortRouter) -> bool:
    """Register cohort routing when this Hermes offers the delegation provider and middleware seams."""
    registrar = getattr(ctx, "register_delegation_provider", None)
    middleware_registrar = getattr(ctx, "register_middleware", None)
    if not callable(registrar) or not callable(middleware_registrar):
        return False
    base = host_attr("agent.delegation_provider", "DelegationProvider")
    if not isinstance(base, type):
        return False
    registrar(router.provider(base))
    middleware_registrar("tool_execution", router.tool_execution)
    if callable(getattr(ctx, "register_hook", None)):
        ctx.register_hook("subagent_start", router.on_subagent_start)
        ctx.register_hook("subagent_stop", router.on_subagent_stop)
    return True
