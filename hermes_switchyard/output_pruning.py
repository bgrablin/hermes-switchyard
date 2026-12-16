"""Run-length reduction of consecutive identical lines in fresh terminal output.

No semantic keep/drop choices, transcript rewrites, or history compaction. Unique
lines, separate stderr, failures, and JSON fields retain their original values.
Requests for exact lines or rows, machine-shaped rows, and results carrying native
truncation or spill evidence pass through unchanged.
"""

from __future__ import annotations

import itertools
import json
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping
from typing import Any

from .session_disposal import DeletedSessions, scope_matches_sessions

MARKER = "[Switchyard: preceding line repeated {count} additional times]"
MAX_RESULT = 256_000
_FULL_OUTPUT = re.compile(
    r"\b(?:full\s+(?:dump|output|stdout)|(?:output|stdout)\s+in\s+full|verbatim|untruncated|"
    r"do\s+not\s+(?:truncate|compress|compact)|no\s+(?:truncation|compaction)|"
    r"(?:entire|whole|complete|raw|exact|unaltered|unmodified)\s+(?:output|stdout)|"
    r"show\s+(?:me\s+)?(?:everything|all\s+output))\b",
    re.IGNORECASE,
)
# Compaction changes line counts, so it also yields to requests for exact lines or
# rows and to machine-readable formats. Field projection keeps the narrower cues above.
_EXACT_ROWS = re.compile(
    r"\b(?:(?:every|each|all|exact|exactly)\s+(?:single\s+)?(?:of\s+the\s+)?(?:lines?|rows?|records?)|"
    r"exactly\s+as\s+(?:emitted|printed|output|returned|produced|shown)|"
    r"(?:line|byte)[- ]by[- ](?:line|byte)|byte[- ]for[- ]byte|"
    r"rows?|csv|tsv|ndjson|jsonl|json\s+lines|machine[- ]readable|"
    r"(?:line|record)\s+counts?|how\s+many\s+(?:lines|records)|"
    r"(?:count|number\s+of)\s+(?:the\s+)?(?:lines|records))\b",
    re.IGNORECASE,
)
_SPILL_KEYS = ("full_output_path", "output_total_chars")
_NATIVE_TRUNCATION = re.compile(r"truncat|omitted\s+out\s+of|spill\s+capped", re.IGNORECASE)


def _preserve_request(value: Any, pattern: re.Pattern[str] = _FULL_OUTPUT) -> bool:
    if isinstance(value, str):
        return not value.strip() or bool(pattern.search(value))
    if isinstance(value, (list, tuple)):
        texts = []
        for block in value:
            if (
                not isinstance(block, Mapping)
                or block.get("type") not in ("text", "input_text")
                or not isinstance(block.get("text"), str)
            ):
                return True
            texts.append(block["text"])
        return _preserve_request("\n".join(texts), pattern)
    # Uninspectable requests cannot authorize a model-facing rewrite.
    return True


def _compaction_preserve_request(value: Any) -> bool:
    return _preserve_request(value) or _preserve_request(value, _EXACT_ROWS)


class OutputCompactionGuard:
    """Keep only bounded preservation decisions, isolated by session and task.

    Missing, expired, or mismatched captures leave the result unchanged. No user
    text is retained, sent to a provider, or persisted by this observer.
    """

    def __init__(self, *, deleted_sessions: DeletedSessions | None = None) -> None:
        self._lock = threading.Lock()
        self._turns: OrderedDict[tuple[str, ...], tuple[str, bool, float]] = OrderedDict()
        self._retired_sessions = deleted_sessions or DeletedSessions()

    def dispose_sessions(self, session_ids: frozenset[str]) -> None:
        """Clear captured turn preservation decisions for deleted sessions."""
        with self._lock:
            self._retired_sessions.update(session_ids)
            for scope in [k for k in self._turns if scope_matches_sessions(k, session_ids)]:
                self._turns.pop(scope, None)

    @staticmethod
    def _identity(value: Any, *, max_length: int = 128) -> str | None:
        return value if isinstance(value, str) and value.strip() and len(value) <= max_length else None

    @staticmethod
    def _scope(session_id: Any, task_id: Any) -> tuple[str, ...] | None:
        session = OutputCompactionGuard._identity(session_id)
        task = OutputCompactionGuard._identity(task_id)
        if session_id not in (None, "") and session is None:
            return None
        if task_id not in (None, "") and task is None:
            return None
        if task:
            return ("task", session or "", task)
        return ("session", session) if session else None

    def capture(
        self, *, user_message: Any = None, session_id: Any = None,
        task_id: Any = None, turn_id: Any = None, **_: Any,
    ) -> None:
        scope = self._scope(session_id, task_id)
        turn = self._identity(turn_id, max_length=256)
        if scope is None or turn is None:
            return
        preserve = _compaction_preserve_request(user_message)
        with self._lock:
            if scope_matches_sessions(scope, self._retired_sessions):
                return
            self._turns[scope] = (turn, preserve, time.monotonic())
            self._turns.move_to_end(scope)
            while len(self._turns) > 128:
                self._turns.popitem(last=False)

    def prune(
        self, *, session_id: Any = None, task_id: Any = None,
        turn_id: Any = None, args: Any = None, **kwargs: Any,
    ) -> str | None:
        if isinstance(args, Mapping) and any(
            _FULL_OUTPUT.search(value) or _EXACT_ROWS.search(value)
            for key in ("command", "cmd", "script", "code", "input", "query")
            if isinstance(value := args.get(key), str)
        ):
            return None
        scope = self._scope(session_id, task_id)
        with self._lock:
            capture = self._turns.get(scope) if scope is not None else None
        if capture is None:
            return None
        captured_turn, preserve, captured_at = capture
        if preserve or captured_turn != turn_id or time.monotonic() - captured_at > 600:
            return None
        replacement = prune_terminal_result(**kwargs)
        if replacement is None:
            return None
        with self._lock:
            return None if scope_matches_sessions(scope, self._retired_sessions) else replacement


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for key, value in pairs:
        if key in data:
            raise ValueError("ambiguous result envelope")
        data[key] = value
    return data


def _valid_result_status(value: Any) -> bool:
    return isinstance(value, str) and value in {"ok", "success", "completed"}


def _machine_row(line: str) -> bool:
    """True when a repeated line looks like data rather than disposable progress text.

    Conservative shape test: no letters, a single token (ids, hashes, addresses),
    tab, comma or semicolon separated fields, or a JSON object/array per line.
    """
    text = line.strip()
    if not any(char.isalpha() for char in text) or len(text.split()) < 2:
        return True
    if text[0] in "{[" and text[-1] in "}]":
        return True
    if "\t" in text:
        return True
    for separator in (",", ";"):
        count = text.count(separator)
        if count >= 2 or (count and f"{separator} " not in text):
            return True
    return False


def compact_repeated_lines(text: str) -> tuple[str, int]:
    """Collapse only consecutive identical progress-like lines, keeping multiplicity."""
    if (
        len(text) < 4000
        or len(text) > MAX_RESULT
        or "[Switchyard:" in text
        or _NATIVE_TRUNCATION.search(text)
    ):
        return text, 0
    output: list[str] = []
    removed = 0
    for line, values in itertools.groupby(text.splitlines(keepends=True)):
        count = sum(1 for _ in values)
        if count >= 4 and line.endswith("\n") and len(line.strip()) >= 8 and not _machine_row(line):
            replacement = line + MARKER.format(count=count - 1) + "\n"
            if len(replacement) < len(line) * count:
                output.append(replacement)
                removed += count - 1
                continue
        output.append(line * count)
    result = "".join(output)
    return (result, removed) if len(result) < len(text) else (text, 0)


def prune_terminal_result(
    *, tool_name: str = "", result: Any = None, status: str = "",
    error: Any = None, error_type: Any = None, error_message: Any = None,
    ok: Any = None, **_: Any,
) -> str | None:
    if (
        tool_name != "terminal"
        or not isinstance(status, str) or status not in {"ok", "success"}
        or not isinstance(result, str)
        or len(result) > MAX_RESULT
        or any(value is not None and (not isinstance(value, str) or value != "")
               for value in (error, error_type, error_message))
        or ok is not None and ok is not True
    ):
        return None
    try:
        data = json.loads(result, object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        return None
    if (
        not isinstance(data, dict)
        or type(data.get("exit_code")) is not int
        or data["exit_code"] != 0
    ):
        return None
    if (
        any(key in data and (not isinstance(data[key], str) or data[key] != "")
            for key in ("stderr", "error_type", "error_message"))
        or "error" in data and data["error"] is not None and (not isinstance(data["error"], str) or data["error"] != "")
        or "truncated" in data and data["truncated"] is not False
        or any(key in data for key in _SPILL_KEYS)
        or any(key in data and data[key] is not True for key in ("ok", "success"))
        or not _valid_result_status(data.get("status", "ok"))
        or any(
            key in data and (type(data[key]) is not int or data[key] != 0)
            for key in ("returncode", "exitcode")
        )
    ):
        return None
    # Native terminal currently calls this field output. Support stdout-shaped
    # providers only when exactly one of the two fields is present.
    fields = [k for k in ("output", "stdout") if k in data]
    if len(fields) != 1 or not isinstance(data[fields[0]], str):
        return None
    field = fields[0]
    reduced, count = compact_repeated_lines(data[field])
    if not count:
        return None
    try:
        replacement = json.dumps({**data, field: reduced}, ensure_ascii=False, allow_nan=False)
        replacement.encode("utf-8")
        return replacement
    except (TypeError, ValueError, RecursionError):
        return None
