"""Plain-text rendering for local routing receipts."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from . import receipt_history, receipt_state

_DECISION_LABELS = {
    "local_selection": "Selected locally",
    "hosted_selection": "Selected by Jev",
    "hosted_abstention": "No skill recommended",
    "hosted_failure": "Jev decision failed",
    "hosted_failure_local_fallback": "Used local fallback after Jev failed",
    "hosted_skipped": "Skipped hosted routing",
    "cache_hit": "Reused cached routing result",
}


def _humanize_code(value: str) -> str:
    return value.replace("_", " ")


def format_routing_receipt(
    receipt: Any,
    *,
    history_record: Mapping[str, Any] | None = None,
) -> str:
    """Render one canonical receipt without task text or unbounded fields."""
    canonical = receipt_state.canonicalize_receipt(receipt)
    if canonical is None:
        raise ValueError("cannot render an invalid routing receipt")

    lines = ["Routing receipt"]
    if history_record is not None:
        record = dict(history_record)
        if not receipt_history.validate_history_record(record) or record["receipt"] != canonical:
            raise ValueError("cannot render invalid receipt history metadata")
        lines.append(f"Recorded: {record['recorded_at']}")
        for label, field in (("Session", "session_id"), ("Turn", "turn_id"), ("Platform", "platform")):
            value = record[field]
            if value is not None:
                lines.append(f"{label}: {value}")

    terminal_state = canonical["terminal_state"]
    decision = _DECISION_LABELS.get(terminal_state, "Recorded decision")
    lines.append(f"Decision: {decision}")
    selected = canonical["selected"]
    lines.append(f"Selected skill: {selected if selected else 'None'}")
    lines.append(f"Decision source: {_humanize_code(canonical['source'])}")

    excluded_count = canonical["excluded_count"]
    if excluded_count > 0:
        lines.append(
            f"Candidates: {canonical['offered_count']} offered of {canonical['candidate_count']}"
            f" ({excluded_count} excluded)"
        )
    staging = canonical.get("staging")
    if staging is not None:
        mode = _humanize_code(staging["mode"])
        reason = _humanize_code(staging["reason"])
        narrowed_count = staging["narrowed_count"]
        if narrowed_count:
            unit = "candidate" if narrowed_count == 1 else "candidates"
            reason += f", narrowed to {narrowed_count} {unit}"
        lines.append(f"Staging: {mode} ({reason})")

    consumer_status = canonical.get("consumer_status")
    if consumer_status == "loaded":
        source = _humanize_code(canonical["loaded_source"])
        lines.append(f"Skill load: Loaded {canonical['loaded_skill']} via {source} (verified)")
    elif consumer_status == "load_failed":
        lines.append("Skill load: Failed (not verified)")
    elif consumer_status == "load_deferred":
        lines.append("Skill load: Deferred (SKILL.md over the hook context limit; pointer only)")
    elif consumer_status == "already_loaded":
        lines.append("Skill load: Already loaded earlier in this conversation (Hermes reported it unchanged)")
    elif consumer_status == "explicit_override":
        lines.append("Skill load: Skipped (explicit override)")
    elif consumer_status == "mandatory_conflict":
        lines.append("Skill load: Skipped (mandatory skill conflict)")
    elif not selected:
        lines.append("Skill load: Skipped (no skill selected)")
    elif canonical["advisory_only"]:
        lines.append("Skill load: Not loaded (advisory only)")
    else:
        lines.append("Skill load: Not recorded")

    views = canonical.get("model_skill_views")
    if isinstance(views, list):
        shown = ", ".join(views) if views else "none"
        lines.append(f"Model skill_view loads this turn: {shown}")
        if "skill_refetched" in canonical:
            lines.append(f"Selected skill re-fetched: {'yes' if canonical['skill_refetched'] else 'no'}")

    if canonical["hosted_attempted"]:
        count = canonical["request_count"]
        detail = f"{count} request" + ("s" if count != 1 else "")
        latency = canonical["total_latency_ms"]
        if latency > 0:
            detail += f" in {latency:g} ms"
        error = canonical.get("hosted_error")
        metadata = []
        cost = canonical["total_usage"].get("cost")
        if cost is not None:
            amount = "<$0.00000001" if 0 < cost < 0.00000001 else f"${abs(cost):.8f}".rstrip("0").rstrip(".")
            if error or canonical.get("hosted_succeeded") is False:
                amount = f"{amount} partial"
            metadata.append(amount)
        model = canonical.get("jev_model")
        if model:
            metadata.append(model)
        if metadata:
            detail += f" ({'; '.join(metadata)})"
        if error:
            detail += f"; error: {_humanize_code(error)}"
        lines.append(f"Jev: {detail}")
    else:
        reason = canonical.get("hosted_skip_reason") or canonical.get("bypass_reason")
        suffix = f" ({_humanize_code(reason)})" if reason else ""
        lines.append(f"Jev: Not called{suffix}")

    reason = canonical.get("abstention_reason") or canonical.get("hosted_error")
    if reason and not selected:
        lines.append(f"Reason: {_humanize_code(reason)}")
    gate = canonical.get("hosted_gate")
    if isinstance(gate, Mapping):
        gate_reasons = [
            _humanize_code(item)
            for item in (gate.get("reasons") or ())
            if isinstance(item, str) and item
        ]
        if gate_reasons and not selected:
            lines.append(f"Gate reasons: {', '.join(gate_reasons)}")
        top_candidate = gate.get("top_candidate")
        if isinstance(top_candidate, str) and top_candidate and top_candidate != selected:
            lines.append(f"Top candidate: {top_candidate}")
    offered_names = canonical.get("offered_names")
    if isinstance(offered_names, list) and offered_names:
        offered_count = canonical["offered_count"]
        suffix = f" (first {len(offered_names)} names kept)" if len(offered_names) < offered_count else ""
        lines.append(f"Offered shortlist: {offered_count} of {canonical['candidate_count']}{suffix}")
    lines.append("Task outcome: Unverified")
    return "\n".join(lines)


def format_routing_history(records: Iterable[Mapping[str, Any]]) -> str:
    """Render validated history records as separate readable receipts."""
    return "\n\n".join(
        format_routing_receipt(record.get("receipt"), history_record=record)
        for record in records
    )
