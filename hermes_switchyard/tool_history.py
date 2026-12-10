"""Bounded, privacy-safe local history for explicit ``jev_*`` tool calls.

Records only closed-set tool names, provider identifiers, request counts,
latencies, and provider-reported cost/token totals — never prompts, state
objects, question text, or answers.
"""

from __future__ import annotations

import json
import math
import os
import stat
from collections import Counter
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import receipt_history, receipt_state

TOOL_HISTORY_FILENAME = "tool-history.jsonl"
TOOL_HISTORY_LOCK = ".tool-history.lock"
TOOL_HISTORY_SCHEMA = 1
TOOL_HISTORY_MAX_RECORDS = 500
TOOL_HISTORY_MAX_BYTES = 256 * 1024
TOOL_HISTORY_COMPACT_SLACK_RECORDS = 64

TOOL_NAMES = frozenset(
    {
        "jev_assess",
        "jev_skill_select",
        "jev_skill_select_many",
        "jev_model_route",
        "jev_model_route_approved",
        "jev_session_search_rerank",
        "jev_computer_use",
    }
)
TOOL_PROVIDERS = frozenset({"typesafe", "openrouter", "unknown"})
TOOL_STATUSES = frozenset({"ok", "error"})
_TOOL_RECORD_FIELDS = frozenset(
    {
        "schema",
        "recorded_at",
        "tool_name",
        "provider",
        "status",
        "request_count",
        "latency_ms",
        "cost",
        "cost_incomplete",
        "total_tokens",
    }
)

# Explicit-tool error codes for failures that can follow a sent provider
# request. Local refusals (ack_required, invalid_request, stale_target, ...)
# use other codes and stay a known zero.
_PROVIDER_FAILURE_ERROR_CODES = frozenset({"execution_failed", "invalid_response", "plugin_error"})
# Session-search re-rank fails open to FTS with these reasons when its
# provider request failed.
_PROVIDER_FAILURE_FAIL_OPEN_REASONS = frozenset({"provider_failed", "partial_accounting_failed"})

_LAST_TOOL_LINE_COUNT: tuple[str, int, int, int, int] | None = None


def _is_safe_regular_file(info: os.stat_result) -> bool:
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and not (getattr(info, "st_file_attributes", 0) & receipt_state._WINDOWS_REPARSE_POINT)
    )


def _is_safe_directory(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and not (
        getattr(info, "st_file_attributes", 0) & receipt_state._WINDOWS_REPARSE_POINT
    )


def _finite_nonneg(value: Any) -> float | None:
    if type(value) not in (int, float):
        return None
    try:
        numeric = float(value)
    except OverflowError:
        return None
    if math.isfinite(numeric) and numeric >= 0:
        return numeric
    return None


def _usage_total_tokens(usage: Mapping[str, Any]) -> float | None:
    if "total_tokens" in usage:
        return _finite_nonneg(usage["total_tokens"])
    for input_key, output_key in (("input_tokens", "output_tokens"), ("prompt_tokens", "completion_tokens")):
        input_tokens = _finite_nonneg(usage.get(input_key))
        output_tokens = _finite_nonneg(usage.get(output_key))
        if input_tokens is not None and output_tokens is not None:
            return _finite_nonneg(input_tokens + output_tokens)
    return None


def tool_history_path(data_dir: Path | str | None = None) -> Path | None:
    """Return the path to ``tool-history.jsonl``, or None when storage is unavailable."""
    base = Path(data_dir) if data_dir is not None else receipt_state._plugin_data_dir()
    if base is None:
        return None
    try:
        return base.expanduser() / TOOL_HISTORY_FILENAME
    except OSError:
        return None


def _provider_request_failed(result: Mapping[str, Any], err_obj: Mapping[str, Any] | None) -> bool:
    """Return whether ``result`` reports a provider request that failed before full accounting."""
    code = err_obj.get("code") if err_obj is not None else None
    if type(code) is str and code in _PROVIDER_FAILURE_ERROR_CODES:
        return True
    status = result.get("status")
    if status == "provider_unavailable":
        return True
    reason = result.get("fail_open_reason")
    return (
        status == "fail_open"
        and type(reason) is str
        and reason in _PROVIDER_FAILURE_FAIL_OPEN_REASONS
    )


def extract_usage_metrics(
    result: Any,
    *,
    fallback_latency_ms: float = 0.0,
) -> tuple[int, float, float | None, float | None, bool]:
    """Return ``(request_count, latency_ms, cost, total_tokens, cost_incomplete)``.

    A provider request that failed without full accounting leaves the cost
    unknown and incomplete, never a known zero; any partial subtotal recorded
    before the failure is kept.
    """
    latency_fallback = _finite_nonneg(fallback_latency_ms) or 0.0
    if not isinstance(result, Mapping):
        return 0, round(latency_fallback, 3), None, None, False

    err_obj = result.get("error") if isinstance(result.get("error"), Mapping) else None
    # Partial accounting rides on a tool error envelope, or at the top level of
    # a typed result such as the approved-model ``provider_unavailable``.
    carriers = (err_obj, result) if err_obj is not None else (result,)
    partial = next(
        (
            carrier["partial_accounting"]
            for carrier in carriers
            if isinstance(carrier.get("partial_accounting"), Mapping)
        ),
        None,
    )
    incomplete_flag = any(carrier.get("total_usage_incomplete") is True for carrier in carriers)
    provider_failed = _provider_request_failed(result, err_obj)
    source = partial if partial is not None else result

    usage = source.get("total_usage") if isinstance(source.get("total_usage"), Mapping) else None
    if usage is None and isinstance(source.get("usage"), Mapping):
        usage = source.get("usage")

    decisions = source.get("decisions") if isinstance(source.get("decisions"), list) else None
    provider_decisions = (
        [
            item
            for item in decisions
            if isinstance(item, Mapping) and item.get("source") != "plan_cache"
        ]
        if decisions is not None
        else None
    )
    req_raw = source.get("request_count")
    if type(req_raw) is not int or req_raw < 0:
        req_raw = source.get("jev_request_count")
    if type(req_raw) is int and req_raw >= 0:
        request_count = req_raw
    elif provider_decisions is not None:
        request_count = len(provider_decisions)
    elif usage or isinstance(source.get("answers"), Mapping):
        # Only reported usage or answers prove a request; a local exit such as
        # jev_model_route excluding every candidate returns ``usage: {}``.
        request_count = 1
    else:
        request_count = 0

    latency = _finite_nonneg(source.get("total_latency_ms"))
    if latency is None:
        latency = _finite_nonneg(source.get("latency_ms"))
    if latency is None and provider_decisions is not None:
        lat_parts = [
            val
            for item in provider_decisions
            if (val := _finite_nonneg(item.get("latency_ms"))) is not None
        ]
        if lat_parts:
            latency = math.fsum(lat_parts)
    if latency is None:
        latency = latency_fallback

    cost: float | None = None
    total_tokens: float | None = None
    if usage is not None:
        cost = None if source.get("cost_known") is False else _finite_nonneg(usage.get("cost"))
        total_tokens = _usage_total_tokens(usage)
    elif provider_decisions is not None and request_count > 0:
        decision_costs: list[float] = []
        decision_tokens: list[float] = []
        all_costed = len(provider_decisions) >= request_count
        for item in provider_decisions:
            item_usage = item.get("usage") if isinstance(item.get("usage"), Mapping) else {}
            item_cost = _finite_nonneg(item_usage.get("cost"))
            if item_cost is None:
                all_costed = False
            else:
                decision_costs.append(item_cost)
            item_toks = _usage_total_tokens(item_usage)
            if item_toks is not None:
                decision_tokens.append(item_toks)
        if all_costed and decision_costs:
            total_c = math.fsum(decision_costs)
            cost = total_c if math.isfinite(total_c) else None
        if decision_tokens:
            try:
                total_tokens = _finite_nonneg(math.fsum(decision_tokens))
            except OverflowError:
                total_tokens = None

    cost_incomplete = bool(
        incomplete_flag
        or provider_failed
        or (partial is not None and partial.get("cost_known") is False)
    )
    # Only a call that never reached a provider is a known zero.
    if request_count == 0 and not cost_incomplete and cost is None:
        cost = 0.0
    return request_count, round(latency, 3), cost, total_tokens, cost_incomplete


def build_tool_record(
    *,
    tool_name: Any,
    provider: Any = "unknown",
    status: Any = "ok",
    request_count: int = 0,
    latency_ms: float = 0.0,
    cost: float | None = None,
    cost_incomplete: bool = False,
    total_tokens: float | None = None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Build a closed-set, privacy-safe explicit-tool record, or None for unknown tool names."""
    if type(tool_name) is not str or tool_name not in TOOL_NAMES:
        return None
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    safe_provider = provider if type(provider) is str and provider in TOOL_PROVIDERS else "unknown"
    safe_status = status if type(status) is str and status in TOOL_STATUSES else "error"
    safe_req = int(request_count) if type(request_count) is int and request_count >= 0 else 0
    safe_latency = _finite_nonneg(latency_ms)
    safe_cost = _finite_nonneg(cost) if cost is not None else None
    safe_incomplete = bool(cost_incomplete)
    safe_tokens = _finite_nonneg(total_tokens) if total_tokens is not None else None
    return {
        "schema": TOOL_HISTORY_SCHEMA,
        "recorded_at": receipt_history.format_timestamp(moment),
        "tool_name": tool_name,
        "provider": safe_provider,
        "status": safe_status,
        "request_count": safe_req,
        "latency_ms": round(safe_latency if safe_latency is not None else 0.0, 3),
        "cost": safe_cost,
        "cost_incomplete": safe_incomplete,
        "total_tokens": safe_tokens,
    }


def validate_tool_record(record: Any) -> bool:
    """Return True only when ``record`` strictly matches the closed explicit-tool schema."""
    if not isinstance(record, dict) or set(record) != _TOOL_RECORD_FIELDS:
        return False
    if type(record.get("schema")) is not int or record["schema"] != TOOL_HISTORY_SCHEMA:
        return False
    if receipt_history.parse_timestamp(record.get("recorded_at")) is None:
        return False
    tool_name = record.get("tool_name")
    if type(tool_name) is not str or tool_name not in TOOL_NAMES:
        return False
    provider = record.get("provider")
    if type(provider) is not str or provider not in TOOL_PROVIDERS:
        return False
    status = record.get("status")
    if type(status) is not str or status not in TOOL_STATUSES:
        return False
    req = record.get("request_count")
    if type(req) is not int or req < 0:
        return False
    if _finite_nonneg(record.get("latency_ms")) is None:
        return False
    cost = record.get("cost")
    if cost is not None and _finite_nonneg(cost) is None:
        return False
    if type(record.get("cost_incomplete")) is not bool:
        return False
    tokens = record.get("total_tokens")
    if tokens is not None and _finite_nonneg(tokens) is None:
        return False
    return True


def append_tool_record(
    record: Mapping[str, Any],
    *,
    data_dir: Path | str | None = None,
    max_records: int = TOOL_HISTORY_MAX_RECORDS,
    max_bytes: int = TOOL_HISTORY_MAX_BYTES,
    slack_records: int = TOOL_HISTORY_COMPACT_SLACK_RECORDS,
) -> bool:
    """Append one closed-set explicit-tool record to ``tool-history.jsonl``; never raises."""
    try:
        global _LAST_TOOL_LINE_COUNT
        plain = dict(record) if isinstance(record, Mapping) else None
        if not validate_tool_record(plain):
            return False
        base = Path(data_dir) if data_dir is not None else receipt_state._plugin_data_dir()
        if base is None:
            return False
        directory = receipt_state._ensure_private_dir(base.expanduser())
        if not _is_safe_directory(directory):
            return False
        path = directory / TOOL_HISTORY_FILENAME
        if path.is_symlink():
            return False
        encoded = json.dumps(
            plain,
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        if len(encoded) + 1 > max_bytes:
            return False
        with receipt_history._HistoryLock(directory / TOOL_HISTORY_LOCK) as locked:
            if not locked:
                return False
            try:
                before = path.lstat()
            except FileNotFoundError:
                before = None
            if before is not None and not _is_safe_regular_file(before):
                return False
            key = str(path)
            cached = _LAST_TOOL_LINE_COUNT
            if (
                before is not None
                and before.st_size + len(encoded) + 1 <= max_bytes
                and receipt_history._ends_with_newline(path, before.st_size)
                and (os.name == "nt" or not before.st_mode & 0o077)
            ):
                identity = (key, before.st_dev, before.st_ino, before.st_size)
                if cached is not None and cached[:4] == identity:
                    line_count = cached[4]
                else:
                    line_count = len(receipt_history._read_lines(path, max_bytes))
                if line_count + 1 <= max_records + max(0, slack_records):
                    if receipt_history._append_line(path, encoded, before):
                        after = path.lstat()
                        _LAST_TOOL_LINE_COUNT = (
                            key, after.st_dev, after.st_ino, after.st_size, line_count + 1,
                        )
                        return True
                    return False
            raw_lines = receipt_history._read_lines(path, max_bytes) if before is not None else []
            valid_lines: list[str] = []
            for line in raw_lines:
                try:
                    parsed = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if validate_tool_record(parsed):
                    valid_lines.append(
                        json.dumps(parsed, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
                    )
            valid_lines.append(encoded)
            compact_bytes = max(len(encoded) + 1, max_bytes - max_bytes // 8)
            trimmed = receipt_history._trim(valid_lines, max_records, compact_bytes)
            ok = receipt_history._write_lines(path, trimmed)
            if ok:
                after = path.lstat()
                _LAST_TOOL_LINE_COUNT = (
                    key, after.st_dev, after.st_ino, after.st_size, len(trimmed),
                )
            return ok
    except Exception:  # noqa: BLE001 -- telemetry must never break an explicit tool call
        return False


def read_tool_history(
    *,
    data_dir: Path | str | None = None,
    since: timedelta | None = None,
    now: datetime | None = None,
    max_bytes: int = TOOL_HISTORY_MAX_BYTES,
) -> list[dict[str, Any]]:
    """Read and validate retained explicit-tool records, newest-last."""
    path = tool_history_path(data_dir)
    if path is None:
        return []
    if not _is_safe_directory(path.parent):
        return []
    try:
        info = path.lstat()
    except OSError:
        return []
    if not _is_safe_regular_file(info):
        return []
    cutoff = None
    if since is not None:
        moment = now or datetime.now(timezone.utc)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        cutoff = moment - since
    records: list[dict[str, Any]] = []
    for line in receipt_history._read_lines(path, max_bytes):
        try:
            parsed = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not validate_tool_record(parsed):
            continue
        if cutoff is not None:
            stamp = receipt_history.parse_timestamp(parsed.get("recorded_at"))
            if stamp is None or stamp < cutoff:
                continue
        records.append(parsed)
    return records


def tool_stats(
    *,
    since: timedelta | None = None,
    data_dir: Path | str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Summarize retained explicit-tool calls, requests, latency, and provider-reported cost."""
    records = read_tool_history(data_dir=data_dir, since=since, now=now)
    by_tool = Counter(str(item["tool_name"]) for item in records)
    by_provider = Counter(str(item["provider"]) for item in records)
    ok_calls = sum(1 for item in records if item["status"] == "ok")
    error_calls = len(records) - ok_calls
    request_count = sum(int(item["request_count"]) for item in records)
    hosted_records = [item for item in records if item["request_count"] > 0 or item["cost_incomplete"]]
    complete_costed = [
        item for item in hosted_records if item["cost"] is not None and not item["cost_incomplete"]
    ]
    incomplete_cost_calls = sum(1 for item in hosted_records if item["cost_incomplete"])
    costs = [float(item["cost"]) for item in hosted_records if item["cost"] is not None]
    total_cost: float | None
    if costs:
        summed = math.fsum(costs)
        total_cost = summed if math.isfinite(summed) else None
    elif not hosted_records:
        total_cost = 0.0
    else:
        total_cost = None
    latencies = [
        float(item["latency_ms"])
        for item in records
        if item["request_count"] > 0 and item["latency_ms"] > 0
    ]
    stamps = sorted(str(item["recorded_at"]) for item in records)
    return {
        "records": len(records),
        "ok_calls": ok_calls,
        "error_calls": error_calls,
        "request_count": request_count,
        "hosted_calls": len(hosted_records),
        "costed_calls": len(complete_costed),
        "incomplete_cost_calls": incomplete_cost_calls,
        "uncosted_calls": len(hosted_records) - len(complete_costed),
        "total_cost": total_cost,
        "median_latency_ms": receipt_history._median(latencies),
        "by_tool": dict(sorted(by_tool.items())),
        "by_provider": dict(sorted(by_provider.items())),
        "first_recorded_at": stamps[0] if stamps else None,
        "last_recorded_at": stamps[-1] if stamps else None,
    }
