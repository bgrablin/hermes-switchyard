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
    HERMES_REASONING_EFFORTS,
    EFFORT_HISTORY_FILE_NAME,
    EFFORT_HISTORY_MAX_BYTES,
    EFFORT_HISTORY_MAX_RECORDS,
    read_effort_history,
    is_effort_window_truncated,
    validate_effort_record,
)

SCHEMA_VERSION = 1
COVERAGE = (
    "This report covers retained receipts, not all Hermes turns or Jev calls. "
    "Omitted bytes measure local payload reduction only. Provider-reported amounts exclude "
    "compaction and other uncosted work. Total spend, token savings and task outcomes are unknown."
)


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
    """Delegate to the shared closed-schema effort-history validator."""
    return validate_effort_record(record)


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


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    word = singular if count == 1 else (plural or f"{singular}s")
    return f"{count} {word}"


def _format_bytes(count: int) -> str:
    """Format exact local byte counts into readable binary units for summaries."""
    if count < 1024:
        return f"{count:,} B"
    kib = count / 1024
    if kib < 10:
        return f"{kib:.1f} KiB"
    if round(kib) < 1024:
        return f"{kib:.0f} KiB"
    mib = count / (1024 * 1024)
    if mib < 10:
        return f"{mib:.1f} MiB"
    if round(mib) < 1024:
        return f"{mib:.0f} MiB"
    return f"{count / (1024 * 1024 * 1024):.1f} GiB"


def _summary_view(report: dict[str, Any]) -> dict[str, Any]:
    """Build the shared benefit-first summary and measured-only diagnostic sections."""
    sources = report["sources"]
    metrics = report["metrics"]
    rc = report["recorded_cost"]
    days = report["window"]["days"]
    partial_sources = [name for name, source in sources.items() if source["state"] == "partial"]
    days_label = f"{_plural(days, 'day')} requested"
    scope_label = "partial local history" if partial_sources else "retained local history"

    def count(key: str) -> int | None:
        return metrics[key]["count"]

    # 1. Plain-language first-screen summary (measured positive work only; no invented wins).
    highlights: list[str] = []
    turns = count("observed_turns")
    loaded = count("skills_loaded")
    if loaded and turns:
        turn_unit = "turn" if turns == 1 else "turns"
        lead = (
            f"Preloaded a skill on 1 of {turns} {turn_unit}"
            if loaded == 1
            else f"Preloaded skills on {loaded} of {turns} {turn_unit}"
        )
        refetched = metrics["skills_refetched"]
        refetched_count = refetched["count"]
        refetched_n = refetched["n"]
        if refetched_count is not None and refetched_n > 0:
            if refetched_count == 0 and refetched_n == loaded:
                highlights.append(f"{lead}. No repeat fetches recorded.")
            else:
                fetch_word = "fetch" if refetched_count == 1 else "fetches"
                highlights.append(f"{lead} ({refetched_count} repeat {fetch_word} across {refetched_n} measured).")
        else:
            highlights.append(f"{lead}.")

    proj_hits = metrics["projection_hits"]
    if proj_hits["count"] and proj_hits["n"]:
        result_unit = "tool result" if proj_hits["n"] == 1 else "tool results"
        omitted = count("projection_omitted_bytes") or 0
        if omitted > 0:
            highlights.append(
                f"Trimmed {proj_hits['count']} of {proj_hits['n']} {result_unit}, "
                f"leaving {_format_bytes(omitted)} out of context."
            )
        else:
            highlights.append(f"Trimmed {proj_hits['count']} of {proj_hits['n']} {result_unit}.")

    below_cap = metrics["below_cap_turns"]
    if below_cap["count"] and below_cap["n"]:
        turn_unit = "turn" if below_cap["n"] == 1 else "turns"
        suffix = " (off here)" if sources["effort"].get("adapter_here") == "disabled" else ""
        highlights.append(
            f"Reasoning effort was below the cap on {below_cap['count']} of {below_cap['n']} {turn_unit}{suffix}."
        )

    bypasses = count("light_turn_bypasses")
    if bypasses:
        highlights.append(f"Skipped hosted routing on {_plural(bypasses, 'light turn')}.")

    extractive = count("extractive_compactions")
    if extractive:
        highlights.append(f"Ran {_plural(extractive, 'extractive compaction')}.")

    # Upfront provider-reported cost headline when a finite cost figure exists (no implied currency).
    cost_headline: str | None = None
    if rc["value"] is not None and (rc["hosted_turns"] or 0) > 0:
        turn_unit = "turn" if rc["hosted_turns"] == 1 else "turns"
        cost_headline = (
            f"Provider-reported routing cost: {_format_cost_value(rc['value'])} "
            f"across {rc['costed_hosted_turns']} of {rc['hosted_turns']} hosted {turn_unit}."
        )
    elif rc["effort_jev_cost"] is not None and (rc["costed_effort_jev_calls"] or 0) > 0:
        cost_headline = (
            f"Provider-reported effort cost: {_format_cost_value(rc['effort_jev_cost'])} "
            f"across {_plural(rc['costed_effort_jev_calls'], 'call')}."
        )
    elif rc["explicit_tool_jev_cost"] is not None and (
        (rc["costed_explicit_tool_calls"] or 0) > 0 or (rc["incomplete_explicit_tool_calls"] or 0) > 0
    ):
        costed_t = rc["costed_explicit_tool_calls"] or 0
        incomplete_t = rc["incomplete_explicit_tool_calls"] or 0
        if costed_t > 0:
            inc = f" (+ {incomplete_t} incomplete)" if incomplete_t else ""
            cost_headline = (
                f"Provider-reported tool cost: {_format_cost_value(rc['explicit_tool_jev_cost'])} "
                f"across {_plural(costed_t, 'call')}{inc}."
            )
        else:
            cost_headline = (
                f"Provider-reported tool cost: {_format_cost_value(rc['explicit_tool_jev_cost'])} "
                f"across {_plural(incomplete_t, 'incomplete call')}."
            )

    # Nonzero recorded failures / setup needs (shown after measured work, never failure-first).
    attention_items: list[str] = []
    scoring = metrics["compaction_scoring_failures"]
    if scoring["count"] and scoring["n"]:
        unit = "failure" if scoring["count"] == 1 else "failures"
        attention_items.append(f"{scoring['count']}/{scoring['n']} compaction scoring {unit}")
    preflight = count("compaction_preflight_errors")
    if preflight:
        attention_items.append(_plural(preflight, "compaction setup error"))
    dropped = count("compaction_batches_dropped")
    if dropped:
        attention_items.append(_plural(dropped, "dropped compaction batch", "dropped compaction batches"))
    hosted_fail = count("hosted_failures")
    if hosted_fail:
        attention_items.append(_plural(hosted_fail, "hosted routing failure"))
    load_fail = count("skill_load_failures")
    if load_fail:
        attention_items.append(_plural(load_fail, "skill load failure"))
    proj_err = count("projection_errors")
    if proj_err:
        attention_items.append(_plural(proj_err, "projection error"))
    setup_needed = count("skills_setup_needed")
    if setup_needed:
        attention_items.append(f"{_plural(setup_needed, 'skill')} needed setup")

    has_records = any(source["first_recorded_at"] is not None for source in sources.values())
    empty_lines: list[str] = []
    if not highlights:
        if not has_records:
            if partial_sources:
                empty_lines = [
                    "No valid records in this window (partial history).",
                    "Check local state: hermes switchyard status",
                ]
            elif any(source["state"] == "available" for source in sources.values()):
                empty_lines = [
                    "No recorded activity in this window.",
                    "Try --days 30, or check: hermes switchyard status",
                ]
            else:
                empty_lines = [
                    "No local Switchyard history found yet.",
                    "Run some turns, or check: hermes switchyard status",
                ]
        else:
            observed_zero: list[str] = []
            if turns and not loaded:
                observed_zero.append("skill preloads")
            if proj_hits["count"] == 0 and proj_hits["n"]:
                observed_zero.append("trimmed tool results")
            if below_cap["count"] == 0 and below_cap["n"]:
                observed_zero.append("below-cap effort turns")
            if len(observed_zero) == 1:
                empty_lines = [f"No {observed_zero[0]} recorded in this window."]
            elif len(observed_zero) == 2:
                empty_lines = [f"No {observed_zero[0]} or {observed_zero[1]} recorded in this window."]
            elif len(observed_zero) == 3:
                empty_lines = [
                    f"No {observed_zero[0]}, {observed_zero[1]}, or {observed_zero[2]} recorded in this window."
                ]

    # 2. Measured-only diagnostic sections (metrics or omit: zero bare/empty/label-only sections).
    sections: list[dict[str, Any]] = []

    # Skill routing
    routing_items: list[dict[str, Any]] = []
    if turns:
        selected = count("skills_selected") or 0
        head_parts = [_plural(turns, "turn")]
        if selected:
            head_parts.append(f"{selected} selected")
        if bypasses:
            head_parts.append(_plural(bypasses, "light bypass", "light bypasses"))
        routing_items.append({"kind": "parts", "parts": head_parts})
        routing_items.append({
            "kind": "rate", "label": "Verified preloads",
            "count": loaded or 0, "total": turns, "tone": "32",
        })
        consumer_parts: list[str] = []
        deferred = count("skills_deferred") or 0
        if setup_needed:
            consumer_parts.append(f"Setup needed {setup_needed}")
        if deferred:
            consumer_parts.append(f"Deferred {deferred}")
        if load_fail:
            consumer_parts.append(f"Failed {load_fail}")
        if consumer_parts:
            routing_items.append({"kind": "parts", "parts": consumer_parts})
        staged = metrics["staged_skill_hits"]
        if staged["count"] is not None and staged["n"]:
            routing_items.append({
                "kind": "rate", "label": "Staged hits",
                "count": staged["count"], "total": staged["n"], "tone": "36",
            })
        refetched = metrics["skills_refetched"]
        if refetched["count"] is not None and refetched["n"]:
            routing_items.append({
                "kind": "rate", "label": "Re-fetched",
                "count": refetched["count"], "total": refetched["n"], "tone": "36",
            })
        attempts = count("hosted_attempts") or 0
        if attempts:
            routing_items.append({
                "kind": "rate", "label": "Hosted successes",
                "count": count("hosted_successes") or 0, "total": attempts, "tone": "32",
            })
            abstained = count("hosted_abstentions") or 0
            routing_items.append({
                "kind": "rate", "label": "Hosted abstentions",
                "count": abstained, "total": attempts, "tone": "36",
            })
            reasons = {
                key: n for key, n in sources["routing"]["abstention_gate_reasons"].items()
                if key != "unknown" and n > 0
            }
            if reasons:
                routing_items.append({
                    "kind": "parts",
                    "parts": [f"{key} {n}" for key, n in reasons.items()],
                    "plain_prefix": "Gate reasons: ",
                })
            if abstained:
                later = metrics["hosted_abstentions_then_loaded"]
                if later["count"] is not None and later["n"]:
                    routing_items.append({
                        "kind": "row",
                        "text": f"Later model loads on observed abstentions  {later['count']}/{later['n']}",
                        "plain": f"Later model loads on observed abstentions: {later['count']}/{later['n']}",
                    })
                outside = metrics["loads_outside_shortlist"]
                if outside["count"] is not None and outside["n"]:
                    routing_items.append({
                        "kind": "row",
                        "text": f"Outside a fully recorded shortlist  {outside['count']}/{outside['n']}",
                        "plain": f"Outside a fully recorded shortlist: {outside['count']}/{outside['n']}",
                    })
    if routing_items:
        sections.append({"title": "Skill routing", "plain_title": "Skill routing", "items": routing_items})

    # Projection and effort
    proj_effort_items: list[dict[str, Any]] = []
    if proj_hits["count"] is not None and proj_hits["n"]:
        p_parts = [f"{proj_hits['count']}/{proj_hits['n']} projected"]
        if proj_err:
            p_parts.append(_plural(proj_err, "error"))
        omitted = count("projection_omitted_bytes") or 0
        if omitted:
            p_parts.append(f"{omitted:,} local bytes omitted")
        proj_effort_items.append({"kind": "parts", "parts": p_parts, "plain_prefix": "Field projection: "})
    if below_cap["count"] is not None and below_cap["n"]:
        adapter_here = sources["effort"].get("adapter_here", "unknown")
        if adapter_here != "unknown":
            proj_effort_items.append({
                "kind": "row",
                "text": f"Adaptive effort here  ·  {adapter_here}",
                "plain": f"Adaptive effort here: {adapter_here}",
            })
        proj_effort_items.append({
            "kind": "rate", "label": "History below cap",
            "count": below_cap["count"], "total": below_cap["n"], "tone": "36",
        })
    if proj_effort_items:
        sections.append({
            "title": "Projection and effort", "plain_title": "Projection and effort", "items": proj_effort_items,
        })

    # Compaction
    compaction_items: list[dict[str, Any]] = []
    if scoring["count"] is not None:
        if scoring["n"]:
            compaction_items.append({
                "kind": "rate", "label": "Scoring failures",
                "count": scoring["count"], "total": scoring["n"],
                "tone": "33" if scoring["count"] else "32",
            })
            known_errors = {
                key: n for key, n in sources["compaction"]["by_error_detail"].items()
                if key != "unknown" and n > 0
            }
            if known_errors:
                compaction_items.append({
                    "kind": "parts",
                    "parts": [f"{key} {n}" for key, n in known_errors.items()],
                    "plain_prefix": "Scoring errors: ",
                })
            for mode, group in sources["compaction"]["by_payload_mode"].items():
                if mode == "unknown":
                    continue
                label = mode.replace("_", " ").capitalize()
                compaction_items.append({
                    "kind": "row",
                    "text": f"{label:<16} {group['failures']}/{group['attempts']} failed",
                    "plain": f"{mode}: {group['failures']}/{group['attempts']} failed",
                })
        pre_parts: list[str] = []
        if preflight:
            pre_parts.append(f"Setup errors {preflight}")
        if dropped:
            pre_parts.append(f"Dropped batches {dropped}")
        if pre_parts:
            compaction_items.append({"kind": "parts", "parts": pre_parts})
        comp_parts: list[str] = []
        fallback = count("fallback_compactions") or 0
        if extractive:
            comp_parts.append(f"Extractive {extractive}")
        if fallback:
            comp_parts.append(f"Fallback {fallback}")
        if comp_parts:
            compaction_items.append({"kind": "parts", "parts": comp_parts})
    if compaction_items:
        sections.append({"title": "Compaction", "plain_title": "Compaction", "items": compaction_items})

    # Elapsed time (p50)
    timing_items: list[dict[str, Any]] = []
    has_latency = False
    for label, key in (
        ("Routing + effort", "median_latency_ms"),
        ("Explicit Jev tools", "explicit_tool_median_latency_ms"),
        ("Fully costed Jev tools", "costed_explicit_tool_median_latency_ms"),
    ):
        metric = metrics[key]
        if metric["value"] is not None and metric["n"]:
            has_latency = True
            timing_items.append({
                "kind": "row",
                "text": f"{label:<22} {metric['value']} ms  (n={metric['n']})",
                "plain": f"{label}: {metric['value']} ms (n={metric['n']})",
            })
    if has_latency:
        timing_items.append({"kind": "row", "text": "Single-request samples only", "plain": "Single-request samples only"})
        calls = count("jev_calls")
        if calls:
            timing_items.append({
                "kind": "row",
                "text": f"Routing and effort Jev calls  ·  {calls}",
                "plain": f"Routing and effort Jev calls: {calls}",
            })
        sections.append({
            "title": "Elapsed time · p50", "plain_title": "Elapsed time (p50)", "items": timing_items,
        })
    else:
        calls = count("jev_calls")
        if calls:
            sections.append({
                "title": "Jev calls",
                "plain_title": "Jev calls",
                "items": [{
                    "kind": "row",
                    "text": f"Routing and effort  ·  {calls}",
                    "plain": f"Routing and effort: {calls}",
                }],
            })

    # Recorded Jev cost (provider reports) — price coverage and scope
    cost_items: list[dict[str, Any]] = []
    hosted_turns = rc["hosted_turns"]
    if hosted_turns is not None and hosted_turns > 0:
        costed_r = rc["costed_hosted_turns"] or 0
        unpriced_r = rc["unknown_cost_turns"] or 0
        if rc["value"] is not None:
            cov = f"{costed_r} costed, {unpriced_r} unpriced" if unpriced_r else f"{costed_r} costed"
            amt = _format_cost_value(rc["value"])
            cost_items.append({
                "kind": "row",
                "text": f"Routing   {amt}  ·  {cov}",
                "plain": f"Routing: {amt} ({cov})",
            })
        elif costed_r:
            cost_items.append({
                "kind": "row",
                "text": f"Routing   out of range  ·  {costed_r}/{hosted_turns} hosted turns",
                "plain": f"Routing: out of range ({costed_r}/{hosted_turns} hosted turns)",
            })
        else:
            cost_items.append({
                "kind": "row",
                "text": f"Routing   {unpriced_r} unpriced ({_plural(hosted_turns, 'hosted turn')})",
                "plain": f"Routing: {unpriced_r} unpriced ({_plural(hosted_turns, 'hosted turn')})",
            })

    costed_e = rc["costed_effort_jev_calls"] or 0
    uncosted_e = rc["uncosted_effort_jev_calls"]
    partial_e = " (partial)" if rc.get("uncosted_effort_jev_calls_status") == "partial" else ""
    if costed_e > 0 and rc["effort_jev_cost"] is not None:
        cov_e = f"{costed_e} costed, {uncosted_e} unpriced{partial_e}" if uncosted_e else f"{costed_e} costed"
        amt_e = _format_cost_value(rc["effort_jev_cost"])
        cost_items.append({
            "kind": "row",
            "text": f"Effort    {amt_e}  ·  {cov_e}",
            "plain": f"Effort: {amt_e} ({cov_e})",
        })
    elif uncosted_e:
        cost_items.append({
            "kind": "row",
            "text": f"Effort    {uncosted_e} unpriced{partial_e}",
            "plain": f"Effort: {uncosted_e} unpriced{partial_e}",
        })

    costed_t = rc["costed_explicit_tool_calls"] or 0
    incomplete_t = rc["incomplete_explicit_tool_calls"] or 0
    uncosted_t = rc["uncosted_explicit_tool_calls"]
    partial_t = " (partial)" if rc.get("uncosted_explicit_tool_calls_status") == "partial" else ""
    has_tool_amount = rc["explicit_tool_jev_cost"] is not None and (costed_t > 0 or incomplete_t > 0)
    if has_tool_amount:
        t_parts = [f"{costed_t} costed" + (f" + {incomplete_t} incomplete" if incomplete_t else "")]
        unpriced_only = (uncosted_t or 0) - incomplete_t
        if unpriced_only > 0:
            t_parts.append(f"{unpriced_only} unpriced{partial_t}")
        cov_t = ", ".join(t_parts)
        amt_t = _format_cost_value(rc["explicit_tool_jev_cost"])
        cost_items.append({
            "kind": "row",
            "text": f"Tools     {amt_t}  ·  {cov_t}",
            "plain": f"Tools: {amt_t} ({cov_t})",
        })
    elif uncosted_t:
        if incomplete_t and uncosted_t == incomplete_t:
            label_t = f"{incomplete_t} incomplete unpriced{partial_t}"
        else:
            label_t = f"{uncosted_t} unpriced{partial_t}"
        cost_items.append({
            "kind": "row",
            "text": f"Tools     {label_t}",
            "plain": f"Tools: {label_t}",
        })

    if cost_items:
        if incomplete_t and has_tool_amount:
            cost_items.append({
                "kind": "row",
                "text": f"Incomplete tool calls {incomplete_t}  ·  known subtotals included",
                "plain": f"Incomplete tool calls: {incomplete_t} (known subtotals included)",
            })
        cost_items.append({
            "kind": "row",
            "text": "Not costed here: compaction and unpriced calls.",
            "plain": "Not costed here: compaction and unpriced calls.",
        })
        sections.append({
            "title": "Recorded Jev cost · provider reports",
            "plain_title": "Recorded Jev cost (provider-reported)",
            "items": cost_items,
        })

    # Retained history · UTC (only sources with timestamps or partial state)
    history_items: list[dict[str, Any]] = []
    for name, source in sources.items():
        first, last = source["first_recorded_at"], source["last_recorded_at"]
        if not first and source["state"] != "partial":
            continue
        bounds = ""
        plain_bounds = ""
        if first:
            bounds = f"  {first}" if first == last else f"  {first} to {last}"
            plain_bounds = f", {first}" if first == last else f", {first} to {last}"
        history_items.append({
            "kind": "row",
            "text": f"{name.capitalize():<11} {source['state']}{bounds}",
            "plain": f"{name}: {source['state']}{plain_bounds}",
            "tone": "33" if source["state"] == "partial" else "",
        })
    if history_items:
        sections.append({
            "title": "Retained history · UTC", "plain_title": "Retained history (UTC)", "items": history_items,
        })

    return {
        "days_label": days_label,
        "scope_label": scope_label,
        "has_partial": bool(partial_sources),
        "highlights": highlights,
        "cost_headline": cost_headline,
        "attention": "Attention: " + ", ".join(attention_items) if attention_items else None,
        "empty_lines": empty_lines,
        "sections": sections,
    }


def _dashboard(report: dict[str, Any], display: Display) -> str:
    """Compact interactive view. All values come from the same validated report as JSON."""
    view = _summary_view(report)
    lines = [display.title("Activity")]
    scope_tone = "33" if view["has_partial"] else ""
    lines.append(display.row(f"{view['days_label']}  ·  {view['scope_label']}", tone=scope_tone))

    lead_rows: list[tuple[str, str]] = []
    for text in view["highlights"]:
        lead_rows.append((text, ""))
    for text in view["empty_lines"]:
        lead_rows.append((text, ""))
    if view["cost_headline"]:
        lead_rows.append((view["cost_headline"], ""))
    if view["attention"]:
        lead_rows.append((view["attention"], "33"))

    sections = view["sections"]
    if lead_rows:
        lines.append(display.row(""))
        for idx, (text, tone) in enumerate(lead_rows):
            is_last = not sections and idx == len(lead_rows) - 1
            lines.append(display.row(text, tone=tone, last=is_last))

    for sec_idx, section in enumerate(sections):
        lines.append(display.section(section["title"]))
        items = section["items"]
        is_last_section = sec_idx == len(sections) - 1
        for item_idx, item in enumerate(items):
            is_last_row = is_last_section and item_idx == len(items) - 1
            kind = item["kind"]
            if kind == "rate":
                if is_last_row:
                    # Rate rows always use │; only plain rows close the rail cleanly.
                    fraction = f"{item['count']}/{item['total']}"
                    pct = f"{item['count'] / item['total']:.1%}"
                    lines.append(display.row(f"{item['label']}  {fraction}  {pct}", tone=item["tone"], last=True))
                else:
                    lines.append(display.rate(item["label"], item["count"], item["total"], tone=item["tone"]))
            elif kind == "parts":
                lines.append(display.row("  ·  ".join(item["parts"]), last=is_last_row))
            else:
                lines.append(display.row(item["text"], tone=item.get("tone", ""), last=is_last_row))
    return "\n".join(lines)


def format_text(report: dict[str, Any], *, display: Display | None = None) -> str:
    """Render only named aggregate fields, never stored receipt content."""
    if display is not None:
        return _dashboard(report, display)
    view = _summary_view(report)
    lines = [
        "Switchyard - Activity",
        f"{view['days_label']}; {view['scope_label']}",
    ]
    lead_lines = [*view["highlights"], *view["empty_lines"]]
    if view["cost_headline"]:
        lead_lines.append(view["cost_headline"])
    if view["attention"]:
        lead_lines.append(view["attention"])
    if lead_lines:
        lines.append("")
        lines.extend(lead_lines)

    for section in view["sections"]:
        lines.append("")
        lines.append(section["plain_title"])
        for item in section["items"]:
            kind = item["kind"]
            if kind == "rate":
                pct = f"{item['count'] / item['total']:.1%}"
                lines.append(f"  {item['label']}: {item['count']}/{item['total']} ({pct})")
            elif kind == "parts":
                prefix = item.get("plain_prefix", "")
                lines.append(f"  {prefix}{', '.join(item['parts'])}")
            else:
                lines.append(f"  {item['plain']}")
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
