"""Opt-in projection of bulky optional fields in structured read-only tool results.

While an eligible read tool runs, one background Jev Choice batch decides which
optional field groups the current request can do without under each result
condition. The decision is shared by every call with the same request and schema,
and for a few turns after an eligible tool one combined batch for every schema
starts as soon as the request arrives. Only the redacted request intent and the
schema's group descriptions are sent; tool arguments and tool results never leave
the host. When the result arrives, a decision that is already finished is applied
locally. Every record is kept, identity and status keys are never removed, root
arrays only lose non-semantic groups, and the original result is archived in a
private local file. Repeating an exact call after a projection returns it whole.
Anything unusual returns the result unchanged.
"""

from __future__ import annotations

import functools
import hashlib
import json
import math
import os
import re
import secrets
import threading
from collections import OrderedDict
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from . import receipt_state
from .async_decisions import AsyncDecisionService
from .client import request_budget_scope
from .egress_redaction import redact_for_jev
from .output_pruning import OutputCompactionGuard, _preserve_request, _unique_object
from .reasoning_effort_adapter import _clean_user_text, _effort_scan_reason

MAX_INTENT_CHARS = 1_600
MAX_SCANNED_CHARS = 16_000
MAX_RESULT_BYTES = 4_000_000
MIN_SAVED_BYTES = 512
MAX_ARTIFACTS = 32
ARTIFACT_DIR = "projected-artifacts"
ANNOTATION = "_switchyard_projection"
_OK_STATUSES = frozenset({"", "ok", "success", "completed"})
PREWARM = "prewarm_v1"
PREWARM_TURNS = 3
MAX_REPEAT_KEYS = 32
MAX_TRACKED_CALLS = 256

MANDATORY_KEYS = frozenset({
    "id", "node_id", "number", "key", "url", "html_url", "path", "name", "title", "state", "status",
    "error", "errors", "warning", "warnings", "total", "total_count", "count", "has_more",
    "truncated", "next_cursor", "next_page", "page", "page_info",
})

# version -> (record containers, whether a top-level number+title dict is one record, groups)
SCHEMAS: dict[str, tuple[tuple[str, ...], bool, dict[str, tuple[str, tuple[str, ...]]]]] = {
    "github_items_v1": (("items", "issues", "pull_requests"), True, {
        "body": ("Issue or pull request description text", ("body", "body_text", "body_html")),
        "comments": ("Comment threads and timeline events", ("comments", "review_comments", "timeline")),
        "diff": ("Patches, diff hunks, and changed-file lists", ("patch", "diff", "diff_hunk", "files")),
        "reactions_and_meta": ("Reactions and secondary API link fields", (
            "reactions", "performed_via_github_app", "timeline_url", "events_url",
            "comments_url", "repository_url")),
        "labels_and_milestones": ("Labels and milestone objects", ("labels", "milestone")),
        "people_details": ("Author, assignee, and reviewer objects", ("user", "assignees", "requested_reviewers")),
    }),
    "search_results_v1": (("results", "hits", "entries", "records"), False, {
        "snippets_and_content": ("Page or document content and snippets", (
            "content", "raw_content", "body", "text", "markdown", "html", "snippet", "description")),
        "metadata": ("Raw metadata, headers, debug, and facet data", (
            "metadata", "headers", "raw", "debug", "trace", "facets")),
        "links_and_media": ("Images, thumbnails, favicons, links, and citations", (
            "images", "thumbnails", "favicons", "links", "citations")),
        "timestamps_and_scores": ("Timestamps, relevance scores, and highlights", (
            "created_at", "updated_at", "published_at", "score", "highlights")),
    }),
}

_SEARCH_EXACT_TOOLS = frozenset({"web_search", "search_web", "web_extract"})
# Hermes native web tools wrap records one level down: {"success": true, "data": {"web": [...]}}.
_NESTED_SEARCH_CONTAINERS = ("web", "results", "hits", "entries", "records")
_GITHUB_READ_VERBS = frozenset({"list", "get", "search", "view"})
_GITHUB_ALLOWED_WORDS = frozenset({
    "mcp", "github", "gh", "list", "get", "search", "view",
    "issue", "issues", "pull", "request", "requests", "pr", "prs",
    "repo", "repos", "repository", "repositories", "commit", "commits", "release", "releases",
})
_MCP_LIST_VERBS = frozenset({"list", "search", "query", "find"})
_MUTATING_VERBS = frozenset({
    "create", "update", "delete", "remove", "write", "edit", "patch", "close", "merge", "post", "put",
    "set", "add", "push", "submit", "approve", "cancel", "drop", "run", "exec", "execute", "eval", "send",
    "save", "archive", "move", "rename", "grant", "revoke", "modify", "trigger", "purge", "destroy",
    "wipe", "upload", "publish", "sync", "deploy", "restart", "kill", "stop", "start", "insert",
    "upsert", "replace", "import", "export", "apply", "reset", "clear", "lock", "unlock", "invite",
    "assign", "comment", "reply", "forward", "schedule",
})
_SPLIT = re.compile(r"[^a-z0-9]+")
_ARCHIVE_LOCK = threading.Lock()


def schema_for_tool(tool_name: Any) -> str | None:
    """Pick a schema version from an explicit read-only tool allowlist, or None."""
    if not isinstance(tool_name, str) or not tool_name or len(tool_name) > 128:
        return None
    name = tool_name.lower()
    if name.startswith("jev_"):
        return None
    if name in _SEARCH_EXACT_TOOLS:
        return "search_results_v1"
    # Hermes names MCP tools mcp__<server>__<tool>: inspect the tool segment alone
    # so server words like "search" or "list" never authorize mutating tool names.
    if name.startswith("mcp__"):
        segments = name.split("__")
        if len(segments) < 3 or not segments[1]:
            return None
        server = segments[1]
        tool_parts = [part for part in _SPLIT.split("__".join(segments[2:])) if part]
        if not tool_parts:
            return None
        tool_words = set(tool_parts)
        if server == "github":
            if tool_words & _GITHUB_READ_VERBS and tool_words <= _GITHUB_ALLOWED_WORDS:
                return "github_items_v1"
            return None
        if (
            (tool_parts[0] in _MCP_LIST_VERBS or tool_parts[-1] in _MCP_LIST_VERBS)
            and not tool_words & _MUTATING_VERBS
            and "and" not in tool_words
        ):
            return "search_results_v1"
        return None
    parts = [part for part in _SPLIT.split(name) if part]
    if not parts:
        return None
    words = set(parts)
    if name.startswith(("github_", "gh_", "mcp_github_")):
        if words & _GITHUB_READ_VERBS and words <= _GITHUB_ALLOWED_WORDS:
            return "github_items_v1"
        return None
    if (
        name.startswith("mcp_")
        and len(parts) >= 3
        and parts[-1] in _MCP_LIST_VERBS
        and not set(parts[2:]) & _MUTATING_VERBS
        and "and" not in words
    ):
        return "search_results_v1"
    return None


def _questions(version: str, prefix: str = "") -> dict[str, dict[str, Any]]:
    return {
        gid: {
            "type": "choice",
            "instructions": (
                "Given state.intent and state.field_groups, must field group "
                f"{gid!r} be retained to answer the task accurately?"
            ),
            "criteria": {
                "retain": "The task may need this field group",
                "omit": "This group is immaterial for the stated task",
                "uncertain": "Available information does not justify omission",
            },
        }
        for gid in (prefix + gid for gid in SCHEMAS[version][2])
    }


# One pre-warm batch answers every schema; question ids carry a per-schema prefix.
_PREFIXES = {"github_items_v1": "g_", "search_results_v1": "s_"}
QUESTIONS = {version: _questions(version) for version in SCHEMAS}
QUESTIONS[PREWARM] = {key: q for version in SCHEMAS for key, q in _questions(version, _PREFIXES[version]).items()}
# Groups without task-bearing text: the only ones a root JSON array, which has no
# room for a projection annotation, may lose.
_ROOT_ARRAY_GROUPS = frozenset({"reactions_and_meta", "metadata", "links_and_media", "timestamps_and_scores"})


def _field_groups(version: str) -> dict[str, str]:
    if version == PREWARM:
        return {_PREFIXES[v] + gid: spec[0] for v in SCHEMAS for gid, spec in SCHEMAS[v][2].items()}
    return {gid: spec[0] for gid, spec in SCHEMAS[version][2].items()}


def _call_hash(tool_name: Any, args: Any) -> str:
    canonical = json.dumps([str(tool_name), args], sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def parse_policy(answers: Any, version: str, threshold: float) -> list[str]:
    """Return group IDs whose ``omit`` choice has finite probability in [threshold, 1.0]."""
    omitted: list[str] = []
    if not isinstance(answers, dict):
        return omitted
    for gid in SCHEMAS[version][2]:
        answer = answers.get(gid)
        if not isinstance(answer, dict) or answer.get("choice") != "omit":
            continue
        probabilities = answer.get("probabilities")
        probability = probabilities.get("omit", 0.0) if isinstance(probabilities, dict) else 0.0
        if (
            type(probability) in (int, float)
            and math.isfinite(probability)
            and 0.0 <= probability <= 1.0
            and probability >= threshold
        ):
            omitted.append(gid)
    return omitted


def _records(data: Any, version: str) -> tuple[str | tuple[str, str] | None, list[dict[str, Any]]] | None:
    """Return (container, records) when ``data`` matches the schema.

    The container is None for a root array, "" for a single top-level record, a
    key for a top-level list, or ``("data", key)`` for a list nested in a ``data``
    envelope (Hermes native ``web_search`` / ``web_extract``).
    """
    containers, single, _ = SCHEMAS[version]
    container: str | tuple[str, str] | None
    if isinstance(data, list):
        container, records = None, data
    elif isinstance(data, dict):
        found = [key for key in containers if isinstance(data.get(key), list)]
        inner = data.get("data")
        nested = (
            [key for key in _NESTED_SEARCH_CONTAINERS if isinstance(inner.get(key), list)]
            if version == "search_results_v1" and not found and isinstance(inner, dict)
            else []
        )
        if len(found) == 1:
            container, records = found[0], data[found[0]]
        elif not found and len(nested) == 1:
            container, records = ("data", nested[0]), inner[nested[0]]
        elif not found and not nested and single and "number" in data and "title" in data:
            return "", [data]
        else:
            return None
    else:
        return None
    if not records or not all(isinstance(record, dict) for record in records):
        return None
    if version == "github_items_v1" and not all("number" in r and "title" in r for r in records):
        return None
    return container, records


def detect_outcome(data: Any) -> str:
    if not isinstance(data, dict):
        return "complete"
    if data.get("warnings") or data.get("warning"):
        return "warning"
    if any(data.get(key) for key in ("truncated", "has_more", "next_cursor", "incomplete")):
        return "partial"
    return "complete"


def _project(record: dict[str, Any], drop: frozenset[str]) -> dict[str, Any]:
    return {key: value for key, value in record.items() if key in MANDATORY_KEYS or key not in drop}


class PredictiveProjector:
    """Hook handlers sharing bounded per-turn intent and the async decision pool."""

    def __init__(
        self,
        client_factory: Callable[[], Any],
        *,
        enabled: Callable[[], bool] = lambda: True,
        service: AsyncDecisionService | None = None,
        omit_threshold: float = 0.85,
        min_bytes: int = 4096,
        deadline_seconds: float = 8.0,
        data_dir: Callable[[], Any] | None = None,
    ) -> None:
        self.client_factory = client_factory
        self.enabled = enabled
        self.service = service or AsyncDecisionService()
        self.omit_threshold = omit_threshold
        self.min_bytes = min_bytes
        self.deadline_seconds = deadline_seconds
        self.data_dir = data_dir
        self._lock = threading.Lock()
        self._intents: OrderedDict[tuple[str, ...], tuple[str, str] | None] = OrderedDict()
        # (*scope, turn, call id) -> (intent hash, schema, call hash), recorded at tool start.
        self._calls: OrderedDict[tuple[str, ...], tuple[str, str, str]] = OrderedDict()
        # Remaining turns to pre-warm a decision after an eligible tool was seen.
        self._eligible_turns: OrderedDict[tuple[str, ...], int] = OrderedDict()
        # scope -> (turn, call hashes projected this turn, call hashes projected the turn before).
        self._projected: OrderedDict[tuple[str, ...], tuple[str, dict[str, None], dict[str, None]]] = OrderedDict()
        self._counts = dict.fromkeys((
            "eligible_calls", "hits", "misses", "saved_bytes", "jev_calls", "jev_errors", "archives_written",
        ), 0)

    def _count(self, key: str, delta: int = 1) -> None:
        with self._lock:
            self._counts[key] += delta

    @staticmethod
    def _scope(session_id: Any, task_id: Any) -> tuple[str, ...] | None:
        return OutputCompactionGuard._scope(session_id, task_id)

    def status(self) -> dict[str, Any]:
        with self._lock:
            counts = dict(self._counts)
        return {
            "enabled": bool(self.enabled()),
            "hooks": ["pre_llm_call", "on_tool_start", "transform_tool_result"],
            "schemas": sorted(SCHEMAS),
            "omit_threshold": self.omit_threshold,
            "min_bytes": self.min_bytes,
            **counts,
        }

    def capture_intent(self, session_id: Any = "", task_id: Any = None, user_message: Any = "", **_: Any) -> None:
        scope = self._scope(session_id, task_id)
        if scope is None:
            return None
        intent = None
        try:
            raw_text = _clean_user_text(user_message)
            if (raw_text is not None and len(raw_text) <= MAX_SCANNED_CHARS
                    and not _preserve_request(user_message) and _effort_scan_reason(raw_text) is None):
                redacted, reason = redact_for_jev(raw_text)
                if redacted is not None and reason is None:
                    text = " ".join(redacted.split())
                    # Do not authorize omissions when a long prompt would lose trailing requirements.
                    if text and len(text) <= MAX_INTENT_CHARS:
                        intent = (text, hashlib.sha256(text.encode("utf-8")).hexdigest()[:16])
        except Exception:  # noqa: BLE001 -- an unreadable turn is simply ineligible
            intent = None
        with self._lock:
            self._intents[scope] = intent
            self._intents.move_to_end(scope)
            while len(self._intents) > 128:
                self._intents.popitem(last=False)
            remaining = self._eligible_turns.get(scope, 0)
            prewarm = intent is not None and remaining > 0
            if prewarm:
                self._eligible_turns[scope] = remaining - 1
        if prewarm:
            self._prewarm(scope, intent)
        return None

    def _prewarm(self, scope: tuple[str, ...], intent: tuple[str, str]) -> None:
        """Start one decision for every schema while the model is still thinking."""
        try:
            if self.enabled():
                self._submit(scope, intent, PREWARM)
        except Exception:  # noqa: BLE001 -- pre-warming is only an optimization
            pass

    def _submit(self, scope: tuple[str, ...], intent: tuple[str, str], version: str) -> None:
        """Submit one Jev decision per (scope, intent, schema) unless one is pending or fresh."""
        key = (scope, intent[1], version)
        with self._lock:
            if self.service.active(key) or self.service.active((scope, intent[1], PREWARM)):
                return
            state = {"intent": intent[0], "schema_version": version, "field_groups": _field_groups(version)}
            self.service.submit(
                key, functools.partial(self._decide, state, version),
                metadata={"schema": version, "intent_hash": intent[1]},
            )

    def _intent(self, scope: tuple[str, ...] | None) -> tuple[str, str] | None:
        if scope is None:
            return None
        with self._lock:
            return self._intents.get(scope)

    def on_tool_start(self, tool_name: Any = "", args: Any = None, session_id: Any = "",
                      task_id: Any = None, turn_id: Any = None, tool_call_id: Any = None, **_: Any) -> None:
        try:
            if not self.enabled() or not isinstance(tool_call_id, str) or not 0 < len(tool_call_id) <= 256:
                return None
            version = schema_for_tool(tool_name)
            scope = self._scope(session_id, task_id)
            if version is None or scope is None:
                return None
            intent = self._intent(scope)
            turn_key = OutputCompactionGuard._identity(turn_id, max_length=256) or ""
            with self._lock:
                self._eligible_turns[scope] = PREWARM_TURNS
                self._eligible_turns.move_to_end(scope)
                while len(self._eligible_turns) > 128:
                    self._eligible_turns.popitem(last=False)
                if intent is not None:
                    self._calls[(*scope, turn_key, tool_call_id)] = (intent[1], version, _call_hash(tool_name, args))
                    self._calls.move_to_end((*scope, turn_key, tool_call_id))
                    while len(self._calls) > MAX_TRACKED_CALLS:
                        self._calls.popitem(last=False)
                self._counts["eligible_calls"] += 1
            if intent is not None:
                self._submit(scope, intent, version)
        except Exception:  # noqa: BLE001 -- an observer must never affect the tool
            pass
        return None

    def _decide(self, state: dict[str, Any], version: str) -> list[str] | dict[str, list[str]]:
        if not self.enabled():
            return {} if version == PREWARM else []
        client = self.client_factory()
        try:
            if not self.enabled():
                return {} if version == PREWARM else []
            self._count("jev_calls")
            with request_budget_scope(client, max_requests=1, deadline_seconds=self.deadline_seconds):
                response = client.decide(state, QUESTIONS[version], public_or_sanitized_data_ack=True)
        except Exception:
            self._count("jev_errors")
            raise
        finally:
            client.close()
        answers = response.get("answers")
        if version != PREWARM:
            return parse_policy(answers, version, self.omit_threshold)
        answers = answers if isinstance(answers, dict) else {}
        return {
            v: parse_policy({gid: answers.get(_PREFIXES[v] + gid) for gid in SCHEMAS[v][2]}, v, self.omit_threshold)
            for v in SCHEMAS
        }

    def _policy(self, scope: tuple[str, ...], intent_hash: str, version: str) -> list[str] | None:
        """A finished memoized decision for this schema, without waiting or consuming it."""
        ready = self.service.peek_ready((scope, intent_hash, version))
        if ready is not None:
            return ready[0] if isinstance(ready[0], list) else None
        ready = self.service.peek_ready((scope, intent_hash, PREWARM))
        policy = ready[0].get(version) if ready is not None and isinstance(ready[0], dict) else None
        return policy if isinstance(policy, list) else None

    def _seen(self, scope: tuple[str, ...], turn_key: str, call_hash: str, *, record: bool = False) -> bool:
        """Whether this exact call was projected this turn or the turn before; optionally record it."""
        with self._lock:
            turn, current, previous = self._projected.get(scope, (turn_key, {}, {}))
            if turn != turn_key:
                turn, current, previous = turn_key, {}, current
            seen = call_hash in current or call_hash in previous
            if record:
                current[call_hash] = None
                while len(current) > MAX_REPEAT_KEYS:
                    del current[next(iter(current))]
                self._projected[scope] = (turn, current, previous)
                self._projected.move_to_end(scope)
                while len(self._projected) > 128:
                    self._projected.popitem(last=False)
            return seen

    def transform_tool_result(self, tool_name: Any = "", args: Any = None, result: Any = None,
                              session_id: Any = "", task_id: Any = None, turn_id: Any = None,
                              tool_call_id: Any = None, status: Any = None, error_type: Any = None,
                              error: Any = None, error_message: Any = None, ok: Any = None, **_: Any) -> str | None:
        try:
            return self._transform(
                tool_name, args, result, session_id, task_id, turn_id, tool_call_id, status, error_type, error,
                error_message, ok,
            )
        except Exception:  # noqa: BLE001 -- fail open to the stock result
            return None

    def _transform(
        self, tool_name, args, result, session_id, task_id, turn_id, tool_call_id, status, error_type, error,
        error_message, ok,
    ) -> str | None:
        if not self.enabled() or error_type or error or error_message or ok is False or not isinstance(result, str):
            return None
        if status is not None and (not isinstance(status, str) or status.lower() not in _OK_STATUSES):
            return None
        size = len(result.encode("utf-8"))
        scope = self._scope(session_id, task_id)
        if size < self.min_bytes or size > MAX_RESULT_BYTES or scope is None or not isinstance(tool_call_id, str):
            return None
        turn_key = OutputCompactionGuard._identity(turn_id, max_length=256) or ""
        with self._lock:
            call = self._calls.pop((*scope, turn_key, tool_call_id), None)
        intent = self._intent(scope)
        if call is None or intent is None:
            return None
        intent_hash, version, call_hash = call
        if isinstance(args, Mapping):
            call_hash = _call_hash(tool_name, args)
        if intent_hash != intent[1] or version not in SCHEMAS:
            return None
        # The same call again after a projection asks for what was left out: return it whole.
        if self._seen(scope, turn_key, call_hash):
            return None
        policy = self._policy(scope, intent_hash, version)
        if policy is None:
            self._count("misses")
            return None
        data = json.loads(result, object_pairs_hook=_unique_object)
        if isinstance(data, dict) and (
            data.get("error")
            or data.get("errors")
            or data.get("error_message")
            or data.get("ok") is False
            or data.get("success") is False
            or data.get("isError") is True
            or (isinstance(data.get("status"), str) and data["status"].lower() not in _OK_STATUSES)
            or ANNOTATION in data
        ):
            return None
        outcome = detect_outcome(data)
        if outcome == "warning":
            return None
        match = _records(data, version)
        omitted = sorted(set(policy) & set(SCHEMAS[version][2]))
        if match is not None and match[0] is None:
            omitted = [gid for gid in omitted if gid in _ROOT_ARRAY_GROUPS]
        if match is None or not omitted:
            return None
        drop = frozenset(key for gid in omitted for key in SCHEMAS[version][2][gid][1])
        container, records = match
        projected_records = [_project(record, drop) for record in records]
        artifact_id = secrets.token_hex(12)
        archive_path = self._prepare_archive_path(artifact_id)
        if archive_path is None:
            return None
        try:
            if container is None:
                # Preserve root JSON array shape without wrapping or injecting synthetic elements.
                text = json.dumps(projected_records, ensure_ascii=False, allow_nan=False)
                saved_bytes = size - len(text.encode("utf-8"))
            else:
                if container == "":
                    projected = dict(projected_records[0])
                elif isinstance(container, tuple):
                    outer, key = container
                    projected = {**data, outer: {**data[outer], key: projected_records}}
                else:
                    projected = {**data, container: projected_records}
                note = {
                    "schema": version, "outcome": outcome, "omitted_groups": omitted,
                    "artifact_id": artifact_id, "archive_path": str(archive_path), "saved_bytes": 0,
                }
                projected[ANNOTATION] = note
                for _ in range(3):
                    text = json.dumps(projected, ensure_ascii=False, allow_nan=False)
                    saved_bytes = size - len(text.encode("utf-8"))
                    if note["saved_bytes"] == saved_bytes:
                        break
                    note["saved_bytes"] = saved_bytes
                else:
                    text = json.dumps(projected, ensure_ascii=False, allow_nan=False)
                    saved_bytes = size - len(text.encode("utf-8"))
        except Exception:  # noqa: BLE001 -- fail open without touching the archive directory
            return None
        if saved_bytes < MIN_SAVED_BYTES or not self._archive(archive_path, result):
            return None
        self._seen(scope, turn_key, call_hash, record=True)
        with self._lock:
            self._counts["hits"] += 1
            self._counts["saved_bytes"] += saved_bytes
            self._counts["archives_written"] += 1
        return text

    def _prepare_archive_path(self, artifact_id: str) -> Path | None:
        """Resolve the private archive target path without writing or pruning older files."""
        with _ARCHIVE_LOCK:
            try:
                base = (self.data_dir or receipt_state._plugin_data_dir)()
                if base is None:
                    return None
                directory = receipt_state._ensure_private_dir(Path(base) / ARTIFACT_DIR)
                if directory.is_symlink():
                    return None
                path = directory / f"{artifact_id}.json"
                if path.exists() or path.is_symlink():
                    return None
                return path
            except Exception:  # noqa: BLE001 -- never project without a valid archive target
                return None

    def _archive(self, path: Path, raw: str) -> bool:
        """Write the original result to ``path`` and prune older artifacts; False on any failure."""
        with _ARCHIVE_LOCK:
            created: Path | None = None
            try:
                directory = path.parent
                if directory.is_symlink() or path.exists() or path.is_symlink():
                    return False
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(path, flags, 0o600)
                created = path
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    if os.name == "nt":
                        receipt_state._apply_private_permissions(path)
                    else:
                        os.fchmod(handle.fileno(), 0o600)
                    handle.write(raw)
                if path.is_symlink() or not path.is_file():
                    raise OSError("archived artifact failed post-write verification")
                entries = []
                with os.scandir(directory) as scan:
                    for entry in scan:
                        if (
                            entry.name.endswith(".json")
                            and entry.path != str(path)
                            and entry.is_file(follow_symlinks=False)
                        ):
                            entries.append((entry.stat(follow_symlinks=False).st_mtime_ns, entry.path))
                keep_other = max(0, MAX_ARTIFACTS - 1)
                for _, stale in sorted(entries)[: max(0, len(entries) - keep_other)]:
                    try:
                        os.unlink(stale)
                    except OSError:
                        pass
                return path.is_file() and not path.is_symlink()
            except Exception:  # noqa: BLE001 -- never project without an archived original
                if created is not None:
                    try:
                        os.unlink(created)
                    except OSError:
                        pass
                return False
