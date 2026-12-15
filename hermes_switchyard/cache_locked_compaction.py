"""Opt-in cache-phase-locked extractive context engine (``switchyard-cache-locked``).

Compaction rewrites the prompt prefix, so firing it while the provider prompt cache
is warm throws that cache away. This engine reads cache telemetry from each response
and defers compaction while the cache is warm (up to a hard safety ceiling), and
compacts early once the cache has gone cold, when a rewrite costs no cache break.
A response that read or wrote at least ``WARM_CACHE_TOKENS`` cached tokens starts a
warm window of ``cache_ttl_seconds``; Hermes' prompt-cache clock overrides that
estimate when a clock source is attached and gives a certain verdict.

The engine subclasses Hermes' built-in ``ContextCompressor`` when it is installed, so
the stock zero-LLM ``prune_tool_results_only``, session lifecycle and anti-thrash state
stay active; offline it falls back to the plain ``ContextEngine`` base.

Scoring is off the live path: at turn end one background Jev batch labels completed
middle messages (kind and retention). By default only structural metadata is sent
(role, tool name, size, age, error marker), never message text. With
``send_excerpts`` on, a redacted excerpt includes up to 400 head and 400 tail
characters of a tool or assistant message. User messages, restricted blocks and
unredactable blocks stay local. ``compress()`` then replaces low-value
scored tool results and superseded assistant text with a one-line tombstone, without
an auxiliary LLM call, and keeps every message, so tool_call pairing stays valid.
The inherited LLM summarizer runs only for a forced ``/compress`` or at or above the
stock threshold; a cold-cache pass below it never calls an LLM.

Each scored batch, deferral, trigger and compaction also appends one closed-set record
to a bounded local ``compaction-history.jsonl`` (event name, counts, sanitized session id,
payload mode and typed error code, never message text).
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import os
import re
import threading
import time
import weakref
from collections import Counter, OrderedDict
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import receipt_history, receipt_state
from .async_decisions import AsyncDecisionService
from .client import hosted_error_detail, request_budget_scope
from .egress_redaction import redact_for_jev
from .host_compat import context_compressor_base, host_cache_phase
from .reasoning_effort_adapter import _effort_scan_reason
from .session_disposal import DeletedSessions
from .tool_history import _is_safe_directory, _is_safe_regular_file

ENGINE_NAME = "switchyard-cache-locked"
# A response that read or wrote at least this many cached tokens leaves a warm cache behind.
WARM_CACHE_TOKENS = 16_000
# How long that cache is assumed warm without a host clock: Anthropic's default 5-minute TTL.
WARM_CACHE_TTL_SECONDS = 300.0
DEFAULT_CACHE_TTL_SECONDS = WARM_CACHE_TTL_SECONDS
# Once the cache is cold, compact extractively from this share of the window (a rewrite is free).
COLD_PROACTIVE_RATIO = 0.65
# Past this share of the window, compact even while warm.
HARD_CEILING_RATIO = 0.88
MAX_BLOCKS_PER_BATCH = 16
MAX_EXCERPT_CHARS = 800
# Head and tail share of a tool or assistant excerpt, so failures at the end stay visible.
EXCERPT_HALF_CHARS = MAX_EXCERPT_CHARS // 2
EXCERPT_GAP = "\n...\n"
MAX_SCAN_CHARS = 4_000
MAX_SCORED_BLOCKS = 512
JEV_DEADLINE_SECONDS = 4.0
TOMBSTONE_PREFIX = "[Switchyard compacted:"
TOMBSTONE_KINDS = frozenset({"superseded_diagnostic", "failed_dead_end"})
KINDS = {
    "hard_user_constraint": "A user requirement, constraint, or decision that must stay in force",
    "active_artifact_or_fix": "Code, config, or a result the current work still builds on",
    "failed_dead_end": "A failed attempt or error that led nowhere",
    "superseded_diagnostic": "Diagnostic output or reasoning that later work replaced",
}
RETENTION_CRITERIA = [
    "Safe to replace with a one-line note",
    "Low utility for the remaining work",
    "Moderate utility; keep",
    "Critical; keep verbatim",
]
_TOOL_NAME_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
_ERROR_LINE_RE = re.compile(r"error|exception|traceback|failed|failure|denied|not found|no such", re.IGNORECASE)

COMPACTION_HISTORY_FILENAME = "compaction-history.jsonl"
COMPACTION_HISTORY_LOCK = "compaction-history.lock"
COMPACTION_HISTORY_SCHEMA = 1
COMPACTION_HISTORY_MAX_RECORDS = 500
COMPACTION_HISTORY_MAX_BYTES = 256 * 1024
COMPACTION_HISTORY_COMPACT_SLACK_RECORDS = 64
COMPACTION_EVENTS = frozenset({
    "batch_scored", "batch_error", "batch_dropped", "warm_deferral", "cold_proactive_trigger",
    "extractive_compaction", "fallback_compaction",
})
_HISTORY_COUNT_FIELDS = ("blocks_scored", "tombstones_written", "reclaimed_bytes", "jev_calls", "jev_errors")
_HISTORY_RECORD_FIELDS = frozenset({"schema", "recorded_at", "event", "session_id", *_HISTORY_COUNT_FIELDS})
_BATCH_FIELDS = frozenset({"payload_mode", "hosted_error_detail"})
_PAYLOAD_MODES = frozenset({"metadata_only", "excerpts"})
# should_compress() decision -> (shared counter, history event).
_PHASE_EVENTS = {
    "warm_cache_deferred": ("warm_deferrals", "warm_deferral"),
    "cold_cache_proactive": ("cold_proactive_triggers", "cold_proactive_trigger"),
}
_COMPACTION_EVENT_FOR = {"extractive_compactions": "extractive_compaction",
                         "fallback_compactions": "fallback_compaction"}
_LAST_HISTORY_LINE_COUNT: tuple[str, int, int, int, int] | None = None

_ContextEngineBase = context_compressor_base()
# True when the base is Hermes' ContextCompressor: its compress() is the LLM summarizer.
_base_compress = getattr(_ContextEngineBase, "compress", None)
_INHERITS_COMPRESSOR = callable(_base_compress) and not getattr(_base_compress, "__isabstractmethod__", False)


def _int(value: Any) -> int:
    return max(0, int(value)) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def _text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            part["text"] for part in content if isinstance(part, dict) and isinstance(part.get("text"), str)
        )
    return ""


def _is_text_only(message: dict[str, Any]) -> bool:
    """True only when content carries plain text (never images or non-text multimodal parts)."""
    content = message.get("content")
    if isinstance(content, str):
        return True
    if isinstance(content, list):
        return all(
            isinstance(part, dict)
            and part.get("type", "text") == "text"
            and isinstance(part.get("text"), str)
            for part in content
        )
    return False


def _block_id(role: str, text: str, scope: str = "") -> str:
    # Full text + session scope hashed: two sessions or identical 800-char heads never share a verdict.
    return hashlib.sha256(f"{scope}\n{role}\n{text}".encode("utf-8")).hexdigest()[:16]


def _head(text: str, limit: int) -> str:
    """Cut ``text`` at a whitespace boundary at or before ``limit`` so no token is split."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    space = max(cut.rfind(" "), cut.rfind("\n"), cut.rfind("\t"))
    return cut[:space] if space > 0 else ""


def _tail(text: str, limit: int) -> str:
    """Last ``limit`` characters of ``text``, starting after a whitespace boundary."""
    if len(text) <= limit:
        return text
    cut = text[-limit:]
    space = min((i for i in (cut.find(" "), cut.find("\n"), cut.find("\t")) if i >= 0), default=-1)
    return cut[space + 1:] if space >= 0 else ""


def _redacted(chunk: str) -> str | None:
    """Redact and collapse whitespace, or None when the chunk is empty or must stay local."""
    if not chunk.strip():
        return None
    redacted, reason = redact_for_jev(chunk)
    if redacted is None or reason is not None:
        return None
    return " ".join(redacted.split()) or None


def _users_after(messages: list[Any]) -> list[int]:
    """For each index, how many user messages follow it (the block's age in turns)."""
    ages = [0] * len(messages)
    seen = 0
    for index in range(len(messages) - 1, -1, -1):
        ages[index] = seen
        message = messages[index]
        if isinstance(message, dict) and message.get("role") == "user":
            seen += 1
    return ages


def _middle_indices(messages: list[Any], first_n: int, last_n: int) -> list[int]:
    """Indices outside system messages, the first ``first_n`` non-system and the last ``last_n``."""
    tail_start = max(0, len(messages) - max(0, last_n))
    head_left = max(0, first_n)
    middle = []
    for index, message in enumerate(messages[:tail_start]):
        if not isinstance(message, dict) or message.get("role") == "system":
            continue
        if head_left:
            head_left -= 1
            continue
        middle.append(index)
    return middle


def _tool_names(messages: list[Any]) -> dict[str, str]:
    names: dict[str, str] = {}
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        calls = message.get("tool_calls")
        for call in calls if isinstance(calls, list) else ():
            if not isinstance(call, dict):
                continue
            function = call.get("function")
            name = function.get("name") if isinstance(function, dict) else None
            if isinstance(call.get("id"), str) and isinstance(name, str):
                names[call["id"]] = name
    return names


def _tool_name(message: dict[str, Any], names: dict[str, str]) -> str:
    name = message.get("name") or names.get(message.get("tool_call_id") or "", "")
    return name if isinstance(name, str) and _TOOL_NAME_RE.fullmatch(name) else "tool"


def _clue(text: str, kind: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if kind == "failed_dead_end":
        lines = [line for line in lines if _ERROR_LINE_RE.search(line)] or lines
    clue = " ".join((lines[0] if lines else "").split())
    return clue if len(clue) <= 100 else clue[:99] + "…"


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8", "surrogatepass"))


# -- bounded local history ----------------------------------------------------
def compaction_history_path() -> Path | None:
    """Profile-owned ``compaction-history.jsonl``, or None when Hermes storage is unavailable."""
    try:
        base = receipt_state._plugin_data_dir()
        return base.expanduser() / COMPACTION_HISTORY_FILENAME if base is not None else None
    except Exception:  # history is diagnostic; an unusable profile path disables it
        return None


def build_compaction_record(
    event: Any, *, blocks_scored: Any = 0, tombstones_written: Any = 0, reclaimed_bytes: Any = 0,
    jev_calls: Any = 0, jev_errors: Any = 0, session_id: Any = None, now: datetime | None = None,
    payload_mode: str | None = None, hosted_error_detail: str | None = None,
) -> dict[str, Any] | None:
    """One closed-set record (event, counts, sanitized session id), or None for an unknown event."""
    if type(event) is not str or event not in COMPACTION_EVENTS:
        return None
    counts = {"blocks_scored": blocks_scored, "tombstones_written": tombstones_written,
              "reclaimed_bytes": reclaimed_bytes, "jev_calls": jev_calls, "jev_errors": jev_errors}
    record = {
        "schema": COMPACTION_HISTORY_SCHEMA,
        "recorded_at": receipt_history.format_timestamp(now or datetime.now(timezone.utc)),
        "event": event,
        "session_id": receipt_history.sanitize_session_id(session_id),
        **{key: value if type(value) is int and value >= 0 else 0 for key, value in counts.items()},
    }
    if payload_mode is not None:
        record["payload_mode"] = payload_mode
    if hosted_error_detail is not None:
        record["hosted_error_detail"] = hosted_error_detail
    return record if validate_compaction_record(record) else None


def validate_compaction_record(record: Any) -> bool:
    """True only when ``record`` matches the closed compaction-history schema exactly."""
    if not isinstance(record, dict) or not _HISTORY_RECORD_FIELDS <= record.keys() <= _HISTORY_RECORD_FIELDS | _BATCH_FIELDS:
        return False
    if type(record["schema"]) is not int or record["schema"] != COMPACTION_HISTORY_SCHEMA:
        return False
    if receipt_history.parse_timestamp(record["recorded_at"]) is None:
        return False
    if type(record["event"]) is not str or record["event"] not in COMPACTION_EVENTS:
        return False
    # Older rows have neither field. Only attempted batches have a payload.
    if "payload_mode" in record and (
        record["event"] not in {"batch_scored", "batch_error"} or record["jev_calls"] != 1
        or type(record["payload_mode"]) is not str or record["payload_mode"] not in _PAYLOAD_MODES
    ):
        return False
    if "hosted_error_detail" in record and (
        record["event"] != "batch_error" or record["jev_errors"] != 1
        or type(record["hosted_error_detail"]) is not str
        or record["hosted_error_detail"] not in receipt_state.HOSTED_ERROR_DETAILS
    ):
        return False
    session = record["session_id"]
    if session is not None and receipt_history.sanitize_session_id(session) != session:
        return False
    return all(type(record[key]) is int and record[key] >= 0 for key in _HISTORY_COUNT_FIELDS)


def _encode_record(record: Mapping[str, Any]) -> str:
    return json.dumps(record, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)


def append_compaction_record(
    record: Mapping[str, Any] | None,
    *,
    path: Path | str | None = None,
    max_records: int = COMPACTION_HISTORY_MAX_RECORDS,
    max_bytes: int = COMPACTION_HISTORY_MAX_BYTES,
    slack_records: int = COMPACTION_HISTORY_COMPACT_SLACK_RECORDS,
) -> bool:
    """Append one valid record to the bounded history under its lock; never raises.

    The same contract as ``tool-history.jsonl``: a 0700 directory and 0600 file, an O(1)
    append while within bounds, and an atomic compaction to the newest ``max_records``
    valid lines once the slack or byte limit is reached or the file needs repair.
    """
    try:
        global _LAST_HISTORY_LINE_COUNT
        plain = dict(record) if isinstance(record, Mapping) else None
        if not validate_compaction_record(plain):
            return False
        target = Path(path) if path is not None else compaction_history_path()
        if target is None:
            return False
        target = target.expanduser()
        directory = receipt_state._ensure_private_dir(target.parent)
        if not _is_safe_directory(directory) or target.is_symlink():
            return False
        encoded = _encode_record(plain)
        if len(encoded) + 1 > max_bytes:
            return False
        with receipt_history._HistoryLock(directory / COMPACTION_HISTORY_LOCK) as locked:
            if not locked:
                return False
            try:
                before = target.lstat()
            except FileNotFoundError:
                before = None
            if before is not None and not _is_safe_regular_file(before):
                return False
            key = str(target)
            cached = _LAST_HISTORY_LINE_COUNT
            if (
                before is not None
                and before.st_size + len(encoded) + 1 <= max_bytes
                and receipt_history._ends_with_newline(target, before.st_size)
                and (os.name == "nt" or not before.st_mode & 0o077)
            ):
                identity = (key, before.st_dev, before.st_ino, before.st_size)
                if cached is not None and cached[:4] == identity:
                    line_count = cached[4]
                else:
                    line_count = len(receipt_history._read_lines(target, max_bytes))
                if line_count + 1 <= max_records + max(0, slack_records):
                    if not receipt_history._append_line(target, encoded, before):
                        return False
                    after = target.lstat()
                    _LAST_HISTORY_LINE_COUNT = (key, after.st_dev, after.st_ino, after.st_size, line_count + 1)
                    return True
            valid_lines: list[str] = []
            for line in receipt_history._read_lines(target, max_bytes) if before is not None else []:
                try:
                    parsed = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if validate_compaction_record(parsed):
                    valid_lines.append(_encode_record(parsed))
            valid_lines.append(encoded)
            trimmed = receipt_history._trim(valid_lines, max_records, max(len(encoded) + 1, max_bytes - max_bytes // 8))
            if not receipt_history._write_lines(target, trimmed):
                return False
            after = target.lstat()
            _LAST_HISTORY_LINE_COUNT = (key, after.st_dev, after.st_ino, after.st_size, len(trimmed))
            return True
    except Exception:  # history is diagnostic; it never affects compaction
        return False


def read_compaction_history(
    path: Path | str | None = None,
    since: timedelta | None = None,
    *,
    now: datetime | None = None,
    max_bytes: int = COMPACTION_HISTORY_MAX_BYTES,
) -> list[dict[str, Any]]:
    """Valid retained records, oldest first; empty when the file is missing or unsafe. Never raises."""
    try:
        target = Path(path) if path is not None else compaction_history_path()
        if target is None:
            return []
        target = target.expanduser()
        if not _is_safe_directory(target.parent) or not _is_safe_regular_file(target.lstat()):
            return []
        cutoff = None
        if since is not None:
            moment = now or datetime.now(timezone.utc)
            cutoff = (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)) - since
        records: list[dict[str, Any]] = []
        for line in receipt_history._read_lines(target, max_bytes):
            try:
                parsed = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not validate_compaction_record(parsed):
                continue
            if cutoff is not None and receipt_history.parse_timestamp(parsed["recorded_at"]) < cutoff:
                continue
            records.append(parsed)
        return records
    except Exception:  # a missing or unreadable history reads as empty
        return []


def compaction_stats(
    path: Path | str | None = None,
    since: timedelta | None = None,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Totals over the retained history; local file read only, never network.

    ``warm_deferrals`` and ``cold_proactive_triggers`` count recorded decisions: one
    ``should_compress()`` check repeated for the same prompt size is recorded once.
    ``reclaimed_bytes`` counts only the UTF-8 bytes extractive tombstones removed.
    """
    return compute_compaction_stats(read_compaction_history(path, since, now=now))


def compute_compaction_stats(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate validated rows. A client setup failure is not a scoring attempt."""
    by_event = Counter(record["event"] for record in records)
    attempts = [r for r in records if r["event"] in {"batch_error", "batch_scored"} and r["jev_calls"]]
    failures = [r for r in attempts if r["event"] == "batch_error"]
    errors = Counter(r.get("hosted_error_detail", "unknown") for r in failures)
    modes = Counter(r.get("payload_mode", "unknown") for r in attempts)
    failed_modes = Counter(r.get("payload_mode", "unknown") for r in failures)
    stamps = sorted(record["recorded_at"] for record in records)
    return {
        "records": len(records),
        "sessions": len({record["session_id"] for record in records if record["session_id"]}),
        "by_event": dict(sorted(by_event.items())),
        "scoring": {
            "attempts": len(attempts),
            "failures": len(failures),
            "preflight_errors": by_event["batch_error"] - len(failures),
            "by_error_detail": dict(sorted(errors.items())),
            "by_payload_mode": {
                mode: {"attempts": count, "failures": failed_modes[mode]} for mode, count in sorted(modes.items())
            },
        },
        **{key: sum(record[key] for record in records) for key in _HISTORY_COUNT_FIELDS},
        "warm_deferrals": by_event["warm_deferral"],
        "cold_proactive_triggers": by_event["cold_proactive_trigger"],
        "extractive_compactions": by_event["extractive_compaction"],
        "fallback_compactions": by_event["fallback_compaction"],
        "batches_dropped": by_event["batch_dropped"],
        "first_recorded_at": stamps[0] if stamps else None,
        "last_recorded_at": stamps[-1] if stamps else None,
    }


class _SharedScorer:
    """Thread-safe state every clone shares: Jev client, worker pool, scores, counters."""

    def __init__(self, client_factory: Callable[[], Any], enabled: Callable[[], bool],
                 service: AsyncDecisionService | None, clock: Callable[[], float],
                 send_excerpts: bool, excerpts_allowed: Callable[[], bool] | None,
                 history_path: Path | str | None = None,
                 history_service: AsyncDecisionService | None = None,
                 deleted_sessions: DeletedSessions | None = None) -> None:
        self.client_factory = client_factory
        self.enabled = enabled
        self.clock = clock
        self._send_excerpts = send_excerpts is True
        self._excerpts_allowed = excerpts_allowed
        # None resolves compaction_history_path() at each write, so the active profile is followed.
        self.history_path = Path(history_path) if history_path is not None else None
        self.service = service or AsyncDecisionService(max_workers=1, max_pending=4, ttl_seconds=3600.0)
        # Dedicated nonblocking writer so history locks/fsync never stall live hooks or compete with Jev batches.
        self.history_service = history_service or AsyncDecisionService(
            max_workers=1, max_pending=32, ttl_seconds=60.0
        )
        self.lock = threading.Lock()
        self._history_cond = threading.Condition(self.lock)
        self._history_seq = 0
        self._history_pending = 0
        self._history_closing = False
        # block_id -> (kind, retention), or None for a block that must stay local.
        self.scores: OrderedDict[str, tuple[str, int] | None] = OrderedDict()
        self.in_flight: set[str] = set()
        self._retired_sessions = deleted_sessions or DeletedSessions()
        self._block_sessions: dict[str, str] = {}
        self._engines: weakref.WeakSet[CacheLockedContextEngine] = weakref.WeakSet()
        self.counts = dict.fromkeys((
            "warm_deferrals", "cold_proactive_triggers", "extractive_compactions", "fallback_compactions",
            "blocks_scored", "tombstones_written", "jev_calls", "jev_errors", "batches_dropped",
        ), 0)

    def can_send_excerpts(self) -> bool:
        """The host can revoke the registration's opt-in, never enable it mid-session."""
        if self._send_excerpts and self._excerpts_allowed is not None:
            try:
                allowed = self._excerpts_allowed() is True
            except Exception:  # unreadable opt-in keeps text local
                allowed = False
            if not allowed:
                self._send_excerpts = False
        return self._send_excerpts

    def count(self, key: str, amount: int = 1) -> None:
        with self.lock:
            self.counts[key] += amount

    def _write_record(self, record: Mapping[str, Any]) -> None:
        try:
            path = self.history_path if self.history_path is not None else compaction_history_path()
            if path is not None:
                append_compaction_record(record, path=path)
        except Exception:
            pass

    def record(self, event: str, *, session_id: str | None = None, **fields: Any) -> None:
        """Append one closed-set event to the local history; telemetry never affects compaction."""
        try:
            self._write_record(build_compaction_record(event, session_id=session_id, **fields))
        except Exception:
            pass

    def record_async(self, event: str, *, session_id: str | None = None, **counts: int) -> None:
        """Queue one history write off the live turn path; drops silently if busy."""
        try:
            record = build_compaction_record(event, session_id=session_id, **counts)
            with self._history_cond:
                if self._history_closing:
                    return
                self._history_seq += 1
                seq = self._history_seq
                self._history_pending += 1

            def _run() -> None:
                try:
                    self._write_record(record)
                finally:
                    with self._history_cond:
                        self._history_pending = max(0, self._history_pending - 1)
                        if self._history_pending == 0:
                            self._history_cond.notify_all()

            submitted = False
            try:
                submitted = self.history_service.submit(("compaction_history", seq), _run)
            finally:
                if not submitted:
                    with self._history_cond:
                        self._history_pending = max(0, self._history_pending - 1)
                        if self._history_pending == 0:
                            self._history_cond.notify_all()
        except Exception:
            pass

    def is_retired(self, session_scope: str | None) -> bool:
        return session_scope in self._retired_sessions

    def dispose_sessions(self, session_ids: frozenset[str]) -> None:
        """Clear cached block scores and reset live engine handles for deleted sessions."""
        with self.lock:
            self._retired_sessions.update(session_ids)
            for block in [block for block, owner in self._block_sessions.items() if owner in session_ids]:
                del self._block_sessions[block]
                self.scores.pop(block, None)
                self.in_flight.discard(block)
            engines = tuple(self._engines)
        self.service.cancel_where(
            lambda key: isinstance(key, tuple)
            and len(key) == 3
            and key[0] == "cache_locked_batch"
            and key[1] in session_ids
        )
        for engine in engines:
            engine._dispose_session(session_ids)

    def remember(
        self,
        block_id: str,
        value: tuple[str, int] | None,
        *,
        session_scope: str | None = None,
    ) -> None:
        with self.lock:
            if self.is_retired(session_scope):
                return
            if session_scope is not None:
                self._block_sessions[block_id] = session_scope
            self.scores[block_id] = value
            self.scores.move_to_end(block_id)
            while len(self.scores) > MAX_SCORED_BLOCKS:
                evicted, _ = self.scores.popitem(last=False)
                if evicted not in self.in_flight:
                    self._block_sessions.pop(evicted, None)

    def score(self, block_id: str) -> tuple[str, int] | None:
        with self.lock:
            return self.scores.get(block_id)

    def claim(self, block_id: str, *, session_scope: str | None = None) -> bool:
        """Reserve an unscored block for one batch; False when known or already queued."""
        with self.lock:
            if self.is_retired(session_scope) or block_id in self.scores or block_id in self.in_flight:
                return False
            if session_scope is not None:
                self._block_sessions[block_id] = session_scope
            self.in_flight.add(block_id)
            return True

    def release(self, block_ids: list[str]) -> None:
        with self.lock:
            self.in_flight.difference_update(block_ids)
            for block_id in block_ids:
                if block_id not in self.scores:
                    self._block_sessions.pop(block_id, None)

    def score_batch(self, blocks: list[dict[str, Any]], block_ids: list[str],
                    session_id: str | None = None, session_scope: str | None = None) -> None:
        event: tuple[str, dict[str, Any]] | None = None
        scope = session_scope if session_scope is not None else session_id
        try:
            if not self.enabled() or self.is_retired(scope):
                return
            questions: dict[str, dict[str, Any]] = {}
            for i in range(len(blocks)):
                questions[f"b{i}_kind"] = {
                    "type": "choice", "criteria": dict(KINDS),
                    "instructions": f"What role does conversation block {i} play in the ongoing work?",
                }
                questions[f"b{i}_retention"] = {
                    "type": "score", "criteria": list(RETENTION_CRITERIA),
                    "instructions": f"How much must block {i} stay verbatim for the remaining work?",
                }
            state = {
                "purpose": "Label completed conversation blocks for local context compaction.",
                "blocks": [{"block": i, **block} for i, block in enumerate(blocks)],
            }
            payload_mode = "excerpts" if any("excerpt" in block for block in blocks) else "metadata_only"
            called = False
            try:
                with contextlib.closing(self.client_factory()) as client:
                    if not self.enabled():
                        return
                    if payload_mode == "excerpts" and not self.can_send_excerpts():
                        self.count("batches_dropped")
                        event = ("batch_dropped", {})
                        return
                    with request_budget_scope(client, max_requests=1, deadline_seconds=JEV_DEADLINE_SECONDS):
                        self.count("jev_calls")
                        called = True
                        response = client.decide(state, questions, public_or_sanitized_data_ack=True)
                answers = response.get("answers") if isinstance(response, dict) else None
                if not isinstance(answers, dict) or answers.keys() != questions.keys():
                    raise TypeError("Incomplete Jev batch")
                scores = []
                for i, block_id in enumerate(block_ids):
                    kind_entry = answers.get(f"b{i}_kind")
                    retention_entry = answers.get(f"b{i}_retention")
                    if not isinstance(kind_entry, dict) or not isinstance(retention_entry, dict):
                        raise TypeError("Jev answer entry must be an object")
                    kind = kind_entry.get("choice")
                    retention = retention_entry.get("score")
                    if (type(kind) is not str or kind not in KINDS or type(retention) not in (int, float)
                            or not 0 <= retention <= 3):
                        raise TypeError("Invalid Jev compaction score")
                    scores.append((block_id, (kind, round(retention))))
            except Exception as exc:  # fail open without persisting provider text
                detail = hosted_error_detail(exc)
                if called and detail in {"http_403_policy", "http_403_moderation"}:
                    # Do not keep resubmitting the same rejected prefix on every turn.
                    # A local-only entry is never eligible for a tombstone.
                    for block_id in block_ids:
                        self.remember(block_id, None, session_scope=scope)
                self.count("jev_errors")
                event = ("batch_error", {"jev_calls": int(called), "jev_errors": 1,
                                         "payload_mode": payload_mode if called else None,
                                         "hosted_error_detail": detail})
                return
            for block_id, score in scores:
                self.remember(block_id, score, session_scope=scope)
            self.count("blocks_scored", len(scores))
            event = ("batch_scored", {"blocks_scored": len(scores), "jev_calls": 1, "payload_mode": payload_mode})
        finally:
            self.release(block_ids)
            if event is not None:  # after release: a slow history write never holds blocks in flight
                self.record(event[0], session_id=session_id, **event[1])

    def close(self, *, drain_timeout: float = 1.5) -> None:
        self.service.shutdown()
        deadline = time.monotonic() + max(0.0, float(drain_timeout))
        with self._history_cond:
            self._history_closing = True
            while self._history_pending > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._history_cond.wait(timeout=remaining)
        self.history_service.shutdown()


class CacheLockedContextEngine(_ContextEngineBase):
    """Hermes context engine that times compaction to the provider prompt-cache phase."""

    name = ENGINE_NAME

    def __init__(
        self,
        client_factory: Callable[[], Any] | None = None,
        *,
        enabled: Callable[[], bool] = lambda: True,
        cache_ttl_seconds: float = WARM_CACHE_TTL_SECONDS,
        service: AsyncDecisionService | None = None,
        clock: Callable[[], float] = time.monotonic,
        warm_cache_tokens: int = WARM_CACHE_TOKENS,
        hard_ceiling_ratio: float = HARD_CEILING_RATIO,
        cold_proactive_ratio: float = COLD_PROACTIVE_RATIO,
        send_excerpts: bool = False,
        excerpts_allowed: Callable[[], bool] | None = None,
        history_path: Path | str | None = None,
        history_service: AsyncDecisionService | None = None,
        deleted_sessions: DeletedSessions | None = None,
        _shared: _SharedScorer | None = None,
    ) -> None:
        if _shared is None:
            if client_factory is None:
                raise ValueError("client_factory is required")
            _shared = _SharedScorer(
                client_factory, enabled, service, clock, send_excerpts, excerpts_allowed,
                history_path, history_service=history_service, deleted_sessions=deleted_sessions,
            )
        if _INHERITS_COMPRESSOR:
            # Model and window arrive later through update_model(); quiet keeps construction silent.
            super().__init__(model="", threshold_percent=0.75, protect_first_n=3, protect_last_n=6,
                             quiet_mode=True)
        self._shared = _shared
        self.cache_ttl_seconds = float(cache_ttl_seconds)
        self.warm_cache_tokens = int(warm_cache_tokens)
        self.hard_ceiling_ratio = hard_ceiling_ratio
        self.cold_proactive_ratio = cold_proactive_ratio
        # A CacheWindow, its payload, or an agent Hermes' prompt-cache clock can read; None = own estimate.
        self.cache_clock_source: Any = None
        self.context_length = 0  # set before threshold_tokens: no model-metadata probe before update_model()
        self.threshold_tokens = 0
        self.threshold_percent = 0.75
        self.protect_first_n = 3
        self.protect_last_n = 6
        self.emit_automatic_compaction_status = True
        self.model = self.base_url = self.provider = self.api_mode = ""
        self.api_key = ""
        self._state_lock = threading.Lock()
        self._awaiting_session = False
        self._reset_cache_state()
        with self._shared.lock:
            self._shared._engines.add(self)

    def _reset_cache_state(self, *, keep_scope: bool = False) -> None:
        self.last_prompt_tokens = 0
        self.last_completion_tokens = 0
        self.last_total_tokens = 0
        self.compression_count = 0
        self.last_cache_read_tokens = 0
        self.last_cache_write_tokens = 0
        self.last_cache_hit_ratio = 0.0
        self.last_response_ts = 0.0
        self.responses_seen = 0
        self._last_warm_ts: float | None = None
        self._last_cache_tokens = 0
        # blocks_scored when a cold pass below the stock threshold last ran; retry only on new scores.
        self._cold_pass_scored = -1
        if not keep_scope:
            self._session_scope = f"eng-{id(self)}-{self._shared.clock()}"
        # The Hermes session id for history records; the internal scope above is never recorded.
        self._history_session_id: str | None = None
        # (decision, prompt tokens, responses seen) of the last recorded deferral or trigger.
        self._last_phase_key: tuple[str, Any, int] | None = None

    def _dispose_session(self, session_ids: frozenset[str]) -> None:
        with self._state_lock:
            # An unidentified reset cannot own scores. Drop its local cache
            # counters conservatively since we cannot rule out a match.
            if self._awaiting_session or self._session_scope in session_ids:
                self.cache_clock_source = None
                self._reset_cache_state(keep_scope=True)

    # -- per-agent copies -------------------------------------------------
    @property
    def send_excerpts(self) -> bool:
        return self._shared.can_send_excerpts()

    def clone_for_agent(self) -> CacheLockedContextEngine:
        """Fresh token/cache state; the scorer, worker pool, scores and counters stay shared."""
        clone = type(self)(
            cache_ttl_seconds=self.cache_ttl_seconds, warm_cache_tokens=self.warm_cache_tokens,
            hard_ceiling_ratio=self.hard_ceiling_ratio, cold_proactive_ratio=self.cold_proactive_ratio,
            _shared=self._shared,
        )
        for attr in ("model_thresholds", "_config_threshold_percent", "_base_threshold_percent"):
            if attr in self.__dict__:
                value = self.__dict__[attr]
                setattr(clone, attr, dict(value) if isinstance(value, dict) else value)
        for attr in ("context_length", "threshold_percent", "threshold_tokens", "protect_first_n", "protect_last_n",
                     "emit_automatic_compaction_status", "model", "base_url", "api_key", "provider", "api_mode"):
            setattr(clone, attr, getattr(self, attr))
        return clone

    def __deepcopy__(self, memo: dict[int, Any]) -> CacheLockedContextEngine:
        return self.clone_for_agent()

    # -- usage and triggering ------------------------------------------------
    def update_from_response(self, usage: dict[str, Any]) -> None:
        scope = self._session_scope
        if self._shared.is_retired(scope):
            return
        usage = usage if isinstance(usage, dict) else {}
        prompt = _int(usage.get("prompt_tokens"))
        completion = _int(usage.get("completion_tokens"))
        total = usage.get("total_tokens")
        total = _int(total) if total is not None else prompt + completion
        cache_read = usage.get("cache_read_tokens")
        if cache_read is None:
            cache_read = usage.get("cache_read_input_tokens")
        cache_write = usage.get("cache_write_tokens")
        if cache_write is None:
            cache_write = usage.get("cache_creation_input_tokens")
        now = self._shared.clock()
        with self._state_lock:
            if scope != self._session_scope or self._shared.is_retired(scope):
                return
            if _INHERITS_COMPRESSOR:
                # Stock bookkeeping: the anti-thrash verdict pairs the real prompt count with the last compaction.
                super().update_from_response(
                    {**usage, "prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": total})
            self.last_prompt_tokens, self.last_completion_tokens, self.last_total_tokens = prompt, completion, total
            if "prompt_tokens" not in usage:
                return  # an empty usage reading says nothing about the cache
            self.last_cache_read_tokens = _int(cache_read)
            self.last_cache_write_tokens = _int(cache_write)
            self.last_cache_hit_ratio = self.last_cache_read_tokens / max(prompt, 1)
            self.last_response_ts = now
            self.responses_seen += 1
            # A fresh write leaves a warm cache just like a read.
            cached = max(self.last_cache_read_tokens, self.last_cache_write_tokens)
            self._last_warm_ts = now if cached >= self.warm_cache_tokens else None
            self._last_cache_tokens = cached

    def hard_ceiling(self) -> int:
        reserve = max(
            0,
            _int(getattr(self, "output_reservation", 0) or getattr(self, "max_output_tokens", 0)),
        )
        usable = max(0, self.context_length - reserve) if reserve < self.context_length else self.context_length
        ceiling = int(usable * self.hard_ceiling_ratio)
        return max(self.threshold_tokens, min(usable, ceiling)) if usable > 0 else self.threshold_tokens

    def cache_phase(self) -> str:
        """``unknown`` before any response, else ``warm``, ``cold`` or ``lukewarm``.

        A certain verdict from Hermes' prompt-cache clock wins. Otherwise the cache is warm for
        ``cache_ttl_seconds`` after a response that read or wrote ``warm_cache_tokens``, and cold
        once that time passes or when the last response neither read nor wrote any cache.
        """
        host_phase = host_cache_phase(self.cache_clock_source)
        if host_phase is not None:
            return host_phase
        if self.responses_seen <= 0:
            return "unknown"
        if self._last_cache_tokens == 0:
            return "cold"
        elapsed = self._shared.clock() - self.last_response_ts
        if elapsed >= self.cache_ttl_seconds:
            return "cold"
        return "warm" if self._last_warm_ts is not None else "lukewarm"

    def _decide_compression(self, prompt_tokens: int | None = None) -> tuple[bool, str | None]:
        if self._shared.is_retired(self._session_scope):
            return False, None
        tokens = prompt_tokens if prompt_tokens is not None else max(self.last_prompt_tokens, 0)
        if self.context_length <= 0 or self.threshold_tokens <= 0:
            return False, None
        if tokens >= self.hard_ceiling():
            return True, "hard_ceiling"
        phase = self.cache_phase()
        if tokens >= self.threshold_tokens and phase == "warm":
            return False, "warm_cache_deferred"
        cold_threshold = min(self.threshold_tokens, int(self.context_length * self.cold_proactive_ratio))
        if phase == "cold" and tokens >= cold_threshold:
            # Below the stock threshold a cold pass is extractive only; retry once new scores land.
            if tokens >= self.threshold_tokens or self._cold_pass_scored != self._blocks_scored():
                return True, "cold_cache_proactive"
            return False, None
        if tokens >= self.threshold_tokens:
            return True, None
        return False, None

    def _blocks_scored(self) -> int:
        with self._shared.lock:
            return self._shared.counts["blocks_scored"]

    def _summarizer_block_reason(self, tokens: int) -> str | None:
        """The stock anti-thrash or cooldown block reason for a pass that may reach the summarizer."""
        if not _INHERITS_COMPRESSOR or tokens < self.threshold_tokens:
            return None
        try:
            if self._automatic_compression_blocked():
                return self._compression_block_reason() or "blocked"
        except Exception:  # drifted host guard: do not block
            return None
        return None

    def should_compress_info(self, prompt_tokens: int | None = None) -> tuple[bool, str | None]:
        """Return ``(should_compress, block_reason)``.

        Intentional warm-cache deferrals return ``(False, None)`` rather than a block reason so
        Hermes does not emit an overflow-blocked user warning or double-count deferrals. A stock
        anti-thrash or cooldown block at or above the threshold is reported like the built-in engine.
        """
        should, _ = self._decide_compression(prompt_tokens)
        if should:
            tokens = prompt_tokens if prompt_tokens is not None else max(self.last_prompt_tokens, 0)
            reason = self._summarizer_block_reason(tokens)
            if reason is not None:
                return False, reason
        return should, None

    def should_compress(self, prompt_tokens: int | None = None) -> bool:
        scope = self._session_scope
        _, decision = self._decide_compression(prompt_tokens)
        phase_event = _PHASE_EVENTS.get(decision)
        key = (decision, prompt_tokens if prompt_tokens is not None else self.last_prompt_tokens,
               self.responses_seen) if phase_event else None
        with self._state_lock:
            if scope != self._session_scope or self._shared.is_retired(scope):
                return False
            record = key != self._last_phase_key
            self._last_phase_key = key
        if phase_event is not None:
            counter, event = phase_event
            self._shared.count(counter)
            # Hermes re-checks one prompt size within a turn; record that decision once.
            if record:
                self._record(event)
        return self.should_compress_info(prompt_tokens)[0]

    def _record(self, event: str, **counts: int) -> None:
        self._shared.record_async(event, session_id=self._history_session_id, **counts)

    def update_model(self, model: str, context_length: int, base_url: str = "", api_key: str = "",
                     provider: str = "", api_mode: str = "", **kwargs: Any) -> None:
        super().update_model(model, context_length, base_url=base_url, api_key=api_key,
                             provider=provider, api_mode=api_mode, **kwargs)
        self.model, self.base_url, self.api_key, self.provider, self.api_mode = (
            model, base_url, api_key, provider, api_mode)

    def bind_session_state(self, session_db: Any = None, session_id: str = "", **kwargs: Any) -> None:
        """Hermes binds the replacement row after a reset-only /new, /resume or /branch."""
        bind = getattr(super(), "bind_session_state", None)
        if callable(bind):
            bind(session_db, session_id, **kwargs)
        with self._state_lock:
            if self._awaiting_session and isinstance(session_id, str) and session_id.strip():
                self._bind_scoring_session(session_id.strip())

    def _bind_scoring_session(self, scope: str) -> bool:
        """Bind the exact queue owner and a separately sanitized history ID under the state lock."""
        retired = self._shared.is_retired(scope)
        if retired and self._history_session_id is not None:
            return False  # A late start for a deleted session cannot replace the live one.
        self._awaiting_session = False
        self._session_scope = scope
        if retired:
            self.cache_clock_source = None
            self._reset_cache_state(keep_scope=True)
            return False
        self._history_session_id = receipt_history.sanitize_session_id(scope)
        return True

    def on_session_start(self, session_id: str, **kwargs: Any) -> None:
        # Hermes 1.0 passes no clock source here; one is used only when a host or caller attaches it.
        with self._state_lock:
            if isinstance(session_id, str) and session_id.strip():
                if not self._bind_scoring_session(session_id.strip()):
                    return
            source = kwargs.get("prompt_cache_window", kwargs.get("agent"))
            if source is not None:
                self.cache_clock_source = source
        super().on_session_start(session_id, **kwargs)

    def on_session_reset(self) -> None:
        scope = self._session_scope
        super().on_session_reset()
        with self._state_lock:
            if scope != self._session_scope:
                return
            self.cache_clock_source = None
            self._reset_cache_state(keep_scope=self._shared.is_retired(scope))
            # Never dispatch under a generated ID that a deletion cannot match.
            self._awaiting_session = True

    # -- off-path scoring ----------------------------------------------------
    def on_turn_complete(self, messages: list[dict[str, Any]], usage: dict[str, Any] | None = None,
                         **kwargs: Any) -> None:
        """Queue one background Jev batch for unscored middle blocks; never waits."""
        try:
            shared = self._shared
            if not isinstance(messages, list) or not shared.enabled():
                return None
            with self._state_lock:
                if self._awaiting_session:
                    return None
                scope, history_id = self._session_scope, self._history_session_id
            if shared.is_retired(scope):
                return None
            names = _tool_names(messages)
            ages = _users_after(messages)
            send_excerpts = self.send_excerpts
            blocks: list[dict[str, Any]] = []
            block_ids: list[str] = []
            for index in _middle_indices(messages, self.protect_first_n, self.protect_last_n):
                if len(blocks) >= MAX_BLOCKS_PER_BATCH:
                    break
                message = messages[index]
                role = message.get("role")
                if role not in ("assistant", "tool"):
                    continue
                if role == "assistant" and self._has_assistant_sidecar(message):
                    continue
                if not _is_text_only(message):
                    continue
                text = _text(message)
                if not text.strip() or text.startswith(TOMBSTONE_PREFIX):
                    continue
                block_id = _block_id(role, text, scope)
                if not shared.claim(block_id, session_scope=scope):
                    continue
                block: dict[str, Any] = {"role": role}
                if role == "tool":
                    block["tool_name"] = _tool_name(message, names)
                if send_excerpts:
                    excerpt = self._excerpt(text, head_tail=role != "user")
                    if excerpt is None:
                        shared.remember(block_id, None, session_scope=scope)  # keep restricted blocks local
                        shared.release([block_id])
                        continue
                    block["excerpt"] = excerpt
                else:
                    # Metadata only: no message text leaves the host.
                    block.update(char_count=len(text), age_turns=ages[index],
                                 has_error_marker=bool(_ERROR_LINE_RE.search(text)))
                blocks.append(block)
                block_ids.append(block_id)
            if not blocks:
                return None
            key = ("cache_locked_batch", scope, hashlib.sha256("".join(block_ids).encode("ascii")).hexdigest()[:16])
            job = functools.partial(
                shared.score_batch, blocks, block_ids,
                session_id=history_id, session_scope=scope,
            )
            if not shared.service.submit(key, job):
                shared.release(block_ids)
                shared.count("batches_dropped")
                self._record("batch_dropped")
            elif shared.is_retired(scope):
                shared.service.cancel_where(lambda item: item == key)
                shared.release(block_ids)
        except Exception:  # an observer must never affect the turn
            pass
        return None

    @staticmethod
    def _excerpt(text: str, *, head_tail: bool = False) -> str | None:
        """Redacted, whitespace-collapsed excerpt, or None to keep the block local.

        A user message gives its first 800 characters. With ``head_tail`` a longer tool or
        assistant message gives 400 head and 400 tail characters joined by ``EXCERPT_GAP``,
        so a failure at the end of a long output stays visible.
        """
        if _effort_scan_reason(text) is not None:
            return None
        head = _redacted(_head(text, MAX_SCAN_CHARS))
        if head is None:
            return None
        if not head_tail or (len(text) <= MAX_SCAN_CHARS and len(head) <= MAX_EXCERPT_CHARS):
            return _head(head, MAX_EXCERPT_CHARS) or None
        tail = _redacted(_tail(text, MAX_SCAN_CHARS))
        if tail is None:
            return None
        head, tail = _head(head, EXCERPT_HALF_CHARS), _tail(tail, EXCERPT_HALF_CHARS)
        return f"{head}{EXCERPT_GAP}{tail}" if head or tail else None

    # -- compaction ----------------------------------------------------------
    _ASSISTANT_SIDECAR_KEYS = ("tool_calls", "reasoning_details", "codex_message_items", "reasoning_content", "reasoning")
    _TOMBSTONE_STALE_KEYS = ("_row_id", "_db_row_snapshot", "message_uid")

    @classmethod
    def _has_assistant_sidecar(cls, message: dict[str, Any]) -> bool:
        return any(bool(message.get(key)) for key in cls._ASSISTANT_SIDECAR_KEYS)

    def compress(self, messages: list[dict[str, Any]], current_tokens: int | None = None,
                 focus_topic: str | None = None, force: bool = False,
                 memory_context: str = "", **kwargs: Any) -> list[dict[str, Any]]:
        scope = self._session_scope
        if self._shared.is_retired(scope):
            return messages
        tokens = current_tokens if current_tokens is not None else max(self.last_prompt_tokens, 0)
        # Explicit /compress (force=True) runs directly on the untombstoned transcript so a
        # focused summary never loses details to prior extractive tombstoning.
        if force:
            result = self._summarize(
                messages, current_tokens=tokens, focus_topic=focus_topic, force=True,
                memory_context=memory_context, **kwargs,
            )
            if result is None:
                return messages
            return self._compacted(result, "fallback_compactions", scope=scope, strip_persistence=True, count_pass=False)
        # The LLM summarizer is only for /compress or at or above the stock threshold (the hard
        # ceiling is never below it). A cold-cache pass below the threshold stays extractive.
        summarizer_allowed = tokens >= self.threshold_tokens
        out = [dict(message) if isinstance(message, dict) else message for message in messages]
        names = _tool_names(out)
        tombstones = chars_saved = bytes_saved = 0
        for index in _middle_indices(out, self.protect_first_n, self.protect_last_n):
            message = out[index]
            role = message.get("role")
            if role not in ("tool", "assistant"):
                continue
            if role == "assistant" and self._has_assistant_sidecar(message):
                continue
            if not _is_text_only(message):
                continue
            text = _text(message)
            if not text.strip() or text.startswith(TOMBSTONE_PREFIX):
                continue
            score = self._shared.score(_block_id(role, text, scope))
            if score is None or score[0] not in TOMBSTONE_KINDS or score[1] > 1:
                continue
            label = _tool_name(message, names) if role == "tool" else "assistant"
            tombstone = f"{TOMBSTONE_PREFIX} {label} ({score[0]}) — {_clue(text, score[0])}]"
            if len(tombstone) >= len(text):
                continue
            message["content"] = tombstone
            for stale_key in self._TOMBSTONE_STALE_KEYS:
                message.pop(stale_key, None)
            tombstones += 1
            chars_saved += len(text) - len(tombstone)
            bytes_saved += max(0, _utf8_len(text) - _utf8_len(tombstone))
        if tombstones:
            self._shared.count("tombstones_written", tombstones)
        reclaimed = {"tombstones": tombstones, "reclaimed_bytes": bytes_saved}
        if not summarizer_allowed:
            scored = self._blocks_scored()
            with self._state_lock:
                if scope == self._session_scope and not self._shared.is_retired(scope):
                    self._cold_pass_scored = scored
            if tombstones:
                return self._compacted(out, "extractive_compactions", scope=scope, strip_persistence=True, **reclaimed)
            return messages  # no-op: nothing scored to reclaim, and no LLM below the threshold
        estimated = tokens - chars_saved // 4
        fits = estimated < self.threshold_tokens or (
            tokens > 0 and estimated <= tokens * 0.8 and estimated < self.hard_ceiling())
        if tombstones and fits and not force:
            return self._compacted(out, "extractive_compactions", scope=scope, strip_persistence=True, **reclaimed)
        if self._shared.is_retired(scope):
            return messages
        result = self._summarize(out, current_tokens=tokens, focus_topic=focus_topic, force=force,
                                 memory_context=memory_context, **kwargs)
        if result is None:
            if tombstones:
                return self._compacted(out, "extractive_compactions", scope=scope, strip_persistence=True, **reclaimed)
            return out
        # The inherited summarizer already counted its own pass.
        return self._compacted(result, "fallback_compactions", scope=scope, strip_persistence=True, count_pass=False,
                               **reclaimed)

    def _summarize(self, messages: list[dict[str, Any]], **kwargs: Any) -> list[dict[str, Any]] | None:
        """The inherited ``ContextCompressor.compress`` LLM summarizer, or None without one."""
        if not _INHERITS_COMPRESSOR or not self.model or self.context_length <= 0:
            return None
        return super().compress(messages, **kwargs)

    def _compacted(self, messages: list[dict[str, Any]], counter: str,
                   *, scope: str, strip_persistence: bool = False, count_pass: bool = True,
                   tombstones: int = 0, reclaimed_bytes: int = 0) -> list[dict[str, Any]]:
        if strip_persistence:
            for item in messages:
                if isinstance(item, dict):
                    item.pop("_db_persisted", None)
        self._shared.count(counter)
        with self._state_lock:
            if scope == self._session_scope and not self._shared.is_retired(scope):
                if count_pass:
                    self.compression_count += 1
                self.last_prompt_tokens = -1  # Hermes awaits real prompt usage after compaction.
                self._last_phase_key = None
        # Only the bytes the tombstones removed; an LLM summary's own savings are not measured.
        self._record(_COMPACTION_EVENT_FOR[counter], tombstones_written=tombstones, reclaimed_bytes=reclaimed_bytes)
        return messages

    # -- status and cleanup --------------------------------------------------
    def get_status(self) -> dict[str, Any]:
        status = super().get_status()
        status.update({
            "engine": ENGINE_NAME,
            "cache_phase": self.cache_phase(),
            "last_cache_read_tokens": self.last_cache_read_tokens,
            "last_cache_write_tokens": self.last_cache_write_tokens,
            "last_cache_hit_ratio": round(self.last_cache_hit_ratio, 4),
            "hard_ceiling_tokens": self.hard_ceiling(),
        })
        return status

    def status(self) -> dict[str, Any]:
        """Plugin status reader: shared counters only, never message text or credentials."""
        with self._shared.lock:
            counts = dict(self._shared.counts)
        try:
            enabled = bool(self._shared.enabled())
        except Exception:  # a broken config read reports disabled
            enabled = False
        return {"enabled": enabled, "registered": True, "engine_name": ENGINE_NAME,
                "cache_ttl_seconds": self.cache_ttl_seconds, "send_excerpts": self.send_excerpts, **counts}

    def dispose_sessions(self, session_ids: frozenset[str]) -> None:
        self._shared.dispose_sessions(session_ids)

    def close(self) -> None:
        self._shared.close()
