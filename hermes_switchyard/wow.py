"""Read-only, closed-schema summary of retained Switchyard observations."""
from __future__ import annotations

import json
import math
import stat
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from . import predictive_projection, receipt_history, receipt_state, tool_history
from .reasoning_effort_adapter import (
    EFFORT_MODES,
    HERMES_REASONING_EFFORTS,
    effort_history_path,
    is_effort_window_truncated,
)

SCHEMA_VERSION = 1
COVERAGE = (
    "Only retained plugin receipts; not all Hermes turns or Jev calls. "
    "Omitted bytes measure local payload size only; no token, spend, or outcome improvements measured."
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


def _source_state(path: Path | None, *, max_records: int, max_bytes: int,
                  retained: list[dict[str, Any]], byte_watermark: int | None = None) -> str:
    """Classify a bounded history without treating skipped lines as an empty history."""
    if path is None:
        return "unavailable"
    try:
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or (getattr(info, "st_file_attributes", 0) & receipt_state._WINDOWS_REPARSE_POINT)
        ):
            return "unavailable"
        with path.open("rb") as handle:
            handle.read(1)
        lines = receipt_history._read_lines(path, max_bytes)
        current = path.lstat()
    except OSError:
        return "unavailable"
    if (current.st_ino, current.st_size, current.st_mtime_ns) != (info.st_ino, info.st_size, info.st_mtime_ns):
        return "partial"
    limit = max_bytes if byte_watermark is None else byte_watermark
    if (info.st_size >= limit or len(retained) >= max_records
            or len(lines) != len(retained) or (info.st_size and not lines)):
        return "partial"
    return "available"


def _valid_effort_record(record: dict[str, Any]) -> bool:
    """The existing reader checks timestamps; constrain fields used in aggregates."""
    if (not _EFFORT_FIELDS <= set(record) <= _EFFORT_FIELDS | _OPTIONAL_EFFORT_FIELDS
            or type(record.get("schema")) is not int or record["schema"] != 1):
        return False
    if "jev_provider" in record and record["jev_provider"] not in {"openrouter", "typesafe"}:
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
                 now: datetime | None = None) -> dict[str, Any]:
    """Build a local report without changing receipt files or consulting a provider."""
    moment = (now or datetime.now(timezone.utc)).replace(microsecond=0)
    routing = receipt_history.history_path(data_dir)
    effort = effort_history_path(data_dir)
    projection = predictive_projection.projection_history_path(data_dir)
    tools = tool_history.tool_history_path(data_dir)
    window = timedelta(days=days)
    routing_retained = receipt_history.read_history(data_dir=data_dir)
    from .reasoning_effort_adapter import read_effort_history
    effort_retained = [r for r in read_effort_history(data_dir=data_dir) if _valid_effort_record(r)]
    projection_retained = predictive_projection.read_projection_history(data_dir=data_dir)
    tool_retained = tool_history.read_tool_history(data_dir=data_dir)
    routing_status = _source_state(routing, max_records=receipt_history.DEFAULT_MAX_RECORDS,
                                   max_bytes=receipt_history.DEFAULT_MAX_BYTES, retained=routing_retained)
    from .reasoning_effort_adapter import EFFORT_HISTORY_MAX_BYTES, EFFORT_HISTORY_MAX_RECORDS
    effort_status = _source_state(
        effort,
        max_records=EFFORT_HISTORY_MAX_RECORDS,
        max_bytes=EFFORT_HISTORY_MAX_BYTES,
        retained=effort_retained,
        byte_watermark=EFFORT_HISTORY_MAX_BYTES - EFFORT_HISTORY_MAX_BYTES // 8,
    )
    projection_status = _source_state(
        projection,
        max_records=predictive_projection.PROJECTION_HISTORY_MAX_RECORDS,
        max_bytes=predictive_projection.PROJECTION_HISTORY_MAX_BYTES,
        retained=projection_retained,
        byte_watermark=(
            predictive_projection.PROJECTION_HISTORY_MAX_BYTES
            - predictive_projection.PROJECTION_HISTORY_MAX_BYTES // 8
        ),
    )
    tool_status = _source_state(
        tools,
        max_records=tool_history.TOOL_HISTORY_MAX_RECORDS,
        max_bytes=tool_history.TOOL_HISTORY_MAX_BYTES,
        retained=tool_retained,
        byte_watermark=(
            tool_history.TOOL_HISTORY_MAX_BYTES
            - tool_history.TOOL_HISTORY_MAX_BYTES // 8
        ),
    )
    effort_file_size = None
    if effort is not None and effort_status != "unavailable":
        try:
            effort_file_size = effort.lstat().st_size
        except OSError:
            effort_file_size = None
    if routing_status == "unavailable":
        routing_retained = []
    if effort_status == "unavailable":
        effort_retained = []
    if projection_status == "unavailable":
        projection_retained = []
    if tool_status == "unavailable":
        tool_retained = []
    cutoff = moment - window
    routing_records = [r for r in routing_retained
                       if (stamp := receipt_history.parse_timestamp(r["recorded_at"])) is not None and cutoff <= stamp <= moment]
    effort_records = [r for r in effort_retained
                      if (stamp := receipt_history.parse_timestamp(r["recorded_at"])) is not None and cutoff <= stamp <= moment]
    projection_records = [r for r in projection_retained
                          if (stamp := receipt_history.parse_timestamp(r["recorded_at"])) is not None and cutoff <= stamp <= moment]
    tool_records = [r for r in tool_retained
                    if (stamp := receipt_history.parse_timestamp(r["recorded_at"])) is not None and cutoff <= stamp <= moment]
    routing_n = len(routing_records)
    effort_n = len(effort_records)
    projection_n = len(projection_records)
    def count(value: int | None, n: int, source: str) -> dict[str, Any]:
        status = "unknown" if value is None else "partial" if source == "partial" else "observed"
        return {"count": value, "n": n, "status": status}

    receipts = [record["receipt"] for record in routing_records]
    # Only turns with an observed skill_view record can show a re-fetch.
    refetch_eligible = [receipt for receipt in receipts if "skill_refetched" in receipt]
    # Only turns with a persisted staging block were observed by predictive staging.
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

    effort_stamps = sorted(r["recorded_at"] for r in effort_records)
    effort_in_window_count = sum(
        1 for r in effort_retained
        if (stamp := receipt_history.parse_timestamp(r["recorded_at"])) is not None and stamp >= cutoff
    )
    effort_source = {
        "state": effort_status,
        "first_recorded_at": effort_stamps[0] if effort_stamps else None,
        "last_recorded_at": effort_stamps[-1] if effort_stamps else None,
        "truncated": is_effort_window_truncated(
            len(effort_retained), effort_in_window_count, effort_file_size
        ),
    }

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
    tool_latencies = [
        float(record["latency_ms"])
        for record in tool_records
        if record.get("request_count") == 1
        and type(record.get("latency_ms")) in (int, float)
        and record["latency_ms"] > 0
    ]
    tool_median = (
        receipt_history._median(tool_latencies)
        if tool_status != "unavailable"
        else None
    )
    if tool_median is None:
        tool_latencies = []

    return {
        "schema_version": SCHEMA_VERSION,
        "plugin_state": "registered_here" if plugin_registered else "not_registered_here",
        "window": {"days": days, "from": receipt_history.format_timestamp(cutoff),
                   "to": receipt_history.format_timestamp(moment)},
        "coverage": COVERAGE,
        "sources": {
            "routing": {"state": routing_status},
            "effort": effort_source,
            "projection": {"state": projection_status},
            "tools": {"state": tool_status},
        },
        "metrics": {
            "observed_turns": count(routing_n if routing_status != "unavailable" else None, routing_n, routing_status),
            "skills_selected": count(sum(bool(r["selected"]) for r in receipts) if routing_status != "unavailable" else None, routing_n, routing_status),
            "skills_loaded": count(sum(r.get("consumer_status") == "loaded" and r.get("skill_load_verified") is True for r in receipts) if routing_status != "unavailable" else None, routing_n, routing_status),
            "staged_skill_hits": count(
                sum(
                    r["staging"].get("mode") in {"zero_rtt", "shortlist"}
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
            "hosted_abstentions": count(sum(r["terminal_state"] == "hosted_abstention" for r in receipts) if routing_status != "unavailable" else None, routing_n, routing_status),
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
            "explicit_tool_median_latency_ms": {
                "value": tool_median,
                "n": len(tool_latencies),
                "status": "partial" if tool_median is not None and tool_status == "partial" else
                "observed" if tool_median is not None else "unknown",
            },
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


def format_text(report: dict[str, Any]) -> str:
    """Render only named aggregate fields, never stored receipt content."""
    days = report["window"]["days"]
    sources = report["sources"]
    lines = [f"Switchyard wow: last {days}d of retained observations",
             f"Plugin: {report['plugin_state']} (not proof of other sessions)",
             (f"Sources: routing {sources['routing']['state']}; effort {sources['effort']['state']}; "
              f"projection {sources['projection']['state']}; tools {sources['tools']['state']}")]
    labels = (
        ("observed_turns", "Turns observed"),
        ("skills_selected", "Skills selected"),
        ("skills_loaded", "Skills loaded"),
        ("staged_skill_hits", "Staged skill hits"),
        ("skills_refetched", "Pre-loaded skills the model loaded again"),
        ("below_cap_turns", "Turns sent below cap"),
        ("light_turn_bypasses", "Light-turn bypasses"),
        ("projection_hits", "Field projection hits"),
        ("projection_errors", "Field projection errors"),
        ("projection_omitted_bytes", "Field projection bytes omitted"),
        ("jev_calls", "Jev calls in these two histories"),
        ("hosted_failures", "Hosted failures"),
        ("hosted_abstentions", "Hosted abstentions"),
        ("median_latency_ms", "Jev latency p50 (one-call samples, ms)"),
        ("explicit_tool_median_latency_ms", "Explicit-tool Jev latency p50 (one-call samples, ms)"),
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


def handle_slash(raw_args: str) -> str:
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
    report = build_report(days=days, plugin_registered=True)
    return json.dumps(report, sort_keys=True, allow_nan=False) if json_output else format_text(report)
