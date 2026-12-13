"""Read-only, closed-schema summary of retained Switchyard observations."""
from __future__ import annotations

import json
import math
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from . import cache_locked_compaction as compaction
from . import predictive_projection, receipt_history, receipt_state, tool_history
from .automatic import _active_hermes_home
from .receipt_output import Display
from .reasoning_effort_adapter import (
    EFFORT_MODES,
    HERMES_REASONING_EFFORTS,
    EFFORT_HISTORY_FILE_NAME,
    EFFORT_HISTORY_MAX_BYTES,
    EFFORT_HISTORY_MAX_RECORDS,
    read_effort_history,
    is_effort_window_truncated,
)

SCHEMA_VERSION = 1
COVERAGE = (
    "This report covers retained receipts, not all Hermes turns or Jev calls. "
    "Omitted bytes measure local payload reduction only. Provider-reported amounts exclude "
    "compaction and other uncosted work. Total spend, token savings and task outcomes are unknown."
)
_EFFORT_FIELDS = frozenset({
    "schema", "recorded_at", "session_id", "turn_id", "model", "mode", "requested",
    "sent", "cap", "reason_code", "jev_called", "jev_latency_ms", "confidence",
    "stakes", "stuck",
})
# Accounting fields newer records may carry.
_OPTIONAL_EFFORT_FIELDS = frozenset({
    "jev_provider", "jev_usage", "jev_cost_usd", "cache_read_input_tokens",
    "cache_creation_input_tokens",
})


def _profile_data_dir() -> Path | None:
    # Hermes' plugin_data_dir() creates directories, even on a lookup.
    home = _active_hermes_home()
    if home is None or not tool_history._is_safe_directory(home / "plugin-data"):
        return None
    return home / "plugin-data" / receipt_state.PLUGIN_NAME


def _read_source(
    directory: Path | None, filename: str, reader: Callable[..., list[dict[str, Any]]],
    max_records: int, max_bytes: int, start: str, end: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Read one bounded history and distinguish missing, empty and incomplete coverage."""
    source: dict[str, Any] = {"state": "unavailable", "first_recorded_at": None, "last_recorded_at": None}
    if directory is None or not tool_history._is_safe_directory(directory):
        return source, []
    path = directory / filename
    try:
        info = path.lstat()
        if not tool_history._is_safe_regular_file(info):
            return source, []
        with path.open("rb") as handle:
            handle.read(1)
        retained = reader(data_dir=directory)
        if filename == EFFORT_HISTORY_FILE_NAME:
            retained = [r for r in retained if _valid_effort_record(r)]
        lines = receipt_history._read_lines(path, max_bytes)
        current = path.lstat()
    except OSError:
        return source, []
    changed = (current.st_ino, current.st_size, current.st_mtime_ns) != (info.st_ino, info.st_size, info.st_mtime_ns)
    limit = max_bytes if filename == receipt_history.HISTORY_FILE_NAME else max_bytes - max_bytes // 8
    partial = (changed or info.st_size >= limit or len(retained) >= max_records
               or len(lines) != len(retained) or (info.st_size and not lines))
    # All five readers validate the fixed-width UTC timestamps.
    records = [r for r in retained if start <= r["recorded_at"] <= end]
    stamps = [r["recorded_at"] for r in records]
    source.update(state="partial" if partial else "available",
                  first_recorded_at=min(stamps, default=None), last_recorded_at=max(stamps, default=None))
    if filename == EFFORT_HISTORY_FILE_NAME:
        source["truncated"] = is_effort_window_truncated(
            len(retained), sum(r["recorded_at"] >= start for r in retained), info.st_size
        )
    return source, records


def _valid_effort_record(record: dict[str, Any]) -> bool:
    """The existing reader checks timestamps; constrain fields used in aggregates."""
    if (not _EFFORT_FIELDS <= set(record) <= _EFFORT_FIELDS | _OPTIONAL_EFFORT_FIELDS
            or type(record.get("schema")) is not int or record["schema"] != 1):
        return False
    if "jev_provider" in record and record["jev_provider"] not in ("openrouter", "typesafe"):
        return False
    if "jev_usage" in record and not isinstance(record["jev_usage"], dict):
        return False
    for key in ("jev_cost_usd", "cache_read_input_tokens", "cache_creation_input_tokens"):
        if key in record and receipt_state.finite_nonnegative(record[key], default=-1.0) < 0:
            return False
    mode = record.get("mode")
    if mode is not None and (type(mode) is not str or mode not in EFFORT_MODES):
        return False
    session_value = record.get("session_id")
    if session_value is not None and receipt_history.sanitize_session_id(session_value) != session_value:
        return False
    turn_value = record.get("turn_id")
    if turn_value is not None and receipt_history.sanitize_turn_id(turn_value) != turn_value:
        return False
    levels = set(HERMES_REASONING_EFFORTS)
    for key in ("cap", "sent"):
        value = record.get(key)
        if value is not None and (type(value) is not str or value not in levels):
            return False
    if type(record.get("jev_called")) is not bool:
        return False
    latency = record.get("jev_latency_ms")
    if latency is not None:
        if type(latency) not in (int, float):
            return False
        try:
            if not math.isfinite(float(latency)) or latency < 0:
                return False
        except (OverflowError, ValueError):
            return False
    return True


def _recorded_hosted_cost(receipt: dict[str, Any]) -> float | None:
    """Return a finite non-negative cost for completed hosted turns, otherwise None."""
    if (
        receipt.get("hosted_succeeded") is not True
        or receipt.get("hosted_error") is not None
        or receipt.get("terminal_state") not in {"hosted_selection", "hosted_abstention"}
    ):
        return None
    usage = receipt.get("total_usage")
    if not isinstance(usage, dict):
        return None
    cost = usage.get("cost")
    if type(cost) not in (int, float):
        return None
    try:
        numeric = float(cost)
    except (OverflowError, ValueError):
        return None
    return numeric if math.isfinite(numeric) and numeric >= 0 else None


def _sum_finite_costs(costs: list[float]) -> float | None:
    """Sum recorded finite costs without float addition drift or JSON-invalid overflow."""
    total = Decimal(0)
    try:
        for cost in costs:
            total += Decimal(str(cost))
        numeric = float(total)
    except (InvalidOperation, OverflowError, ValueError):
        return None
    return numeric if math.isfinite(numeric) else None


def _is_hosted_routing_turn(receipt: dict[str, Any]) -> bool:
    """Return whether a routing receipt attempted or made at least one hosted request."""
    request_count = receipt.get("request_count")
    return receipt.get("hosted_attempted") is True or (
        type(request_count) is int and request_count > 0
    )


def _build_recorded_cost(
    receipts: list[dict[str, Any]],
    *,
    routing_status: str,
    routing_n: int,
    effort_records: list[dict[str, Any]],
    effort_status: str,
    tool_records: list[dict[str, Any]],
    tool_status: str,
) -> dict[str, Any]:
    """Summarize provider-reported cost from retained histories without guessing zeros."""
    if effort_status == "unavailable" or (effort_status == "partial" and not effort_records):
        uncosted_effort_jev_calls: int | None = None
        uncosted_effort_jev_calls_status = "unknown"
        effort_costs: list[float] = []
    else:
        effort_costs = [
            float(record["jev_cost_usd"]) for record in effort_records
            if record.get("jev_called") is True and "jev_cost_usd" in record
        ]
        uncosted_effort_jev_calls = (
            sum(record.get("jev_called") is True for record in effort_records) - len(effort_costs)
        )
        uncosted_effort_jev_calls_status = "partial" if effort_status == "partial" else "observed"
    if effort_costs:
        effort_jev_cost: float | None = _sum_finite_costs(effort_costs)
    elif effort_status == "available" and uncosted_effort_jev_calls == 0:
        effort_jev_cost = 0.0
    else:
        effort_jev_cost = None
    effort_fields = {
        "effort_jev_cost": effort_jev_cost,
        "costed_effort_jev_calls": len(effort_costs) if uncosted_effort_jev_calls is not None else None,
    }

    if tool_status == "unavailable" or (tool_status == "partial" and not tool_records):
        uncosted_tool_calls: int | None = None
        uncosted_tool_calls_status = "unknown"
        tool_costs: list[float] = []
        complete_costed_tools = 0
        incomplete_cost_tools = 0
    else:
        hosted_tools = [
            r
            for r in tool_records
            if int(r.get("request_count") or 0) > 0 or r.get("cost_incomplete") is True
        ]
        complete_costed_tools = sum(
            1
            for r in hosted_tools
            if r.get("cost") is not None and not r.get("cost_incomplete")
        )
        # Every flagged call counts, with or without a known partial subtotal,
        # so this matches tool_history.tool_stats()["incomplete_cost_calls"].
        incomplete_cost_tools = sum(1 for r in hosted_tools if r.get("cost_incomplete") is True)
        tool_costs = [float(r["cost"]) for r in hosted_tools if r.get("cost") is not None]
        uncosted_tool_calls = len(hosted_tools) - complete_costed_tools
        uncosted_tool_calls_status = (
            "partial" if tool_status == "partial" or incomplete_cost_tools > 0 else "observed"
        )
    if tool_costs:
        explicit_tool_jev_cost: float | None = _sum_finite_costs(tool_costs)
    elif tool_status == "available" and uncosted_tool_calls == 0:
        explicit_tool_jev_cost = 0.0
    else:
        explicit_tool_jev_cost = None
    tool_fields = {
        "explicit_tool_jev_cost": explicit_tool_jev_cost,
        "costed_explicit_tool_calls": complete_costed_tools if uncosted_tool_calls is not None else None,
        "incomplete_explicit_tool_calls": incomplete_cost_tools if uncosted_tool_calls is not None else None,
        "uncosted_explicit_tool_calls": uncosted_tool_calls,
        "uncosted_explicit_tool_calls_status": uncosted_tool_calls_status,
    }

    if routing_status == "unavailable" or (routing_status == "partial" and routing_n == 0):
        return {
            "value": None,
            "status": "unknown",
            "n": 0,
            "hosted_turns": None,
            "costed_hosted_turns": None,
            "unknown_cost_turns": None,
            "uncosted_effort_jev_calls": uncosted_effort_jev_calls,
            "uncosted_effort_jev_calls_status": uncosted_effort_jev_calls_status,
            **effort_fields,
            **tool_fields,
            "scope": "automatic_skill_routing_receipts",
            "unit": "provider_reported",
        }
    hosted = [receipt for receipt in receipts if _is_hosted_routing_turn(receipt)]
    hosted_turns = len(hosted)
    known_costs = [
        cost
        for receipt in hosted
        if (cost := _recorded_hosted_cost(receipt)) is not None
    ]
    costed_hosted_turns = len(known_costs)
    unknown_cost_turns = hosted_turns - costed_hosted_turns
    if hosted_turns == 0:
        value: float | None = 0.0
        status = "partial" if routing_status == "partial" else "observed"
    elif costed_hosted_turns == 0:
        value = None
        status = "unknown"
    else:
        total = _sum_finite_costs(known_costs)
        if total is None:
            value = None
            status = "unknown"
        else:
            value = total
            if unknown_cost_turns > 0:
                status = "partial"
            else:
                status = "partial" if routing_status == "partial" else "observed"
    return {
        "value": value,
        "status": status,
        "n": routing_n,
        "hosted_turns": hosted_turns,
        "costed_hosted_turns": costed_hosted_turns,
        "unknown_cost_turns": unknown_cost_turns,
        "uncosted_effort_jev_calls": uncosted_effort_jev_calls,
        "uncosted_effort_jev_calls_status": uncosted_effort_jev_calls_status,
        **effort_fields,
        **tool_fields,
        "scope": "automatic_skill_routing_receipts",
        "unit": "provider_reported",
    }


def _format_cost_value(value: float | None) -> str:
    """Format recorded provider cost without rounding tiny non-zero spend to zero."""
    if value is None or not math.isfinite(value):
        return "unknown"
    if value == 0:
        return "0"
    if 0 < value < 0.000001:
        return "<0.000001"
    return f"{value:.6f}".rstrip("0").rstrip(".")


def build_report(*, days: int = 7, data_dir: Path | None = None, plugin_registered: bool = False,
                 now: datetime | None = None, effort_adapter: str = "unknown") -> dict[str, Any]:
    """Build a local report without changing receipt files or consulting a provider."""
    moment = (now or datetime.now(timezone.utc)).replace(microsecond=0)
    start = receipt_history.format_timestamp(moment - timedelta(days=days))
    end = receipt_history.format_timestamp(moment)
    directory = Path(data_dir).expanduser() if data_dir is not None else _profile_data_dir()

    def read(filename, reader, max_records, max_bytes):
        return _read_source(directory, filename, reader, max_records, max_bytes, start, end)

    routing_source, routing_records = read(
        receipt_history.HISTORY_FILE_NAME, receipt_history.read_history,
        receipt_history.DEFAULT_MAX_RECORDS, receipt_history.DEFAULT_MAX_BYTES,
    )
    effort_source, effort_records = read(
        EFFORT_HISTORY_FILE_NAME, read_effort_history, EFFORT_HISTORY_MAX_RECORDS, EFFORT_HISTORY_MAX_BYTES,
    )
    effort_source.setdefault("truncated", False)
    effort_source["adapter_here"] = (
        effort_adapter if effort_adapter in {"enabled", "disabled", "unavailable"} else "unknown"
    )
    projection_source, projection_records = read(
        predictive_projection.PROJECTION_HISTORY_FILENAME, predictive_projection.read_projection_history,
        predictive_projection.PROJECTION_HISTORY_MAX_RECORDS, predictive_projection.PROJECTION_HISTORY_MAX_BYTES,
    )
    tool_source, tool_records = read(
        tool_history.TOOL_HISTORY_FILENAME, tool_history.read_tool_history,
        tool_history.TOOL_HISTORY_MAX_RECORDS, tool_history.TOOL_HISTORY_MAX_BYTES,
    )
    compaction_source, compaction_records = read(
        compaction.COMPACTION_HISTORY_FILENAME,
        lambda data_dir: compaction.read_compaction_history(data_dir / compaction.COMPACTION_HISTORY_FILENAME),
        compaction.COMPACTION_HISTORY_MAX_RECORDS, compaction.COMPACTION_HISTORY_MAX_BYTES,
    )
    routing_status, effort_status = routing_source["state"], effort_source["state"]
    projection_status, tool_status = projection_source["state"], tool_source["state"]
    compaction_status = compaction_source["state"]
    totals = compaction.compute_compaction_stats(compaction_records)
    scoring = totals["scoring"]
    compaction_source.update(by_error_detail=scoring["by_error_detail"], by_payload_mode=scoring["by_payload_mode"])
    routing_n = len(routing_records)
    effort_n = len(effort_records)
    projection_n = len(projection_records)

    def count(value: int | None, n: int, source: str) -> dict[str, Any]:
        status = "unknown" if value is None else "partial" if source == "partial" else "observed"
        return {"count": value, "n": n, "status": status}

    receipts = [record["receipt"] for record in routing_records]
    hosted = [r for r in receipts if _is_hosted_routing_turn(r)]
    abstentions = [r for r in hosted if r["terminal_state"] == "hosted_abstention"]
    routing_source["abstention_gate_reasons"] = dict(sorted(Counter(
        reason for r in abstentions for reason in (r.get("hosted_gate") or {}).get("reasons", [])
    ).items()))
    observed = [r for r in abstentions if isinstance(r.get("model_skill_views"), list)]
    later_loads = [r for r in observed if r["model_skill_views"]]
    # A truncated list cannot establish that a later skill was absent.
    comparable_lists = [r for r in later_loads if r.get("offered_names")
                        and len(r["offered_names"]) == r["offered_count"]]
    outside = sum(
        any(not any(receipt_state.skill_names_match(name, view) for name in r["offered_names"])
            for view in r["model_skill_views"])
        for r in comparable_lists
    )
    selected = [r for r in receipts if r["selected"]]
    consumers = Counter(r.get("consumer_status") for r in selected)

    def routing_count(value: int, n: int) -> dict[str, Any]:
        return count(value if routing_status != "unavailable" else None, n, routing_status)

    # Only turns with an observed skill_view record can show a re-fetch.
    refetch_eligible = [receipt for receipt in receipts if "skill_refetched" in receipt]
    # History has already validated each persisted staging block.
    staging_observed = [receipt for receipt in receipts if isinstance(receipt.get("staging"), dict)]
    comparable: dict[tuple[str, str], bool] = {}
    levels = {name: index for index, name in enumerate(HERMES_REASONING_EFFORTS)}
    for record in effort_records:
        session, turn = record.get("session_id"), record.get("turn_id")
        cap, sent = record.get("cap"), record.get("sent")
        if (type(session) is str and type(turn) is str and session and turn
                and type(cap) is str and type(sent) is str and cap in levels and sent in levels):
            key = (session, turn)
            comparable[key] = comparable.get(key, False) or levels[sent] < levels[cap]
    effort_incomparable = effort_n > len(comparable) and any(
        not (type(r.get("session_id")) is str and type(r.get("turn_id")) is str
             and r.get("cap") in levels and r.get("sent") in levels)
        for r in effort_records
    )

    def compaction_count(value: int, n: int = len(compaction_records)) -> dict[str, Any]:
        known = compaction_status == "available" or compaction_records
        return count(value if known else None, n, compaction_status)

    latencies = [receipt["total_latency_ms"] for receipt in receipts
                 if receipt["hosted_attempted"] and receipt["request_count"] == 1
                 and receipt["total_latency_ms"] > 0]
    latencies.extend(record["jev_latency_ms"] for record in effort_records
                     if record.get("jev_called") is True and
                     type(record.get("jev_latency_ms")) in (int, float) and
                     record["jev_latency_ms"] >= 0)
    median = receipt_history._median(latencies) if routing_status != "unavailable" and effort_status != "unavailable" else None
    if median is None:
        latencies = []
    single_tools = [r for r in tool_records if r["request_count"] == 1 and (r["latency_ms"] or 0) > 0]

    def tool_latency(records: list[dict[str, Any]]) -> dict[str, Any]:
        value = receipt_history._median([float(r["latency_ms"]) for r in records])
        status = "unknown" if value is None else "partial" if tool_status == "partial" else "observed"
        return {"value": value, "n": len(records), "status": status}

    return {
        "schema_version": SCHEMA_VERSION,
        "plugin_state": "registered_here" if plugin_registered else "not_registered_here",
        "window": {"days": days, "from": start, "to": end},
        "coverage": COVERAGE,
        "sources": {
            "routing": routing_source,
            "effort": effort_source,
            "projection": projection_source,
            "tools": tool_source,
            "compaction": compaction_source,
        },
        "metrics": {
            "compaction_scoring_failures": compaction_count(scoring["failures"], scoring["attempts"]),
            "compaction_preflight_errors": compaction_count(scoring["preflight_errors"]),
            "compaction_batches_dropped": compaction_count(totals["batches_dropped"]),
            "extractive_compactions": compaction_count(totals["extractive_compactions"]),
            "fallback_compactions": compaction_count(totals["fallback_compactions"]),
            "observed_turns": routing_count(routing_n, routing_n),
            "skills_selected": routing_count(len(selected), routing_n),
            "skills_loaded": routing_count(sum(r.get("consumer_status") == "loaded"
                                               and r.get("skill_load_verified") is True for r in receipts), routing_n),
            "skills_deferred": routing_count(consumers["load_deferred"], len(selected)),
            "skill_load_failures": routing_count(consumers["load_failed"], len(selected)),
            "skills_setup_needed": routing_count(consumers["setup_needed"], len(selected)),
            "hosted_attempts": routing_count(len(hosted), routing_n),
            "hosted_successes": routing_count(sum(r["hosted_succeeded"] for r in hosted), len(hosted)),
            "hosted_abstentions_then_loaded": count(len(later_loads) if observed else None, len(observed), routing_status),
            "loads_outside_shortlist": count(outside if comparable_lists else None, len(comparable_lists), routing_status),
            "staged_skill_hits": count(
                sum(
                    receipt_state.staged_skill_hit(r, r["staging"]["mode"])
                    for r in staging_observed
                ) if routing_status != "unavailable" and staging_observed else None,
                len(staging_observed), routing_status,
            ),
            "below_cap_turns": count(sum(comparable.values()) if effort_status != "unavailable" and
                                     (comparable or not effort_n and effort_status == "available") else None,
                                     len(comparable), "partial" if effort_incomparable else effort_status),
            "skills_refetched": count(sum(r["skill_refetched"] is True for r in refetch_eligible)
                                      if routing_status != "unavailable" and refetch_eligible else None,
                                      len(refetch_eligible), routing_status),
            "light_turn_bypasses": count(sum(r.get("bypass_reason") in {"trivial_turn", "light_no_skill"} for r in receipts) if routing_status != "unavailable" else None, routing_n, routing_status),
            "hosted_failures": count(sum(r["terminal_state"] in {"hosted_failure", "hosted_failure_local_fallback"} for r in receipts) if routing_status != "unavailable" else None, routing_n, routing_status),
            "hosted_abstentions": routing_count(len(abstentions), routing_n),
            "projection_hits": count(
                sum(r["outcome"] == "projected" for r in projection_records)
                if projection_status != "unavailable" else None,
                projection_n, projection_status,
            ),
            "projection_errors": count(
                sum(r["outcome"] == "miss_error" for r in projection_records)
                if projection_status != "unavailable" else None,
                projection_n, projection_status,
            ),
            "projection_omitted_bytes": count(
                sum(r["saved_bytes"] for r in projection_records if r["outcome"] == "projected")
                if projection_status != "unavailable" else None,
                projection_n, projection_status,
            ),
            "jev_calls": count((sum(r["request_count"] for r in receipts)
                                + sum(r.get("jev_called") is True for r in effort_records))
                               if routing_status != "unavailable" and effort_status != "unavailable" else None,
                               routing_n + effort_n, "partial" if "partial" in {routing_status, effort_status} else
                               "available" if routing_status == effort_status == "available" else "unavailable"),
            "median_latency_ms": {"value": median, "n": len(latencies),
                                  "status": "partial" if median is not None and "partial" in {routing_status, effort_status} else
                                  "observed" if median is not None else "unknown"},
            "explicit_tool_median_latency_ms": tool_latency(single_tools),
            "costed_explicit_tool_median_latency_ms": tool_latency(
                [r for r in single_tools if r["cost"] is not None and not r.get("cost_incomplete")]
            ),
        },
        "recorded_cost": _build_recorded_cost(
            receipts,
            routing_status=routing_status,
            routing_n=routing_n,
            effort_records=effort_records,
            effort_status=effort_status,
            tool_records=tool_records,
            tool_status=tool_status,
        ),
    }


def _routing_lines(metrics: dict[str, Any], source: dict[str, Any]) -> list[str]:
    attempts = metrics["hosted_attempts"]["count"]
    if attempts is None:
        return ["Hosted routing · unknown", "Skill preloads · unknown"]
    if attempts:
        successes = metrics["hosted_successes"]["count"]
        abstained = metrics["hosted_abstentions"]["count"]
        lines = [f"Hosted routing · {successes}/{attempts} succeeded, "
                 f"{abstained}/{attempts} abstained ({abstained / attempts:.1%})"]
        reasons = source["abstention_gate_reasons"]
        if reasons:
            lines.append("  Gate reasons · " + ", ".join(f"{key} {n}" for key, n in reasons.items()))
        if abstained:
            for key, label in (
                ("hosted_abstentions_then_loaded", "Later model loads on observed abstentions"),
                ("loads_outside_shortlist", "Outside shortlist when fully recorded"),
            ):
                metric = metrics[key]
                rate = f"{metric['count']}/{metric['n']}" if metric["n"] else "unknown"
                lines.append(f"  {label} · {rate}")
    else:
        lines = ["Hosted routing · no attempts recorded"]
    turns = metrics["observed_turns"]["count"]
    loaded = metrics["skills_loaded"]["count"]
    if turns:
        lines.append(f"Verified preloads · {loaded}/{turns} turns ({loaded / turns:.1%})")
        lines.append(f"  Selected {metrics['skills_selected']['count']} · deferred {metrics['skills_deferred']['count']}, "
                     f"setup needed {metrics['skills_setup_needed']['count']}, failed {metrics['skill_load_failures']['count']}")
    else:
        lines.append("Verified preloads · no turns recorded")
    return lines


def _dashboard(report: dict[str, Any], display: Display) -> str:
    """Compact interactive view. All values come from the same validated report as JSON."""
    sources, metrics = report["sources"], report["metrics"]
    days = report["window"]["days"]
    lines = [display.title("Activity"), display.row(f"{days}d requested  ·  retained observations only")]
    partial = [key for key, source in sources.items() if source["state"] == "partial"]
    if partial:
        lines.append(display.row("Partial history  ·  " + ", ".join(partial), tone="33"))

    def count(key):
        return metrics[key]["count"]

    def rate(label, key, *, total=None, tone="36"):
        n = metrics[key]["n"] if total is None else total
        value = count(key)
        if n and value is not None:
            lines.append(display.rate(label, value, n, tone=tone))

    def breakdown(values):
        if values:
            lines.append(display.row("  ·  ".join(f"{key} {n}" for key, n in values.items())))

    scoring = metrics["compaction_scoring_failures"]
    lines.append(display.section("Compaction"))
    if scoring["count"] is None:
        lines.append(display.row("Scoring unavailable"))
    else:
        if scoring["n"]:
            rate("Scoring failures", "compaction_scoring_failures", tone="33" if scoring["count"] else "32")
            breakdown(sources["compaction"]["by_error_detail"])
            for mode, group in sources["compaction"]["by_payload_mode"].items():
                label = "Mode unrecorded" if mode == "unknown" else mode.replace("_", " ").capitalize()
                lines.append(display.row(f"{label:<16} {group['failures']}/{group['attempts']} failed"))
        else:
            lines.append(display.row("No scoring attempts"))
        lines.append(display.row(f"Setup errors {count('compaction_preflight_errors')}  ·  "
                                 f"Dropped batches {count('compaction_batches_dropped')}"))
        lines.append(display.row(f"Extractive {count('extractive_compactions')}  ·  Fallback {count('fallback_compactions')}"))

    turns, attempts = count("observed_turns"), count("hosted_attempts")
    lines.append(display.section("Skill routing"))
    if turns:
        lines.append(display.row(f"{turns} turns  ·  {count('skills_selected')} selected  ·  "
                                 f"{count('light_turn_bypasses')} light bypasses"))
        if attempts:
            rate("Hosted successes", "hosted_successes", tone="32")
            rate("Hosted abstentions", "hosted_abstentions", total=attempts)
            breakdown(sources["routing"]["abstention_gate_reasons"])
            if count("hosted_abstentions"):
                later = metrics["hosted_abstentions_then_loaded"]
                outside = metrics["loads_outside_shortlist"]
                loads = f"{later['count']}/{later['n']}" if later["n"] else "unknown"
                misses = f"{outside['count']}/{outside['n']}" if outside["n"] else "unknown"
                lines.append(display.row(f"Later model loads on observed abstentions  {loads}"))
                lines.append(display.row(f"Outside a fully recorded shortlist  {misses}"))
        else:
            lines.append(display.row("No hosted attempts recorded"))
        rate("Verified preloads", "skills_loaded", tone="32")
        lines.append(display.row(f"Setup needed {count('skills_setup_needed')}  ·  Deferred {count('skills_deferred')}  ·  "
                                 f"Failed {count('skill_load_failures')}"))
        rate("Staged hits", "staged_skill_hits")
        rate("Re-fetched", "skills_refetched")
    else:
        lines.append(display.row("Routing unavailable" if turns is None else "No routing turns recorded"))

    lines.append(display.section("Projection and effort"))
    projected = metrics["projection_hits"]
    if projected["n"]:
        lines.append(display.row(f"{projected['count']}/{projected['n']} projected  ·  "
                                 f"{count('projection_errors')} errors  ·  "
                                 f"{count('projection_omitted_bytes'):,} local bytes omitted"))
    else:
        lines.append(display.row("Projection unavailable" if projected["count"] is None else "No projection records"))
    lines.append(display.row(f"Adaptive effort here  ·  {sources['effort']['adapter_here']}"))
    rate("History below cap", "below_cap_turns")

    lines.append(display.section("Elapsed time · p50"))
    for label, key in (("Routing + effort", "median_latency_ms"),
                       ("Explicit Jev tools", "explicit_tool_median_latency_ms"),
                       ("Fully costed Jev tools", "costed_explicit_tool_median_latency_ms")):
        metric = metrics[key]
        shown = "unknown" if metric["value"] is None else f"{metric['value']} ms"
        lines.append(display.row(f"{label:<22} {shown}  (n={metric['n']})"))
    calls = count("jev_calls")
    lines.append(display.row("Single-request samples only"))
    if calls is not None:
        lines.append(display.row(f"Routing and effort Jev calls  ·  {calls}"))
    rc = report["recorded_cost"]
    lines.append(display.section("Recorded Jev cost · provider reports"))
    for label, amount, priced, missing in (
        ("Routing", rc["value"], rc["costed_hosted_turns"], rc["unknown_cost_turns"]),
        ("Effort", rc["effort_jev_cost"], rc["costed_effort_jev_calls"], rc["uncosted_effort_jev_calls"]),
        ("Tools", rc["explicit_tool_jev_cost"], rc["costed_explicit_tool_calls"], rc["uncosted_explicit_tool_calls"]),
    ):
        note = "" if priced is None else f"  ·  {priced} costed, {missing} uncosted"
        lines.append(display.row(f"{label:<9} {_format_cost_value(amount)}{note}"))
    if rc["incomplete_explicit_tool_calls"]:
        lines.append(display.row(f"Incomplete tool calls {rc['incomplete_explicit_tool_calls']}  ·  known subtotals included"))
    lines.append(display.row("Not costed here: compaction and unpriced calls."))

    lines.append(display.section("Retained evidence · UTC"))
    for name, source in sources.items():
        first, last = source["first_recorded_at"], source["last_recorded_at"]
        bounds = ""
        if first:
            bounds = f"  {first}" if first == last else f"  {first} to {last}"
        lines.append(display.row(f"{name.capitalize():<11} {source['state']}{bounds}",
                                 tone="33" if source["state"] == "partial" else ""))
    lines.append(display.row("Total spend, token savings and task quality remain unknown.", last=True))
    return "\n".join(lines)


def format_text(report: dict[str, Any], *, display: Display | None = None) -> str:
    """Render only named aggregate fields, never stored receipt content."""
    if display is not None:
        return _dashboard(report, display)
    days = report["window"]["days"]
    sources = report["sources"]
    metrics = report["metrics"]
    lines = [f"Switchyard wow · {days}d requested · retained observations only",
             f"Plugin: {report['plugin_state']} (not proof of other sessions)",
             (f"Sources: routing {sources['routing']['state']}; effort {sources['effort']['state']}; "
              f"projection {sources['projection']['state']}; tools {sources['tools']['state']}; "
              f"compaction {sources['compaction']['state']}")]
    for name, source in sources.items():
        if source["first_recorded_at"]:
            lines.append(f"  {name} · {source['first_recorded_at']} to {source['last_recorded_at']}")
    failures = metrics["compaction_scoring_failures"]
    attempts = failures["n"]
    if failures["count"] is None:
        lines.append("Compaction scoring · unknown")
    else:
        failed = failures["count"]
        outcome = (f"{failed}/{attempts} failed ({failed / attempts:.1%}), {attempts - failed} scored"
                   if attempts else "no scoring attempts")
        lines.append(f"Compaction scoring · {outcome} · {failures['status']}")
        for mode, rows in sources["compaction"]["by_payload_mode"].items():
            lines.append(f"  {mode} · {rows['failures']}/{rows['attempts']} failed")
        causes = sources["compaction"]["by_error_detail"]
        if causes:
            lines.append("  Scoring errors · " + ", ".join(f"{code} {n}" for code, n in causes.items()))
        lines.append(f"  Before scoring · setup errors {metrics['compaction_preflight_errors']['count']}, "
                     f"dropped batches {metrics['compaction_batches_dropped']['count']}")
        lines.append(f"  Compactions · {metrics['extractive_compactions']['count']} extractive, "
                     f"{metrics['fallback_compactions']['count']} fallback")
    lines.extend(_routing_lines(metrics, sources["routing"]))
    lines.append(f"Adaptive effort here · {sources['effort']['adapter_here']}")
    labels = (
        ("observed_turns", "Turns observed"),
        ("staged_skill_hits", "Staged skill hits"),
        ("skills_refetched", "Pre-loaded skills the model loaded again"),
        ("below_cap_turns", "Historical turns sent below cap"),
        ("light_turn_bypasses", "Light-turn bypasses"),
        ("projection_hits", "Field projection hits"),
        ("projection_errors", "Field projection errors"),
        ("projection_omitted_bytes", "Field projection bytes omitted"),
        ("jev_calls", "Routing and effort Jev calls"),
        ("hosted_failures", "Hosted failures"),
        ("median_latency_ms", "Routing and effort Jev latency p50 (one-call samples, ms)"),
        ("explicit_tool_median_latency_ms", "Explicit Jev tool elapsed p50 (all one-request records, ms)"),
        ("costed_explicit_tool_median_latency_ms", "Explicit Jev tool elapsed p50 (fully costed one-request records, ms)"),
    )
    for name, label in labels:
        metric = report["metrics"][name]
        value = metric.get("count", metric.get("value"))
        shown = "unknown" if value is None else str(value)
        lines.append(f"{label}: {shown} (n={metric['n']}, {days}d, {metric['status']})")
    rc = report["recorded_cost"]
    if rc["hosted_turns"] is None:
        detail = (
            "routing history unavailable"
            if sources["routing"]["state"] == "unavailable"
            else "routing history incomplete"
        )
        lines.append(
            "Recorded Jev cost (routing receipts only, provider-reported): unknown "
            f"({detail}; n={rc['n']}, {days}d, {rc['status']})"
        )
    elif rc["hosted_turns"] == 0 and rc["value"] == 0:
        lines.append(
            "Recorded Jev cost (routing receipts only, provider-reported): 0 "
            f"(0 hosted routing turns; n={rc['n']}, {days}d, {rc['status']})"
        )
    else:
        lines.append(
            f"Recorded Jev cost (routing receipts only, provider-reported): {_format_cost_value(rc['value'])} "
            f"({rc['costed_hosted_turns']}/{rc['hosted_turns']} hosted turns costed; "
            f"n={rc['n']}, {days}d, {rc['status']})"
        )
    if rc.get("costed_effort_jev_calls"):
        lines.append(
            "Recorded adaptive-effort Jev cost (provider-reported): "
            f"{_format_cost_value(rc['effort_jev_cost'])} ({rc['costed_effort_jev_calls']} calls costed)"
        )
    costed_tool_calls = rc.get("costed_explicit_tool_calls") or 0
    incomplete_tool_calls = rc.get("incomplete_explicit_tool_calls") or 0
    if costed_tool_calls or (incomplete_tool_calls and rc.get("explicit_tool_jev_cost") is not None):
        # An incomplete call adds only its known partial subtotal, if any, to
        # the value, so the note says "incomplete" rather than claiming its spend.
        incomplete_note = f" + {incomplete_tool_calls} incomplete" if incomplete_tool_calls else ""
        lines.append(
            "Recorded explicit-tool Jev cost (provider-reported): "
            f"{_format_cost_value(rc['explicit_tool_jev_cost'])} "
            f"({costed_tool_calls} calls costed{incomplete_note})"
        )
    if rc.get("uncosted_explicit_tool_calls") is None:
        tool_uncosted_clause = "explicit Jev tools"
    elif rc.get("uncosted_explicit_tool_calls_status") == "partial":
        tool_uncosted_clause = f"{rc['uncosted_explicit_tool_calls']} uncosted explicit Jev tool calls (partial)"
    else:
        tool_uncosted_clause = f"{rc['uncosted_explicit_tool_calls']} uncosted explicit Jev tool calls"
    if rc["uncosted_effort_jev_calls"] is None:
        if sources["effort"]["state"] == "unavailable":
            lines.append(
                f"Not costed here: adaptive-effort Jev calls (effort history unavailable) "
                f"and {tool_uncosted_clause}. Recorded spend only."
            )
        else:
            lines.append(
                f"Not costed here: adaptive-effort Jev calls (effort history partial, unknown count) "
                f"and {tool_uncosted_clause}. Recorded spend only."
            )
    elif rc.get("uncosted_effort_jev_calls_status") == "partial":
        lines.append(
            f"Not costed here: {rc['uncosted_effort_jev_calls']} adaptive-effort Jev calls (partial) "
            f"and {tool_uncosted_clause}. Recorded spend only."
        )
    else:
        lines.append(
            f"Not costed here: {rc['uncosted_effort_jev_calls']} adaptive-effort Jev calls "
            f"and {tool_uncosted_clause}. Recorded spend only."
        )
    lines.append(report["coverage"])
    return "\n".join(lines)


def handle_slash(raw_args: str, *, effort_adapter: str = "unknown") -> str:
    """Read-only in-session counterpart of the CLI report."""
    usage = "Usage: /switchyard wow [--days N] [--json] (alias: /hermes-switchyard wow)"
    parts = raw_args.strip().split()
    if not parts or parts[0].lower() != "wow":
        return usage
    days, json_output = 7, False
    seen_days = False
    index = 1
    while index < len(parts):
        if parts[index] == "--json" and not json_output:
            json_output = True
        elif parts[index] == "--days" and not seen_days and index + 1 < len(parts):
            index += 1
            seen_days = True
            if not parts[index].isdecimal():
                return usage
            days = int(parts[index])
            if days <= 0 or days > 3650:
                return usage
        else:
            return usage
        index += 1
    report = build_report(days=days, plugin_registered=True, effort_adapter=effort_adapter)
    return json.dumps(report, sort_keys=True, allow_nan=False) if json_output else format_text(report, display=Display())
