"""Human-readable terminal and chat displays for local Switchyard reports."""
from __future__ import annotations

import os
import shutil
import sys
import textwrap
from collections.abc import Callable, Iterable, Mapping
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
        fallback_reason = staging.get("fallback_reason")
        if isinstance(fallback_reason, str) and fallback_reason:
            reason += f": {_humanize_code(fallback_reason)}"
        narrowed_count = staging["narrowed_count"]
        if narrowed_count:
            unit = "candidate" if narrowed_count == 1 else "candidates"
            reason += f", narrowed to {narrowed_count} {unit}"
        lines.append(f"Staging: {mode} ({reason})")

    consumer_status = canonical.get("consumer_status")
    if consumer_status == "loaded":
        source = _humanize_code(canonical["loaded_source"])
        lines.append(f"Skill load: Loaded {canonical['loaded_skill']} via {source} (verified)")
    elif consumer_status == "setup_needed":
        lines.append("Skill load: Setup needed (automatic preload skipped)")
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


class Display:
    """Rail, labels and measured bars shared by interactive reports and chat."""

    def __init__(self, width: int = 56, *, color: bool = False):
        self.width = max(20, min(width, 96))
        self.color = color
        self.truecolor = color and os.getenv("COLORTERM") in ("truecolor", "24bit")

    @classmethod
    def terminal(cls) -> Display | None:
        stream = sys.stdout
        if not getattr(stream, "isatty", lambda: False)() or os.getenv("TERM") == "dumb":
            return None
        try:
            "╭─╱│├╰█░".encode(getattr(stream, "encoding", None) or "ascii")
        except (UnicodeError, LookupError):
            return None
        return cls(shutil.get_terminal_size().columns, color="NO_COLOR" not in os.environ)

    def paint(self, text: str, code: str) -> str:
        if not self.color or not text:
            return text
        if self.truecolor:
            prefix, _, fg = code.rpartition(";")
            rgb = {"36": "32;180;204", "33": "233;144;57", "32": "28;180;146"}.get(fg)
            if rgb:
                code = ("1;" if prefix else "") + "38;2;" + rgb
        return f"\033[{code}m{text}\033[0m"

    def title(self, name: str) -> str:
        mark = self.paint("╭─", "36") + self.paint("╱", "1;33")
        gap = "  " if len(name) + 16 <= self.width else "\n" + self.paint("│", "36") + "  "
        return mark + self.paint(" Switchyard", "1;36") + gap + self.paint(name, "1")

    def section(self, name: str) -> str:
        if len(name) + 3 > self.width:
            return self.row(name, tone="1")
        rule = "─" * (min(self.width, 59) - len(name) - 5)
        return self.paint("├─ ", "36") + self.paint(name, "1") + (self.paint("  " + rule, "2") if rule else "")

    def row(self, value: str, *, tone: str = "", last: bool = False) -> str:
        prefix = self.paint("╰─ " if last else "│  ", "36")
        wrapped = textwrap.wrap(value, self.width - 3, break_on_hyphens=False) or [""]
        continuation = "   " if last else self.paint("│  ", "36")
        return prefix + ("\n" + continuation).join(
            self.paint(line, tone) if tone else line for line in wrapped
        )

    def rate(self, label: str, count: int, total: int, *, tone: str = "36") -> str:
        """Keep exact fractions alongside the approximate bar. Omit bars on narrow screens."""
        fraction = f"{count}/{total}"
        percent = f"{count / total:.1%}"
        cells = min(16, self.width - 3 - 21 - max(9, len(fraction)) - 11)
        if cells < 6:
            return self.row(f"{label}  {fraction}  {percent}", tone=tone)
        filled = round(cells * count / total)
        bar = self.paint("█" * filled, tone) + self.paint("░" * (cells - filled), "2")
        return (self.paint("│  ", "36") + f"{label:<21}" + bar + f"  {fraction:>9}  "
                + self.paint(f"{percent:>6}", f"1;{tone}"))

    def lines(self, text: str) -> str:
        """Style human-readable lines only. Values cannot supply terminal controls."""
        output = []
        for raw in text.splitlines():
            line = "".join(c for c in raw if c.isprintable())
            if line.startswith(("# ", "## ")) or line == "Routing receipt":
                output.append(self.section(line.lstrip("# ")))
                continue
            if line.strip().startswith("```"):
                continue
            label, sep, value = line.partition(": ")
            if sep and len(label) <= min(30, self.width // 2):
                tone = "1;33" if label in {"Warning", "Credential", "Reason", "Incomplete coverage"} else "1;36"
                output.append(self.row(line).replace(label + sep, self.paint(label + sep, tone), 1))
            else:
                warn = line.startswith(("Could not", "Refusing", "[error]", "[warning]", "Warning"))
                output.append(self.row(line, tone="33" if warn else ""))
        return "\n".join(output)


def command_printer(command: str, display: Display | None) -> Callable[[str], None]:
    """Print the heading only once, even for a multi-step command."""
    if display is None:
        encoding = getattr(sys.stdout, "encoding", None)
        if encoding and encoding.lower() not in ("utf-8", "utf8"):
            return lambda text: print(text.encode(encoding, "replace").decode(encoding))
        return print
    heading = {
        "receipt": "Routing", "status": "Local status", "stats": "Statistics", "test": "Connection",
        "ensure-toolsets": "Toolsets", "lint-skills": "Skill catalog", "scan-catalog": "Catalog scan",
    }.get(command, (command or "Help").capitalize())
    started = False

    def emit(text: str) -> None:
        nonlocal started
        if not started:
            print(display.title(heading))
            started = True
        print(display.lines(text))

    return emit


def format_stats(stats: Mapping[str, Any]) -> str:
    """Compact human companion to the complete stats JSON."""
    effort = stats["reasoning_effort"]
    projection = stats["field_projection"]
    tools = stats["explicit_tools"]
    return "\n".join([
        "## Routing",
        f"Retained: {stats['turns']} turns across {stats['sessions']} sessions",
        f"Selected: {stats['selections']}   ·   Loaded: {stats['skill_loads']}   ·   Re-fetched: {stats['skill_refetched']}",
        f"Hosted: {stats['hosted_attempts']} attempts   ·   {stats['hosted_failures']} failed",
        f"Staging: {stats['staging']['shortlist_hits']} shortlist hits   ·   {stats['staging']['pivot_fallbacks']} pivots",
        "## Effort and tools",
        f"Effort: {effort['lowered']} lowered   ·   {effort['unchanged']} unchanged   ·   {effort['raised']} raised",
        f"Projection: {projection['projected']} projected   ·   {projection['saved_bytes_total']:,} bytes omitted",
        f"Explicit tools: {tools['records']} calls   ·   {tools['error_calls']} errors",
        "Retained records only. Use stats --json for the full breakdown.",
    ])


def format_scan(report: Mapping[str, Any]) -> str:
    """Keep arbitrary file names in the machine report, away from the terminal."""
    coverage = "complete" if report["coverage_complete"] else "incomplete"
    lines = [f"Coverage: {coverage}   ·   {len(report['files'])} files   ·   {report['bytes_read']:,} bytes",
             f"Review: {len(report['findings'])} findings   ·   {len(report['skipped'])} skipped"]
    if report["findings"] or report["skipped"]:
        from collections import Counter

        for group, field in (("findings", "rule"), ("skipped", "reason")):
            counts = Counter(item[field] for item in report[group])
            lines.extend(f"{key}: {n}" for key, n in sorted(counts.items()))
        lines.append("Omit --human for individual paths and hashes.")
    return "\n".join(lines)
