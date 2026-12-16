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
import logging
import math
import os
import re
import secrets
import stat
import threading
import time
from collections import Counter, OrderedDict
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import receipt_history, receipt_state
from .async_decisions import AsyncDecisionService
from .client import request_budget_scope
from .egress_redaction import redact_for_jev
from .output_pruning import OutputCompactionGuard, _preserve_request, _unique_object
from .reasoning_effort_adapter import _clean_user_text, _effort_scan_reason
from .session_disposal import DeletedSessions, scope_matches_sessions

MAX_INTENT_CHARS = 4_000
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
PROJECTION_HISTORY_SCHEMA = 1
PROJECTION_HISTORY_FILENAME = "projection-history.jsonl"
PROJECTION_HISTORY_LOCK = "projection-history.lock"
PROJECTION_HISTORY_MAX_RECORDS = 500
PROJECTION_HISTORY_MAX_BYTES = 256 * 1024
PROJECTION_HISTORY_COMPACT_SLACK_RECORDS = 64
PROJECTION_OUTCOMES = frozenset({
    "projected",
    "policy_retain",
    "miss_not_ready",
    "miss_error",
    "skipped_long_prompt",
    "skipped_small",
    "skipped_low_savings",
    "skipped_preserve_request",
    "skipped_ineligible_intent",
    "skipped_unmatched_shape",
    "repeat_bypass",
    "archive_failed",
})
logger = logging.getLogger(__name__)
_WORKER_WARN_INTERVAL_SECONDS = 60.0
_SAFE_TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_PROJECTION_RECORD_FIELDS = frozenset({
    "schema",
    "recorded_at",
    "session_id",
    "turn_id",
    "tool_name",
    "schema_version",
    "outcome",
    "raw_bytes",
    "saved_bytes",
    "omitted_groups",
})
_LAST_PROJECTION_LINE_COUNT: tuple[str, int, int, int, int] | None = None

MANDATORY_KEYS = frozenset({
    "id", "node_id", "number", "key", "url", "html_url", "path", "name", "title", "state", "status",
    "status_code", "error", "errors", "warning", "warnings", "total", "total_count", "count", "has_more",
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
        "tail_snippets": ("Long descriptions or snippets on lower-ranked search results beyond the top 4", (
            "content", "raw_content", "body", "text", "markdown", "html", "snippet", "description")),
        "metadata": ("Raw metadata, headers, debug, and facet data", (
            "metadata", "headers", "raw", "debug", "trace", "facets")),
        "links_and_media": ("Images, thumbnails, favicons, links, and citations", (
            "images", "thumbnails", "favicons", "links", "citations")),
        "timestamps_and_scores": ("Timestamps, relevance scores, and highlights", (
            "created_at", "updated_at", "published_at", "score", "highlights")),
    }),
    "web_extract_v1": (("results", "pages", "documents", "entries", "items"), True, {
        "raw_and_html": ("Redundant raw HTML or uncleaned source markup when readable markdown/text content is present", (
            "raw_content", "html", "raw_html")),
        "page_chrome": ("Navigation link bars, cookie/privacy banners, footers, and social-share boilerplate in extracted pages", (
            "content", "markdown", "text")),
        "links_and_media": ("Images, thumbnails, favicons, links, citations, and screenshots", (
            "images", "thumbnails", "favicons", "links", "citations", "screenshots")),
        "metadata": ("Raw metadata, headers, debug, opengraph, and trace fields", (
            "metadata", "headers", "raw", "debug", "trace", "opengraph")),
    }),
}

TAIL_SNIPPET_KEEP_TOP = 4
TAIL_SNIPPET_MAX_CHARS = 280
_TAIL_DEDUP_MIN_LINE_CHARS = 40
_NAV_LINK_CLUSTER_MIN = 4
_EXTENDED_HEADER_MAX_LINES = 400
_IN_PAGE_TOC_MIN_LINKS = 3
_UNTRUSTED_OPEN_PREFIX = "<untrusted_tool_result"
_UNTRUSTED_CLOSE_TAG = "</untrusted_tool_result>"
_UNTRUSTED_MAX_OPEN_TAG = 512
_ALL_GROUP_IDS = frozenset(gid for _, _, groups in SCHEMAS.values() for gid in groups)

_SEARCH_EXACT_TOOLS = frozenset({"web_search", "search_web"})
_EXTRACT_EXACT_TOOLS = frozenset({"web_extract", "fetch_url"})
# Hermes native web tools wrap records one level down: {"success": true, "data": {"web": [...]}}.
_NESTED_SEARCH_CONTAINERS = ("web", "results", "hits", "entries", "records", "items", "documents", "pages")
_NESTED_EXTRACT_CONTAINERS = ("results", "pages", "documents", "entries", "items", "web")
_EXTRACT_READABLE_KEYS = ("content", "markdown", "text")
_EXTRACT_RAW_KEYS = frozenset({"raw_content", "html", "raw_html"})
_EXTRACT_ANY_CONTENT_KEYS = frozenset(_EXTRACT_READABLE_KEYS) | _EXTRACT_RAW_KEYS
_GITHUB_READ_VERBS = frozenset({"list", "get", "search", "view"})
_GITHUB_ALLOWED_WORDS = frozenset({
    "mcp", "github", "gh", "list", "get", "search", "view",
    "issue", "issues", "pull", "request", "requests", "pr", "prs",
    "repo", "repos", "repository", "repositories", "commit", "commits", "release", "releases",
})
_MCP_LIST_VERBS = frozenset({"list", "search", "query", "find", "lookup"})
_MCP_EXTRACT_VERBS = frozenset({"extract", "scrape", "crawl"})
_MCP_DOC_READ_VERBS = frozenset({"get", "read", "fetch"})
_MCP_DOC_NOUNS = frozenset({
    "contents", "content", "page", "pages", "doc", "docs",
    "document", "documents", "article", "articles", "markdown", "html", "library",
    "url", "urls", "web", "webpage", "site",
})
_COOKIE_CHROME_PHRASES = (
    "accept all cookies", "reject all cookies", "manage cookie preferences",
    "cookie preferences", "we use cookies", "uses cookies to", "your privacy choices",
)
_SESSION_EXACT_CHROME = frozenset({
    "you can't perform that action at this time",
    "you can't perform that action at this time.",
    "you can\u2019t perform that action at this time",
    "you can\u2019t perform that action at this time.",
})
_SESSION_RELOAD_PREFIXES = (
    "you signed in with another tab or window. [reload](",
    "you signed out in another tab or window. [reload](",
    "you switched accounts on another tab or window. [reload](",
)
_INLINE_SPA_ERROR_PHRASE = "there was an error while loading. [please reload this page]"
_HERMES_TRUNCATED_HEADER = "──────── [TRUNCATED] ────────"
_FOOTER_CHROME_PHRASES = (
    "all rights reserved", "subscribe to our newsletter", "sign up for our newsletter",
    "share this article", "share on twitter", "share on linkedin", "follow us on",
)
_NAV_CHROME_HEADINGS = frozenset({
    "repository navigation", "navigation", "navigation menu", "site navigation",
    "table of contents", "breadcrumb", "breadcrumbs",
})
_NAV_EXACT_CHROME = frozenset({
    "skip to main content", "skip to content", "back to top", "table of contents",
    "accept all", "reject all", "cookie settings", "privacy policy", "terms of service",
    "terms of use", "log in", "sign in", "sign up", "{{ message }}",
    "repository navigation", "open releases and tags navigation",
})
_HEADER_ONLY_CHROME = frozenset({
    "collapse file tree",
    "search this repository(forward slash)` forward slash/`",
    "copy path",
    "more file actions",
})
_IN_PAGE_TOC_LABELS = frozenset({
    "on this page",
    "in this article",
    "in this section",
    "in this guide",
    "table of contents",
})
_INLINE_TOC_SEPARATORS = (" · ", " • ", " | ")
_BREADCRUMB_SEPARATORS = (" / ", " > ", " › ", " » ")
_BREADCRUMB_FORBIDDEN_CHARS = frozenset("`={}()\"'")
_CODE_COPY_EXACT_UNAMBIGUOUS = frozenset({
    "copy code",
    "copy to clipboard",
    "copy snippet",
    "copy command",
})
_CODE_COPY_REPEAT_ONLY = frozenset({
    "copy",
    "copied",
    "copied!",
})
_ANCHOR_SPAM_LABELS = frozenset({
    "",
    "#",
    "¶",
    "§",
    "🔗",
    "permalink",
    "direct link to heading",
    "direct link to section",
    "link to this heading",
    "link to this section",
    "copy link",
    "copy link to heading",
    "copy link to section",
    "copy anchor link",
})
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


def _classify_mcp_tool_parts(tool_parts: list[str]) -> str | None:
    if not tool_parts:
        return None
    tool_words = set(tool_parts)
    if tool_words & _MUTATING_VERBS or "and" in tool_words:
        return None
    if tool_parts[0] in _MCP_EXTRACT_VERBS or tool_parts[-1] in _MCP_EXTRACT_VERBS:
        return "web_extract_v1"
    if tool_parts[0] in _MCP_DOC_READ_VERBS and bool(tool_words & _MCP_DOC_NOUNS):
        return "web_extract_v1"
    if tool_parts[0] in _MCP_LIST_VERBS or tool_parts[-1] in _MCP_LIST_VERBS:
        return "search_results_v1"
    return None


def schema_for_tool(tool_name: Any) -> str | None:
    """Pick a schema version from an explicit read-only tool allowlist, or None."""
    if not isinstance(tool_name, str) or not tool_name or len(tool_name) > 128:
        return None
    name = tool_name.lower()
    if name.startswith("jev_"):
        return None
    if name in _SEARCH_EXACT_TOOLS:
        return "search_results_v1"
    if name in _EXTRACT_EXACT_TOOLS:
        return "web_extract_v1"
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
        if server == "fetch" and tool_parts == ["fetch"]:
            return "web_extract_v1"
        return _classify_mcp_tool_parts(tool_parts)
    parts = [part for part in _SPLIT.split(name) if part]
    if not parts:
        return None
    words = set(parts)
    if name.startswith(("github_", "gh_", "mcp_github_")):
        if words & _GITHUB_READ_VERBS and words <= _GITHUB_ALLOWED_WORDS:
            return "github_items_v1"
        return None
    if name.startswith("mcp_") and len(parts) >= 3:
        return _classify_mcp_tool_parts(parts[2:])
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
_PREFIXES = {"github_items_v1": "g_", "search_results_v1": "s_", "web_extract_v1": "w_"}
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


def _is_extract_page_dict(obj: Any) -> bool:
    return (
        isinstance(obj, dict)
        and ("url" in obj or "title" in obj)
        and any(isinstance(obj.get(key), str) for key in _EXTRACT_ANY_CONTENT_KEYS)
    )


def _records(data: Any, version: str) -> tuple[str | tuple[str, str] | None, list[dict[str, Any]]] | None:
    """Return (container, records) when ``data`` matches the schema.

    The container is None for a root array, "" for a single top-level record, a
    key for a top-level list, ``("data", "")`` for a single extracted page under
    ``data``, or ``("data", key)`` for a list nested in a ``data`` envelope.
    """
    containers, single, _ = SCHEMAS[version]
    container: str | tuple[str, str] | None
    if isinstance(data, list):
        container, records = None, data
    elif isinstance(data, dict):
        found = [key for key in containers if isinstance(data.get(key), list)]
        inner = data.get("data")
        nested_keys = (
            _NESTED_SEARCH_CONTAINERS
            if version == "search_results_v1"
            else (_NESTED_EXTRACT_CONTAINERS if version == "web_extract_v1" else ())
        )
        nested = (
            [key for key in nested_keys if isinstance(inner.get(key), list)]
            if nested_keys and not found and isinstance(inner, dict)
            else []
        )
        if len(found) == 1:
            container, records = found[0], data[found[0]]
        elif not found and len(nested) == 1:
            container, records = ("data", nested[0]), inner[nested[0]]
        elif not found and not nested and single:
            if version == "github_items_v1" and "number" in data and "title" in data:
                return "", [data]
            if version == "web_extract_v1":
                if _is_extract_page_dict(data):
                    return "", [data]
                if _is_extract_page_dict(inner):
                    return ("data", ""), [inner]
            return None
        else:
            return None
    else:
        return None
    if not records or not all(isinstance(record, dict) for record in records):
        return None
    if version == "github_items_v1" and not all("number" in r and "title" in r for r in records):
        return None
    return container, records


def _has_error_envelope(data: Any) -> bool:
    return isinstance(data, dict) and bool(
        data.get("error")
        or data.get("errors")
        or data.get("error_message")
        or data.get("ok") is False
        or data.get("success") is False
        or data.get("isError") is True
        or (isinstance(data.get("status"), str) and data["status"].lower() not in _OK_STATUSES)
        or ANNOTATION in data
    )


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


def _unwrap_tool_envelope(result: str) -> tuple[str, str, str]:
    """Separate an optional Hermes ``<untrusted_tool_result>`` wrapper around JSON in O(n) time."""
    stripped = result.lstrip()
    if stripped.startswith(("{", "[")):
        return "", result, ""
    if not result.startswith(_UNTRUSTED_OPEN_PREFIX):
        return "", result, ""
    after_name = result[len(_UNTRUSTED_OPEN_PREFIX) : len(_UNTRUSTED_OPEN_PREFIX) + 1]
    if after_name not in (">", " ", "\t"):
        return "", result, ""
    tag_end = result.find(">", len(_UNTRUSTED_OPEN_PREFIX), _UNTRUSTED_MAX_OPEN_TAG)
    if tag_end < 0:
        return "", result, ""
    stripped_right = result.rstrip()
    if not stripped_right.endswith(_UNTRUSTED_CLOSE_TAG):
        return "", result, ""
    close_idx = len(stripped_right) - len(_UNTRUSTED_CLOSE_TAG)
    if close_idx <= tag_end + 1:
        return "", result, ""
    pos = tag_end + 1
    if result.startswith("\r\n", pos):
        pos += 2
    elif result.startswith("\n", pos):
        pos += 1
    else:
        return "", result, ""
    if pos < close_idx and result[pos] not in "{[":
        nl = result.find("\n", pos, close_idx)
        if nl < 0:
            return "", result, ""
        pos = nl + 1
        if result.startswith("\r\n", pos):
            pos += 2
        elif result.startswith("\n", pos):
            pos += 1
    if pos >= close_idx or result[pos] not in "{[":
        return "", result, ""
    body_end = close_idx
    if body_end >= pos + 2 and result[body_end - 2 : body_end] == "\r\n":
        body_end -= 2
    elif body_end >= pos + 1 and result[body_end - 1] == "\n":
        body_end -= 1
    if body_end <= pos or result[body_end - 1] not in "}]":
        return "", result, ""
    return result[:pos], result[pos:body_end], result[body_end:]


def _trim_snippet_text(text: str, seen_lines: set[str], max_chars: int = TAIL_SNIPPET_MAX_CHARS) -> str:
    """Drop repeated boilerplate lines already seen in higher-ranked hits and bound tail length."""
    kept_lines: list[str] = []
    local_seen: set[str] = set()
    for raw_line in text.splitlines():
        normalized = " ".join(raw_line.split())
        if len(normalized) >= _TAIL_DEDUP_MIN_LINE_CHARS and (
            normalized in seen_lines or normalized in local_seen
        ):
            continue
        if len(normalized) >= _TAIL_DEDUP_MIN_LINE_CHARS:
            local_seen.add(normalized)
        kept_lines.append(raw_line)
    compact = "\n".join(kept_lines).strip()
    if len(compact) <= max_chars:
        for line in compact.split("\n"):
            normalized = " ".join(line.split())
            if len(normalized) >= _TAIL_DEDUP_MIN_LINE_CHARS:
                seen_lines.add(normalized)
        return compact
    clipped = compact[: max_chars - 3].rstrip()
    if " " in clipped and len(clipped) > max_chars // 2:
        clipped = clipped.rsplit(" ", 1)[0].rstrip()
    surviving_lines = clipped.split("\n")
    if len(clipped) < len(compact) and compact[len(clipped) :].split("\n", 1)[0].strip():
        complete_lines = surviving_lines[:-1]
    else:
        complete_lines = surviving_lines
    for line in complete_lines:
        normalized = " ".join(line.split())
        if len(normalized) >= _TAIL_DEDUP_MIN_LINE_CHARS:
            seen_lines.add(normalized)
    return f"{clipped}..."


def _is_pure_nav_link_line(stripped: str) -> bool:
    """Return True for short markdown link-only navigation lines (no surrounding prose)."""
    if not stripped or len(stripped) > 100 or stripped.startswith("#"):
        return False
    body = stripped
    if body.startswith(("- ", "* ", "+ ")):
        body = body[2:].strip()
    if not body.startswith("[") or not body.endswith(")"):
        return False
    close_bracket = body.find("](")
    if close_bracket < 1:
        return False
    # Reject lines with multiple prose sentences or extra links outside a single nav entry.
    if body.find("](", close_bracket + 2) >= 0:
        return False
    label = body[1:close_bracket].strip()
    return 0 < len(label) <= 48 and ". " not in label


def _is_standalone_image_line(stripped: str) -> bool:
    if not stripped or len(stripped) > 300:
        return False
    if stripped.startswith("[IMAGE:") and stripped.endswith("]"):
        return True
    if stripped.startswith("![") and stripped.endswith(")") and "](" in stripped:
        return stripped.find("](", stripped.find("](") + 2) < 0
    return False


def _single_markdown_link_label(stripped: str) -> str | None:
    """Return the label of a standalone ``[label](url)`` line (with optional list bullet), or None."""
    if not stripped or len(stripped) > 200 or stripped.startswith("#"):
        return None
    body = stripped
    if body.startswith(("- ", "* ", "+ ")):
        body = body[2:].strip()
    if not body.startswith("[") or not body.endswith(")"):
        return None
    close_bracket = body.find("](")
    if close_bracket < 1 or body.find("](", close_bracket + 2) >= 0:
        return None
    url_part = body[close_bracket + 2 : -1]
    if not url_part or any(ch.isspace() for ch in url_part) or "(" in url_part or ")" in url_part:
        return None
    return body[1:close_bracket].strip() or None


def _is_session_chrome_banner(stripped: str, low: str) -> bool:
    """Return True only for standalone session/reload chrome banners, never prose quoting them."""
    if low in _SESSION_EXACT_CHROME:
        return True
    if _is_inline_spa_error_widget(stripped):
        return True
    if len(low) <= 600 and low.startswith(_SESSION_RELOAD_PREFIXES) and low.endswith("to refresh your session."):
        return True
    return False


def _is_nav_chrome_heading(stripped: str, *, include_header_controls: bool = False) -> bool:
    """Return True only for explicit navigation-chrome headings (never content headings)."""
    if not stripped.startswith("#"):
        return False
    hashes = len(stripped) - len(stripped.lstrip("#"))
    heading_text = " ".join(stripped.lstrip("#").strip().lower().split())
    if heading_text in _NAV_CHROME_HEADINGS:
        return True
    # Sub-headings like `## Collapse file tree` are GitHub UI controls; level-1 `# ...` stays an article title.
    return include_header_controls and hashes >= 2 and heading_text in _HEADER_ONLY_CHROME


def _is_inline_spa_error_widget(stripped: str) -> bool:
    """Return True only for a standalone SPA reload-error widget line, never surrounding prose."""
    if not stripped or len(stripped) > 220:
        return False
    low = " ".join(stripped.lower().split())
    prefix = f"{_INLINE_SPA_ERROR_PHRASE}("
    if not low.startswith(prefix):
        return False
    tail = low[len(prefix) :]
    if tail.endswith(")."):
        url_part = tail[:-2]
    elif tail.endswith(")"):
        url_part = tail[:-1]
    else:
        return False
    return bool(url_part) and " " not in url_part and ")" not in url_part and "(" not in url_part


def _is_chrome_boilerplate_line(
    stripped: str, *, strip_images: bool = False, include_header_controls: bool = False
) -> bool:
    """Detect obvious standalone nav/cookie/session/footer chrome outside code fences in O(n)."""
    if not stripped:
        return False
    if stripped.startswith("#"):
        return _is_nav_chrome_heading(stripped, include_header_controls=include_header_controls)
    if strip_images and _is_standalone_image_line(stripped):
        return True
    low = " ".join(stripped.lower().split())
    if low in _NAV_EXACT_CHROME or (include_header_controls and low in _HEADER_ONLY_CHROME):
        return True
    link_label = _single_markdown_link_label(stripped)
    if link_label is not None:
        norm_label = " ".join(link_label.lower().split())
        if norm_label in _NAV_EXACT_CHROME or (include_header_controls and norm_label in _HEADER_ONLY_CHROME):
            return True
    if len(low) <= 280 and any(phrase in low for phrase in _COOKIE_CHROME_PHRASES):
        return True
    if _is_session_chrome_banner(stripped, low):
        return True
    if len(low) <= 180 and (
        low.startswith(("©", "copyright "))
        or any(phrase in low for phrase in _FOOTER_CHROME_PHRASES)
    ):
        return True
    # Pipe-delimited nav bar (not a markdown table row bounded by leading/trailing '|').
    if not (stripped.startswith("|") and stripped.endswith("|")) and stripped.count(" | ") >= 3:
        parts = [seg.strip() for seg in stripped.split(" | ") if seg.strip()]
        if len(parts) >= 4 and (sum(len(seg) for seg in parts) / len(parts)) <= 22:
            return True
    return False


def _parse_standalone_markdown_link(
    stripped: str,
    *,
    allow_bullet: bool = False,
    allow_empty_label: bool = False,
) -> tuple[str, str] | None:
    """Return ``(label, url)`` for a standalone ``[label](url)`` line in O(n), or None."""
    if not stripped or len(stripped) > 260 or stripped.startswith(("#", ">")):
        return None
    body = stripped
    if allow_bullet and body.startswith(("- ", "* ", "+ ")):
        body = body[2:].strip()
    if not body.startswith("[") or not body.endswith(")"):
        return None
    close_bracket = body.find("](")
    if close_bracket < 0 or (not allow_empty_label and close_bracket < 1):
        return None
    if body.find("](", close_bracket + 2) >= 0:
        return None
    label = body[1:close_bracket].strip()
    if "[" in label or "]" in label:
        return None
    if not allow_empty_label and not label:
        return None
    url_part = body[close_bracket + 2 : -1]
    if not url_part or any(ch.isspace() for ch in url_part) or "(" in url_part or ")" in url_part:
        return None
    return label, url_part


def _is_extended_nav_link_line(stripped: str) -> bool:
    """Return True for a standalone markdown navigation link line (including longer doc URLs)."""
    parsed = _parse_standalone_markdown_link(stripped, allow_bullet=True, allow_empty_label=False)
    if parsed is None:
        return False
    label, _ = parsed
    return 0 < len(label) <= 48 and ". " not in label


def _is_in_page_anchor_nav_line(stripped: str) -> bool:
    """Return True for a standalone markdown navigation link pointing to an in-page ``#fragment``."""
    parsed = _parse_standalone_markdown_link(stripped, allow_bullet=True, allow_empty_label=False)
    if parsed is None:
        return False
    label, url_part = parsed
    return 0 < len(label) <= 48 and ". " not in label and "#" in url_part


def _is_standalone_anchor_spam_line(stripped: str) -> bool:
    """Return True only for a standalone heading-anchor stub like ``[#](#section)`` or ``[Permalink](#id)``."""
    parsed = _parse_standalone_markdown_link(stripped, allow_bullet=False, allow_empty_label=True)
    if parsed is None:
        return False
    label, url_part = parsed
    if "#" not in url_part:
        return False
    return " ".join(label.lower().split()) in _ANCHOR_SPAM_LABELS


def _is_toc_label_line(stripped: str) -> bool:
    """Return True for an explicit standalone TOC label or subheading (never a level-1 ``#`` title)."""
    if not stripped or len(stripped) > 64:
        return False
    if stripped.startswith("#"):
        hashes = len(stripped) - len(stripped.lstrip("#"))
        if hashes < 2:
            return False
        text = stripped[hashes:].strip()
    else:
        text = stripped
    if len(text) >= 4 and (
        (text.startswith("**") and text.endswith("**"))
        or (text.startswith("__") and text.endswith("__"))
    ):
        text = text[2:-2].strip()
    text = text.rstrip(":").strip()
    return " ".join(text.lower().split()) in _IN_PAGE_TOC_LABELS


def _is_inline_toc_bar(stripped: str) -> bool:
    """Return True for an unambiguous one-line ``On this page   A · B · C`` TOC bar."""
    if not stripped or len(stripped) > 320 or stripped.startswith(("#", ">", "|")):
        return False
    low = stripped.lower()
    rest = ""
    matched = False
    for prefix in _IN_PAGE_TOC_LABELS:
        if low.startswith(prefix):
            tail = stripped[len(prefix) :]
            if tail and tail[0] in (" ", "\t", ":"):
                rest = tail.lstrip(" \t:").strip()
                matched = True
                break
    if not matched or not rest or ". " in rest or rest[-1] in ".?!":
        return False
    for sep in _INLINE_TOC_SEPARATORS:
        if sep not in rest:
            continue
        parts = [seg.strip() for seg in rest.split(sep) if seg.strip()]
        if len(parts) < 2:
            continue
        labels: list[str] = []
        all_anchor_links = True
        valid = True
        for seg in parts:
            parsed = _parse_standalone_markdown_link(seg, allow_bullet=False, allow_empty_label=False)
            if parsed is not None:
                label, url_part = parsed
                if "#" not in url_part:
                    all_anchor_links = False
            else:
                label = seg
                all_anchor_links = False
            if not 0 < len(label) <= 48 or ". " in label:
                valid = False
                break
            labels.append(label)
        min_parts = 2 if all_anchor_links else 3
        if valid and len(labels) >= min_parts and (sum(len(label) for label in labels) / len(labels)) <= 28:
            return True
    return False


def _classify_breadcrumb_line(stripped: str) -> tuple[str, str] | None:
    """Classify an unambiguous standalone breadcrumb line as ``('linked', key)`` or ``('plain', key)``."""
    if not stripped or len(stripped) > 240:
        return None
    if stripped.startswith(("#", ">", "|", "-", "*", "+", "/", "./", "../", "~")):
        return None
    if ". " in stripped or stripped[-1] in ".?!:;":
        return None
    for sep in _BREADCRUMB_SEPARATORS:
        if sep not in stripped:
            continue
        raw_parts = [seg.strip() for seg in stripped.split(sep)]
        if any(not seg for seg in raw_parts) or not 2 <= len(raw_parts) <= 8:
            continue
        linked_count = 0
        labels: list[str] = []
        valid = True
        for seg in raw_parts:
            parsed = _parse_standalone_markdown_link(seg, allow_bullet=False, allow_empty_label=False)
            if parsed is not None:
                label = parsed[0]
                if not 0 < len(label) <= 40 or ". " in label:
                    valid = False
                    break
                linked_count += 1
                labels.append(label)
            else:
                if (
                    not 0 < len(seg) <= 40
                    or ". " in seg
                    or any(ch in _BREADCRUMB_FORBIDDEN_CHARS for ch in seg)
                    or "[" in seg
                    or "]" in seg
                    or "://" in seg
                    or seg.startswith(("/", "./", "../", "~"))
                ):
                    valid = False
                    break
                labels.append(seg)
        if not valid or (sum(len(label) for label in labels) / len(labels)) > 24:
            continue
        if sum(1 for label in labels if any(ch.isalpha() for ch in label)) < 2:
            continue
        key = " ".join(stripped.lower().split())
        if linked_count >= 1:
            return ("linked", key)
        if len(raw_parts) >= 3:
            return ("plain", key)
    return None


def _fence_marker(stripped: str) -> tuple[str, int] | None:
    if len(stripped) < 3:
        return None
    char = stripped[0]
    if char not in ("`", "~"):
        return None
    count = 0
    while count < len(stripped) and stripped[count] == char:
        count += 1
    if count < 3:
        return None
    # CommonMark: a backtick fence info string cannot contain backticks (prevents ```inline``` false opens).
    if char == "`" and "`" in stripped[count:]:
        return None
    return char, count


def _is_extended_or_pure_nav_link_line(stripped: str) -> bool:
    """Return True for either short or long-URL standalone markdown navigation link lines."""
    return _is_extended_nav_link_line(stripped) or _is_pure_nav_link_line(stripped)


def _strip_page_chrome(
    text: str,
    *,
    strip_images: bool = False,
    extended_doc_chrome: bool = False,
) -> str:
    """Strip explicit header/footer web-page chrome in O(n) while keeping article body and code fences verbatim.

    When ``extended_doc_chrome`` is True (opt-in), also strips unambiguous extended documentation
    chrome missed by header/footer defaults: contiguous leading nav-link sidebars beyond 30 lines,
    duplicated nav-link clusters, duplicated header or linked breadcrumbs, inline/anchor-only
    ``On this page`` TOC chrome, code-fence-adjacent ``Copy`` widgets, and standalone anchor-link
    stubs. Unique body prose, lists, warnings, tables, fenced code, line endings, and trailing
    Hermes truncation notices are preserved verbatim.
    """
    if not text:
        return ""
    had_trailing_nl = text.endswith("\n")
    body_text = text[:-1] if had_trailing_nl else text
    lines = body_text.split("\n")
    if not lines:
        return ""
    line_count = len(lines)
    fenced = [False] * line_count
    fence_open = [False] * line_count
    fence_close = [False] * line_count
    scan_fence: tuple[str, int] | None = None
    for idx, raw_line in enumerate(lines):
        stripped = raw_line.strip()
        marker = _fence_marker(stripped)
        if scan_fence is not None:
            fenced[idx] = True
            if (
                marker is not None
                and marker[0] == scan_fence[0]
                and marker[1] >= scan_fence[1]
                and not stripped[marker[1] :].strip()
            ):
                fence_close[idx] = True
                scan_fence = None
            continue
        if marker is not None:
            fenced[idx] = True
            fence_open[idx] = True
            scan_fence = marker

    in_page_toc_lines: set[int] = set()
    breadcrumbs: dict[int, tuple[str, str]] = {}
    plain_breadcrumb_counts: Counter[str] = Counter()
    anchor_spam_lines: set[int] = set()
    inline_toc_lines: set[int] = set()
    code_copy_lines: set[int] = set()
    nav_clusters: list[tuple[int, int, tuple[str, ...]]] = []
    nav_cluster_at: dict[int, tuple[int, tuple[str, ...]]] = {}

    if extended_doc_chrome:
        # 1. Explicit "On this page" / "Table of contents" heading/label + contiguous #anchor links.
        idx = 0
        while idx < line_count:
            if fenced[idx]:
                idx += 1
                continue
            stripped = lines[idx].strip()
            if _is_toc_label_line(stripped):
                probe = idx + 1
                while probe < line_count and not fenced[probe] and not lines[probe].strip():
                    probe += 1
                end = probe
                while (
                    end < line_count
                    and not fenced[end]
                    and _is_in_page_anchor_nav_line(lines[end].strip())
                ):
                    end += 1
                if end - probe >= _IN_PAGE_TOC_MIN_LINKS:
                    in_page_toc_lines.add(idx)
                    in_page_toc_lines.update(range(probe, end))
                    idx = end
                    continue
            idx += 1

        # 2. Inline TOC bars, standalone anchor-link spam, and breadcrumb candidates.
        for idx in range(line_count):
            if fenced[idx] or idx in in_page_toc_lines:
                continue
            stripped = lines[idx].strip()
            if not stripped:
                continue
            if _is_standalone_anchor_spam_line(stripped):
                anchor_spam_lines.add(idx)
                continue
            if _is_inline_toc_bar(stripped):
                inline_toc_lines.add(idx)
                continue
            bc = _classify_breadcrumb_line(stripped)
            if bc is not None:
                breadcrumbs[idx] = bc
                if bc[0] == "plain":
                    plain_breadcrumb_counts[bc[1]] += 1

        # 3. Code-fence-adjacent Copy widgets (scanning outward from each fence boundary in O(n)).
        repeat_copy_candidates: set[int] = set()

        def _scan_copy_widgets(start: int, step: int) -> None:
            pos = start
            while 0 <= pos < line_count and not fenced[pos]:
                stripped = lines[pos].strip()
                if not stripped or pos in anchor_spam_lines:
                    pos += step
                    continue
                low = " ".join(stripped.lower().split())
                if low in _CODE_COPY_EXACT_UNAMBIGUOUS:
                    code_copy_lines.add(pos)
                    pos += step
                    continue
                if low in _CODE_COPY_REPEAT_ONLY:
                    repeat_copy_candidates.add(pos)
                    pos += step
                    continue
                break

        for idx in range(line_count):
            if fence_open[idx]:
                _scan_copy_widgets(idx - 1, -1)
            if fence_close[idx]:
                _scan_copy_widgets(idx + 1, 1)
        if len(repeat_copy_candidates) >= 2:
            code_copy_lines.update(repeat_copy_candidates)

        # 4. Maximal contiguous markdown navigation-link clusters (>= 4 links outside fences).
        idx = 0
        while idx < line_count:
            if (
                fenced[idx]
                or idx in in_page_toc_lines
                or idx in anchor_spam_lines
                or idx in inline_toc_lines
                or idx in code_copy_lines
            ):
                idx += 1
                continue
            stripped = lines[idx].strip()
            if _is_extended_or_pure_nav_link_line(stripped) and not _is_chrome_boilerplate_line(
                stripped, strip_images=strip_images, include_header_controls=False
            ):
                end = idx + 1
                while end < line_count and not fenced[end] and end not in in_page_toc_lines and end not in anchor_spam_lines:
                    next_stripped = lines[end].strip()
                    if _is_extended_or_pure_nav_link_line(next_stripped) and not _is_chrome_boilerplate_line(
                        next_stripped, strip_images=strip_images, include_header_controls=False
                    ):
                        end += 1
                    else:
                        break
                if end - idx >= _NAV_LINK_CLUSTER_MIN:
                    sig = tuple(" ".join(lines[k].strip().split()) for k in range(idx, end))
                    nav_clusters.append((idx, end, sig))
                    nav_cluster_at[idx] = (end, sig)
                idx = end
                continue
            idx += 1

    first_heading_idx: int | None = None
    for idx, raw_line in enumerate(lines):
        if fenced[idx] or idx in in_page_toc_lines:
            continue
        stripped = raw_line.strip()
        if stripped.startswith("#") and not _is_nav_chrome_heading(stripped, include_header_controls=True):
            first_heading_idx = idx
            break

    def _is_extended_header_chrome(idx: int) -> bool:
        if idx in in_page_toc_lines or idx in inline_toc_lines or idx in anchor_spam_lines or idx in code_copy_lines:
            return True
        bc = breadcrumbs.get(idx)
        if bc is not None:
            return bc[0] == "linked" or plain_breadcrumb_counts[bc[1]] >= 2
        return False

    # Header chrome zone: strictly before the first heading (capped at 30 lines by default, or
    # extended across an unbroken leading chrome/nav-link sidebar prefix up to _EXTENDED_HEADER_MAX_LINES
    # when extended_doc_chrome is enabled). Under extended_doc_chrome, over-limit leading prefixes
    # (> _EXTENDED_HEADER_MAX_LINES non-blank span on either heading or no-heading pages) and unique
    # link lists after ordinary prose are preserved intact so no run is partially sliced.
    prefix_end = 0
    over_limit_prefix_end = 0
    if extended_doc_chrome:
        scan_limit = first_heading_idx if first_heading_idx is not None else line_count
        i = 0
        last_nonblank = -1
        while i < scan_limit and not fenced[i]:
            if i in nav_cluster_at:
                end = nav_cluster_at[i][0]
                if end <= scan_limit:
                    last_nonblank = end - 1
                    i = end
                    continue
                break
            stripped = lines[i].strip()
            if not stripped:
                i += 1
                continue
            if (
                _is_chrome_boilerplate_line(stripped, strip_images=strip_images, include_header_controls=True)
                or _is_extended_header_chrome(i)
            ):
                last_nonblank = i
                i += 1
                continue
            break
        if last_nonblank >= _EXTENDED_HEADER_MAX_LINES:
            over_limit_prefix_end = i
            prefix_end = 0
            header_end = 0
        else:
            prefix_end = i
            header_end = max(min(first_heading_idx, 30), prefix_end) if first_heading_idx is not None else prefix_end
    elif first_heading_idx is not None:
        header_end = min(first_heading_idx, 30)
    else:
        i = 0
        while i < line_count and not fenced[i]:
            stripped = lines[i].strip()
            if not stripped or _is_chrome_boilerplate_line(
                stripped, strip_images=strip_images, include_header_controls=True
            ):
                i += 1
            elif _is_pure_nav_link_line(stripped):
                run = i
                while run < line_count and not fenced[run] and _is_pure_nav_link_line(lines[run].strip()):
                    run += 1
                if run - i >= _NAV_LINK_CLUSTER_MIN:
                    i = run
                else:
                    break
            else:
                break
        header_end = i

    header_plain_breadcrumbs: set[str] = set()
    seen_linked_breadcrumbs: set[str] = set()
    seen_nav_clusters: set[tuple[str, ...]] = set()
    if extended_doc_chrome:
        for idx in range(header_end):
            bc = breadcrumbs.get(idx)
            if bc is not None:
                if bc[0] == "plain" and plain_breadcrumb_counts[bc[1]] >= 2:
                    header_plain_breadcrumbs.add(bc[1])
                elif bc[0] == "linked":
                    seen_linked_breadcrumbs.add(bc[1])
        for start, end, sig in nav_clusters:
            if start < prefix_end and end <= prefix_end:
                seen_nav_clusters.add(sig)

    # Preserve a trailing Hermes web_extract truncation notice verbatim while still
    # cleaning trailing page chrome immediately above it.
    preserved_tail_start = line_count
    for idx in range(max(header_end, over_limit_prefix_end, line_count - 8), line_count):
        if not fenced[idx] and lines[idx].strip() == _HERMES_TRUNCATED_HEADER:
            preserved_tail_start = idx
            break

    # Trailing footer chrome zone: only contiguous explicit footer/banner/pipe-nav lines at the
    # very end (never strip unique trailing markdown link lists, which may be article references).
    floor = first_heading_idx + 1 if first_heading_idx is not None else max(header_end, over_limit_prefix_end)
    j = preserved_tail_start - 1
    while j >= floor and not fenced[j]:
        stripped = lines[j].strip()
        if not stripped or _is_chrome_boilerplate_line(stripped, strip_images=strip_images):
            j -= 1
        elif extended_doc_chrome and (
            j in in_page_toc_lines
            or j in inline_toc_lines
            or j in anchor_spam_lines
            or j in code_copy_lines
            or (
                j in breadcrumbs
                and (breadcrumbs[j][0] == "linked" or breadcrumbs[j][1] in header_plain_breadcrumbs)
            )
        ):
            j -= 1
        else:
            break
    footer_start = j + 1

    out: list[str] = []
    nav_buffer: list[tuple[int, str]] = []
    blank_run = 0
    last_kept_idx = -1

    def _flush_nav() -> None:
        nonlocal blank_run, last_kept_idx
        if not nav_buffer:
            return
        if len(nav_buffer) < _NAV_LINK_CLUSTER_MIN:
            for item_idx, item_line in nav_buffer:
                out.append(item_line)
                last_kept_idx = item_idx
            blank_run = 0
        nav_buffer.clear()

    # 1. Clean leading header chrome zone (explicit chrome patterns only; no arbitrary prose dedup).
    idx = 0
    while idx < header_end:
        raw_line = lines[idx]
        if fenced[idx]:
            _flush_nav()
            blank_run = 0
            out.append(raw_line)
            last_kept_idx = idx
            idx += 1
            continue
        if extended_doc_chrome and idx < prefix_end and idx in nav_cluster_at and nav_cluster_at[idx][0] <= prefix_end:
            _flush_nav()
            idx = nav_cluster_at[idx][0]
            continue
        stripped = raw_line.strip()
        if not stripped:
            _flush_nav()
            blank_run += 1
            if blank_run <= 1 and out:
                out.append(raw_line)
            idx += 1
            continue
        if _is_chrome_boilerplate_line(
            stripped, strip_images=strip_images, include_header_controls=True
        ):
            _flush_nav()
            idx += 1
            continue
        if extended_doc_chrome and _is_extended_header_chrome(idx):
            _flush_nav()
            idx += 1
            continue
        if not extended_doc_chrome and _is_pure_nav_link_line(stripped):
            nav_buffer.append((idx, raw_line))
            idx += 1
            continue
        if extended_doc_chrome and idx >= prefix_end and idx in nav_cluster_at:
            seen_nav_clusters.add(nav_cluster_at[idx][1])
        _flush_nav()
        blank_run = 0
        out.append(raw_line)
        last_kept_idx = idx
        idx += 1
    _flush_nav()

    # 2. Preserve article body verbatim (only drop unambiguous SPA reload-widget stubs,
    # opt-in extended doc chrome, and collapse multi-blank runs outside code fences).
    idx = header_end
    while idx < footer_start:
        raw_line = lines[idx]
        if extended_doc_chrome and idx < over_limit_prefix_end:
            if idx in nav_cluster_at and nav_cluster_at[idx][0] <= over_limit_prefix_end:
                end, sig = nav_cluster_at[idx]
                seen_nav_clusters.add(sig)
                out.extend(lines[idx:end])
                blank_run = 0
                last_kept_idx = end - 1
                idx = end
                continue
            out.append(raw_line)
            if raw_line.strip():
                blank_run = 0
                last_kept_idx = idx
            else:
                blank_run += 1
            idx += 1
            continue
        if fenced[idx]:
            blank_run = 0
            out.append(raw_line)
            last_kept_idx = idx
            idx += 1
            continue
        stripped = raw_line.strip()
        if not stripped:
            blank_run += 1
            if blank_run <= 1 and out:
                out.append(raw_line)
            idx += 1
            continue
        if _is_inline_spa_error_widget(stripped):
            idx += 1
            continue
        if extended_doc_chrome:
            if (
                idx in in_page_toc_lines
                or idx in inline_toc_lines
                or idx in anchor_spam_lines
                or idx in code_copy_lines
            ):
                idx += 1
                continue
            bc = breadcrumbs.get(idx)
            if bc is not None:
                kind, key = bc
                if kind == "plain" and key in header_plain_breadcrumbs:
                    idx += 1
                    continue
                if kind == "linked":
                    if key in seen_linked_breadcrumbs:
                        idx += 1
                        continue
                    seen_linked_breadcrumbs.add(key)
            if idx in nav_cluster_at and nav_cluster_at[idx][0] <= footer_start:
                end, sig = nav_cluster_at[idx]
                if sig in seen_nav_clusters:
                    idx = end
                    continue
                seen_nav_clusters.add(sig)
                out.extend(lines[idx:end])
                blank_run = 0
                last_kept_idx = end - 1
                idx = end
                continue
        blank_run = 0
        out.append(raw_line)
        last_kept_idx = idx
        idx += 1

    # 3. Trailing footer chrome zone [footer_start, preserved_tail_start) is omitted;
    # re-attach any trailing Hermes truncation notice verbatim.
    while out and not out[-1].strip():
        out.pop()
    if not out:
        return ""
    if preserved_tail_start < line_count:
        if footer_start < preserved_tail_start or (extended_doc_chrome and last_kept_idx < preserved_tail_start - 1):
            sep_line = lines[preserved_tail_start - 1]
            local_blank = "\r" if out[-1].endswith("\r") else ""
            out.append(sep_line if not sep_line.strip() else local_blank)
        out.extend(lines[preserved_tail_start:])
    if out == lines:
        return text
    if not had_trailing_nl and out[-1].endswith("\r") and not lines[-1].endswith("\r"):
        out[-1] = out[-1][:-1]
    joined = "\n".join(out)
    return f"{joined}\n" if had_trailing_nl else joined


def _project_records(
    records: list[dict[str, Any]],
    version: str,
    omitted: list[str],
    *,
    extended_doc_chrome: bool = False,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Apply full-group drops and optional ranked tail-snippet or web-extract chrome compaction."""
    compact_tail = (
        version == "search_results_v1"
        and "tail_snippets" in omitted
        and "snippets_and_content" not in omitted
    )
    strip_chrome = version == "web_extract_v1" and "page_chrome" in omitted
    strip_images = strip_chrome and "links_and_media" in omitted
    drop_raw_html = version == "web_extract_v1" and "raw_and_html" in omitted
    transform_groups = {"tail_snippets", "page_chrome", "raw_and_html"}
    drop_groups = [gid for gid in omitted if gid not in transform_groups]
    drop = frozenset(key for gid in drop_groups for key in SCHEMAS[version][2][gid][1])
    tail_fields = SCHEMAS["search_results_v1"][2]["tail_snippets"][1] if compact_tail else ()
    chrome_fields = SCHEMAS["web_extract_v1"][2]["page_chrome"][1] if strip_chrome else ()
    seen_lines: set[str] = set()
    projected: list[dict[str, Any]] = []
    dropped_any_raw = False
    cleaned_any_chrome = False
    for index, record in enumerate(records):
        item = _project(record, drop) if drop else dict(record)
        # Clean page chrome BEFORE evaluating raw_and_html so a chrome-only readable stub
        # never causes raw_content/html to be dropped and leave the page empty.
        if strip_chrome:
            cleaned_map: dict[str, str] = {}
            for key in chrome_fields:
                val = item.get(key)
                if isinstance(val, str) and key not in MANDATORY_KEYS:
                    cleaned_map[key] = _strip_page_chrome(
                        val,
                        strip_images=strip_images,
                        extended_doc_chrome=extended_doc_chrome,
                    )
            has_any_text_after = any(cleaned.strip() for cleaned in cleaned_map.values()) or any(
                isinstance(item.get(raw_key), str) and item[raw_key].strip()
                for raw_key in _EXTRACT_RAW_KEYS
            )
            if has_any_text_after:
                for key, cleaned in cleaned_map.items():
                    if cleaned != item.get(key):
                        cleaned_any_chrome = True
                    item[key] = cleaned
        if drop_raw_html and any(
            isinstance(item.get(key), str) and item[key].strip() for key in _EXTRACT_READABLE_KEYS
        ):
            for raw_key in _EXTRACT_RAW_KEYS:
                if raw_key not in MANDATORY_KEYS and raw_key in item:
                    item.pop(raw_key, None)
                    dropped_any_raw = True
        if compact_tail:
            if index < TAIL_SNIPPET_KEEP_TOP:
                for key in tail_fields:
                    val = item.get(key)
                    if isinstance(val, str):
                        for raw_line in val.splitlines():
                            norm = " ".join(raw_line.split())
                            if len(norm) >= _TAIL_DEDUP_MIN_LINE_CHARS:
                                seen_lines.add(norm)
            else:
                for key in tail_fields:
                    val = item.get(key)
                    if isinstance(val, str) and key not in MANDATORY_KEYS:
                        item[key] = _trim_snippet_text(val, seen_lines)
        projected.append(item)
    actual_omitted = list(omitted)
    if drop_raw_html and not dropped_any_raw:
        actual_omitted = [gid for gid in actual_omitted if gid != "raw_and_html"]
    if strip_chrome and not cleaned_any_chrome:
        actual_omitted = [gid for gid in actual_omitted if gid != "page_chrome"]
    return projected, actual_omitted


class PredictiveProjector:
    """Hook handlers sharing bounded per-turn intent and the async decision pool."""

    def __init__(
        self,
        client_factory: Callable[[], Any],
        *,
        enabled: Callable[[], bool] = lambda: True,
        extended_doc_chrome: Callable[[], bool] | bool = False,
        service: AsyncDecisionService | None = None,
        omit_threshold: float = 0.85,
        min_bytes: int = 4096,
        deadline_seconds: float = 8.0,
        data_dir: Callable[[], Any] | None = None,
        deleted_sessions: DeletedSessions | None = None,
    ) -> None:
        self.client_factory = client_factory
        self.enabled = enabled
        self._extended_doc_chrome: Callable[[], bool] = (
            extended_doc_chrome
            if callable(extended_doc_chrome)
            else (lambda flag=bool(extended_doc_chrome): flag)
        )
        self.service = service or AsyncDecisionService()
        self.omit_threshold = omit_threshold
        self.min_bytes = min_bytes
        self.deadline_seconds = deadline_seconds
        self.data_dir = data_dir
        self._lock = threading.Lock()
        self._intents: OrderedDict[tuple[str, ...], tuple[str, str] | None] = OrderedDict()
        self._intent_reasons: OrderedDict[tuple[str, ...], str | None] = OrderedDict()
        # (*scope, turn, call id) -> (intent hash, schema, call hash), recorded at tool start.
        self._calls: OrderedDict[tuple[str, ...], tuple[str, str, str]] = OrderedDict()
        # Remaining turns to pre-warm a decision after an eligible tool was seen (session-scoped).
        self._eligible_turns: OrderedDict[tuple[str, ...], int] = OrderedDict()
        # session_scope -> (turn, call hashes projected this turn, call hashes projected the turn before).
        self._projected: OrderedDict[tuple[str, ...], tuple[str, dict[str, None], dict[str, None]]] = OrderedDict()
        # Failed decision keys so concurrent calls sharing one failed job all record miss_error.
        self._failed_decisions: OrderedDict[tuple[tuple[str, ...], str, str], None] = OrderedDict()
        self._decision_gen: OrderedDict[tuple[tuple[str, ...], str, str], int] = OrderedDict()
        self._retired_sessions = deleted_sessions or DeletedSessions()
        self._next_decision_gen = 0
        self._last_error_warn_at = 0.0
        self._counts = dict.fromkeys((
            "eligible_calls", "hits", "misses", "saved_bytes", "jev_calls", "jev_errors", "archives_written",
            "skipped_long_prompt", "policy_retain", "skipped_small", "skipped_low_savings", "repeat_bypass",
        ), 0)

    def _scope_retired_locked(self, *scopes: tuple[str, ...] | None) -> bool:
        return any(
            scope is not None and scope_matches_sessions(scope, self._retired_sessions)
            for scope in scopes
        )

    def dispose_sessions(self, session_ids: frozenset[str]) -> None:
        """Clear in-memory projection state and cancel queued work for deleted sessions."""
        with self._lock:
            self._retired_sessions.update(session_ids)
            for mapping in (self._intents, self._intent_reasons, self._eligible_turns, self._projected):
                for key in [k for k in mapping if scope_matches_sessions(k, session_ids)]:
                    mapping.pop(key, None)
            for key in [k for k in self._calls if scope_matches_sessions(k, session_ids)]:
                self._calls.pop(key, None)
            for mapping in (self._failed_decisions, self._decision_gen):
                for key in [k for k in mapping if scope_matches_sessions(k[0], session_ids)]:
                    mapping.pop(key, None)
        self.service.cancel_where(
            lambda key: isinstance(key, tuple) and len(key) == 3 and scope_matches_sessions(key[0], session_ids)
        )

    def _count(self, key: str, delta: int = 1) -> None:
        with self._lock:
            self._counts[key] += delta

    @staticmethod
    def _scope(session_id: Any, task_id: Any) -> tuple[str, ...] | None:
        return OutputCompactionGuard._scope(session_id, task_id)

    @staticmethod
    def _session_scope(session_id: Any, task_id: Any) -> tuple[str, ...] | None:
        """Cross-turn scope keyed by session_id when present, falling back to per-turn scope.

        Hermes v1.0.0 generates a fresh random UUID ``effective_task_id`` on each turn when
        no explicit task_id is supplied; keying cross-turn pre-warm and repeat-call tracking
        by session_id keeps them intact across turns while still rejecting invalid IDs.
        """
        scope = OutputCompactionGuard._scope(session_id, task_id)
        if scope is None:
            return None
        session = OutputCompactionGuard._identity(session_id)
        return ("session", session) if session else scope

    def status(self) -> dict[str, Any]:
        with self._lock:
            counts = dict(self._counts)
        return {
            "enabled": bool(self.enabled()),
            "extended_doc_chrome": bool(self._extended_doc_chrome()),
            "hooks": ["pre_llm_call", "on_tool_start", "transform_tool_result"],
            "schemas": sorted(SCHEMAS),
            "omit_threshold": self.omit_threshold,
            "min_bytes": self.min_bytes,
            **counts,
        }

    def capture_intent(
        self,
        session_id: Any = "",
        task_id: Any = None,
        user_message: Any = "",
        turn_id: Any = None,
        **_: Any,
    ) -> None:
        scope = self._scope(session_id, task_id)
        session_scope = self._session_scope(session_id, task_id)
        if scope is None or session_scope is None:
            return None
        turn_key = OutputCompactionGuard._identity(turn_id, max_length=256)
        intent = None
        reject_reason: str | None = None
        try:
            raw_text = _clean_user_text(user_message)
            if raw_text is None:
                reject_reason = "skipped_ineligible_intent"
            elif _preserve_request(user_message):
                reject_reason = "skipped_preserve_request"
            elif len(raw_text) > MAX_SCANNED_CHARS:
                reject_reason = "skipped_long_prompt"
            elif _effort_scan_reason(raw_text) is not None:
                reject_reason = "skipped_ineligible_intent"
            else:
                redacted, reason = redact_for_jev(raw_text)
                if redacted is None or reason is not None:
                    reject_reason = "skipped_ineligible_intent"
                else:
                    text = " ".join(redacted.split())
                    # Do not authorize omissions when a long prompt would lose trailing requirements.
                    if not text:
                        reject_reason = "skipped_ineligible_intent"
                    elif len(text) > MAX_INTENT_CHARS:
                        reject_reason = "skipped_long_prompt"
                    else:
                        intent = (text, hashlib.sha256(text.encode("utf-8")).hexdigest()[:16])
        except Exception:  # an unreadable turn is simply ineligible
            intent = None
            reject_reason = "skipped_ineligible_intent"
        with self._lock:
            if self._scope_retired_locked(scope, session_scope):
                return None
            self._intents[scope] = intent
            self._intents.move_to_end(scope)
            while len(self._intents) > 128:
                self._intents.popitem(last=False)
            self._intent_reasons[scope] = reject_reason
            self._intent_reasons.move_to_end(scope)
            while len(self._intent_reasons) > 128:
                self._intent_reasons.popitem(last=False)
            if turn_key:
                existing = self._projected.get(session_scope)
                if existing is not None and existing[0] != turn_key:
                    _, current_hashes, _ = existing
                    if current_hashes:
                        self._projected[session_scope] = (turn_key, {}, current_hashes)
                        self._projected.move_to_end(session_scope)
                    else:
                        self._projected.pop(session_scope, None)
            remaining = self._eligible_turns.get(session_scope, 0)
            prewarm = intent is not None and remaining > 0
            if prewarm:
                self._eligible_turns[session_scope] = remaining - 1
        if prewarm:
            self._prewarm(scope, intent)
        return None

    def _prewarm(self, scope: tuple[str, ...], intent: tuple[str, str]) -> None:
        """Start one decision for every schema while the model is still thinking."""
        try:
            if self.enabled():
                self._submit(scope, intent, PREWARM)
        except Exception:  # pre-warming is only an optimization
            pass

    def _record_failed_decision(self, key: tuple[tuple[str, ...], str, str], *, gen: int | None = None) -> None:
        with self._lock:
            if self._scope_retired_locked(key[0]):
                return
            if gen is not None and self._decision_gen.get(key) != gen:
                return
            self._failed_decisions[key] = None
            self._failed_decisions.move_to_end(key)
            while len(self._failed_decisions) > 128:
                self._failed_decisions.popitem(last=False)

    def _warn_worker_error(self, exc: BaseException) -> None:
        now = time.monotonic()
        should_warn = False
        with self._lock:
            if self._last_error_warn_at == 0.0 or now - self._last_error_warn_at >= _WORKER_WARN_INTERVAL_SECONDS:
                self._last_error_warn_at = now
                should_warn = True
        if should_warn:
            logger.warning(
                "predictive field projection background decision failed (%s)",
                type(exc).__name__,
            )

    def _submit(self, scope: tuple[str, ...], intent: tuple[str, str], version: str) -> None:
        """Submit one Jev decision per (scope, intent, schema) unless one is pending or fresh."""
        key = (scope, intent[1], version)
        with self._lock:
            if self._scope_retired_locked(scope):
                return
            if self.service.active(key) or self.service.active((scope, intent[1], PREWARM)):
                return
            self._failed_decisions.pop(key, None)
            self._next_decision_gen += 1
            gen = self._next_decision_gen
            self._decision_gen[key] = gen
            self._decision_gen.move_to_end(key)
            while len(self._decision_gen) > 256:
                self._decision_gen.popitem(last=False)
            state = {"intent": intent[0], "schema_version": version, "field_groups": _field_groups(version)}
            self.service.submit(
                key,
                functools.partial(self._run_decision, key, gen, state, version),
                metadata={"schema": version, "intent_hash": intent[1], "gen": gen},
            )

    def _intent(self, scope: tuple[str, ...] | None) -> tuple[str, str] | None:
        if scope is None:
            return None
        with self._lock:
            return self._intents.get(scope)

    def _intent_reason(self, scope: tuple[str, ...] | None) -> str | None:
        if scope is None:
            return None
        with self._lock:
            return self._intent_reasons.get(scope)

    def on_tool_start(self, tool_name: Any = "", args: Any = None, session_id: Any = "",
                      task_id: Any = None, turn_id: Any = None, tool_call_id: Any = None, **_: Any) -> None:
        try:
            if not self.enabled() or not isinstance(tool_call_id, str) or not 0 < len(tool_call_id) <= 256:
                return None
            version = schema_for_tool(tool_name)
            scope = self._scope(session_id, task_id)
            session_scope = self._session_scope(session_id, task_id)
            if version is None or scope is None or session_scope is None:
                return None
            intent = self._intent(scope)
            turn_key = OutputCompactionGuard._identity(turn_id, max_length=256) or ""
            with self._lock:
                if self._scope_retired_locked(scope, session_scope):
                    return None
                self._eligible_turns[session_scope] = PREWARM_TURNS
                self._eligible_turns.move_to_end(session_scope)
                while len(self._eligible_turns) > 128:
                    self._eligible_turns.popitem(last=False)
                if intent is not None:
                    self._calls[(*scope, turn_key, tool_call_id)] = (intent[1], version, _call_hash(tool_name, args))
                    self._calls.move_to_end((*scope, turn_key, tool_call_id))
                    while len(self._calls) > MAX_TRACKED_CALLS:
                        self._calls.popitem(last=False)
                self._counts["eligible_calls"] += 1
            if intent is not None:
                # Warm all schemas in one Jev call so follow-up tools on the same turn
                # (for example web_search followed by web_extract) hit at zero extra latency.
                self._submit(scope, intent, PREWARM)
        except Exception:  # an observer must never affect the tool
            pass
        return None

    def _run_decision(
        self,
        key: tuple[tuple[str, ...], str, str],
        gen: int,
        state: dict[str, Any],
        version: str,
    ) -> list[str] | dict[str, list[str]]:
        with self._lock:
            if self._scope_retired_locked(key[0]):
                return {} if version == PREWARM else []
        try:
            return self._decide(state, version)
        except Exception:
            self._record_failed_decision(key, gen=gen)
            raise

    def _decide(self, state: dict[str, Any], version: str) -> list[str] | dict[str, list[str]]:
        if not self.enabled():
            return {} if version == PREWARM else []
        client: Any = None
        try:
            client = self.client_factory()
            if not self.enabled():
                return {} if version == PREWARM else []
            self._count("jev_calls")
            with request_budget_scope(client, max_requests=1, deadline_seconds=self.deadline_seconds):
                response = client.decide(state, QUESTIONS[version], public_or_sanitized_data_ack=True)
        except Exception as exc:
            self._count("jev_errors")
            self._warn_worker_error(exc)
            raise
        finally:
            if client is not None:
                client.close()
        answers = response.get("answers")
        if version != PREWARM:
            return parse_policy(answers, version, self.omit_threshold)
        answers = answers if isinstance(answers, dict) else {}
        return {
            v: parse_policy({gid: answers.get(_PREFIXES[v] + gid) for gid in SCHEMAS[v][2]}, v, self.omit_threshold)
            for v in SCHEMAS
        }

    def _policy_with_status(
        self, scope: tuple[str, ...], intent_hash: str, version: str
    ) -> tuple[list[str] | None, str]:
        """Return ``(policy, status)`` where status is ``ready``, ``miss_error``, or ``miss_not_ready``."""
        peek_status = getattr(self.service, "peek_ready_or_status", None)
        saw_error = False
        for key, is_prewarm in (
            ((scope, intent_hash, version), False),
            ((scope, intent_hash, PREWARM), True),
        ):
            if callable(peek_status):
                status, value, meta = peek_status(key)
            else:
                ready = self.service.peek_ready(key)
                status, value, meta = (
                    ("ready", ready[0], ready[1]) if ready is not None else ("absent", None, None)
                )
            if status == "ready":
                if is_prewarm and isinstance(value, dict):
                    policy = value.get(version)
                else:
                    policy = value
                if isinstance(policy, list):
                    return policy, "ready"
            elif status == "error":
                saw_error = True
                gen = meta.get("gen") if isinstance(meta, dict) and type(meta.get("gen")) is int else None
                self._record_failed_decision(key, gen=gen)
        if saw_error:
            return None, "miss_error"
        with self._lock:
            if (
                (scope, intent_hash, version) in self._failed_decisions
                or (scope, intent_hash, PREWARM) in self._failed_decisions
            ):
                return None, "miss_error"
        return None, "miss_not_ready"

    def _policy(self, scope: tuple[str, ...], intent_hash: str, version: str) -> list[str] | None:
        """A finished memoized decision for this schema, without waiting or consuming it."""
        policy, _ = self._policy_with_status(scope, intent_hash, version)
        return policy

    def _seen(self, scope: tuple[str, ...], turn_key: str, call_hash: str, *, record: bool = False) -> bool:
        """Whether this exact call was projected this turn or the turn before; optionally record it."""
        with self._lock:
            if self._scope_retired_locked(scope):
                return False
            existing = self._projected.get(scope)
            if existing is None:
                turn, current, previous = turn_key, {}, {}
                aged = False
            else:
                turn, current, previous = existing
                aged = turn != turn_key
                if aged:
                    turn, current, previous = turn_key, {}, current
            seen = call_hash in current or call_hash in previous
            if record:
                current[call_hash] = None
                while len(current) > MAX_REPEAT_KEYS:
                    del current[next(iter(current))]
            if record or aged:
                if current or previous:
                    self._projected[scope] = (turn, current, previous)
                    self._projected.move_to_end(scope)
                    while len(self._projected) > 128:
                        self._projected.popitem(last=False)
                else:
                    self._projected.pop(scope, None)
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
        except Exception:  # fail open to the stock result
            return None

    def _record_event(
        self,
        *,
        tool_name: Any,
        schema_version: str,
        outcome: str,
        raw_bytes: int,
        saved_bytes: int = 0,
        omitted_groups: Iterable[str] = (),
        session_id: Any = None,
        turn_id: Any = None,
    ) -> None:
        try:
            base = (self.data_dir or receipt_state._plugin_data_dir)()
            if base is None:
                return
            record = build_projection_record(
                tool_name=tool_name,
                schema_version=schema_version,
                outcome=outcome,
                raw_bytes=raw_bytes,
                saved_bytes=saved_bytes,
                omitted_groups=omitted_groups,
                session_id=session_id,
                turn_id=turn_id,
            )
            append_projection_record(record, data_dir=base)
        except Exception:  # telemetry must never affect tool results
            pass

    def _transform(
        self, tool_name, args, result, session_id, task_id, turn_id, tool_call_id, status, error_type, error,
        error_message, ok,
    ) -> str | None:
        if not self.enabled() or error_type or error or error_message or ok is False or not isinstance(result, str):
            return None
        if status is not None and (not isinstance(status, str) or status.lower() not in _OK_STATUSES):
            return None
        tool_schema = schema_for_tool(tool_name)
        if tool_schema is None:
            return None
        scope = self._scope(session_id, task_id)
        session_scope = self._session_scope(session_id, task_id)
        if scope is None or session_scope is None or not isinstance(tool_call_id, str):
            return None
        size = len(result.encode("utf-8"))
        turn_key = OutputCompactionGuard._identity(turn_id, max_length=256) or ""
        with self._lock:
            if self._scope_retired_locked(scope, session_scope):
                return None
            call = self._calls.pop((*scope, turn_key, tool_call_id), None)
        if size < self.min_bytes:
            self._count("skipped_small")
            self._record_event(
                tool_name=tool_name, schema_version=tool_schema, outcome="skipped_small",
                raw_bytes=size, session_id=session_id, turn_id=turn_id,
            )
            return None
        if size > MAX_RESULT_BYTES:
            self._record_event(
                tool_name=tool_name, schema_version=tool_schema, outcome="skipped_unmatched_shape",
                raw_bytes=size, session_id=session_id, turn_id=turn_id,
            )
            return None
        intent = self._intent(scope)
        if intent is None:
            reason = self._intent_reason(scope) or "skipped_ineligible_intent"
            if reason == "skipped_long_prompt":
                self._count("skipped_long_prompt")
            self._record_event(
                tool_name=tool_name, schema_version=tool_schema, outcome=reason,
                raw_bytes=size, session_id=session_id, turn_id=turn_id,
            )
            return None
        if call is None:
            return None
        intent_hash, version, call_hash = call
        if isinstance(args, Mapping):
            call_hash = _call_hash(tool_name, args)
        if intent_hash != intent[1] or version not in SCHEMAS:
            return None
        # The same call again after a projection asks for what was left out: return it whole.
        if self._seen(session_scope, turn_key, call_hash):
            self._count("repeat_bypass")
            self._record_event(
                tool_name=tool_name, schema_version=version, outcome="repeat_bypass",
                raw_bytes=size, session_id=session_id, turn_id=turn_id,
            )
            return None
        policy, policy_status = self._policy_with_status(scope, intent_hash, version)
        if policy is None:
            self._count("misses")
            self._record_event(
                tool_name=tool_name, schema_version=version, outcome=policy_status,
                raw_bytes=size, session_id=session_id, turn_id=turn_id,
            )
            return None
        prefix, inner_result, suffix = _unwrap_tool_envelope(result)
        try:
            data = json.loads(inner_result, object_pairs_hook=_unique_object)
        except (ValueError, TypeError, RecursionError):
            self._record_event(
                tool_name=tool_name, schema_version=version, outcome="skipped_unmatched_shape",
                raw_bytes=size, session_id=session_id, turn_id=turn_id,
            )
            return None
        if _has_error_envelope(data):
            return None
        outcome = detect_outcome(data)
        if outcome == "warning":
            return None
        match = _records(data, version)
        if match is not None and isinstance(match[0], tuple):
            inner = data.get(match[0][0])
            if _has_error_envelope(inner):
                return None
            inner_outcome = detect_outcome(inner)
            if inner_outcome == "warning":
                return None
            if inner_outcome == "partial" and outcome == "complete":
                outcome = "partial"
        omitted = sorted(set(policy) & set(SCHEMAS[version][2]))
        if match is not None and match[0] is None:
            omitted = [gid for gid in omitted if gid in _ROOT_ARRAY_GROUPS]
        if match is None:
            self._record_event(
                tool_name=tool_name, schema_version=version, outcome="skipped_unmatched_shape",
                raw_bytes=size, session_id=session_id, turn_id=turn_id,
            )
            return None
        if not omitted:
            self._count("policy_retain")
            self._record_event(
                tool_name=tool_name, schema_version=version, outcome="policy_retain",
                raw_bytes=size, session_id=session_id, turn_id=turn_id,
            )
            return None
        container, records = match
        if "tail_snippets" in omitted and "snippets_and_content" in omitted:
            omitted = [gid for gid in omitted if gid != "tail_snippets"]
        projected_records, omitted = _project_records(
            records,
            version,
            omitted,
            extended_doc_chrome=bool(self._extended_doc_chrome()),
        )
        if not omitted:
            self._count("policy_retain")
            self._record_event(
                tool_name=tool_name, schema_version=version, outcome="policy_retain",
                raw_bytes=size, session_id=session_id, turn_id=turn_id,
            )
            return None
        with self._lock:
            if self._scope_retired_locked(scope, session_scope):
                return None
        artifact_id = secrets.token_hex(12)
        archive_path = self._prepare_archive_path(artifact_id)
        if archive_path is None:
            self._record_event(
                tool_name=tool_name, schema_version=version, outcome="archive_failed",
                raw_bytes=size, session_id=session_id, turn_id=turn_id,
            )
            return None
        try:
            if container is None:
                # Preserve root JSON array shape without wrapping or injecting synthetic elements.
                body_text = json.dumps(projected_records, ensure_ascii=False, allow_nan=False)
                text = f"{prefix}{body_text}{suffix}"
                saved_bytes = size - len(text.encode("utf-8"))
            else:
                if container == "":
                    projected = dict(projected_records[0])
                elif isinstance(container, tuple):
                    outer, key = container
                    if key == "":
                        projected = {**data, outer: projected_records[0]}
                    else:
                        projected = {**data, outer: {**data[outer], key: projected_records}}
                else:
                    projected = {**data, container: projected_records}
                note = {
                    "schema": version, "outcome": outcome, "omitted_groups": omitted,
                    "artifact_id": artifact_id, "archive_path": str(archive_path), "saved_bytes": 0,
                }
                projected[ANNOTATION] = note
                for _ in range(3):
                    body_text = json.dumps(projected, ensure_ascii=False, allow_nan=False)
                    text = f"{prefix}{body_text}{suffix}"
                    saved_bytes = size - len(text.encode("utf-8"))
                    if note["saved_bytes"] == saved_bytes:
                        break
                    note["saved_bytes"] = saved_bytes
                else:
                    body_text = json.dumps(projected, ensure_ascii=False, allow_nan=False)
                    text = f"{prefix}{body_text}{suffix}"
                    saved_bytes = size - len(text.encode("utf-8"))
        except Exception:  # fail open without touching the archive directory
            return None
        if saved_bytes < MIN_SAVED_BYTES:
            self._count("skipped_low_savings")
            self._record_event(
                tool_name=tool_name, schema_version=version, outcome="skipped_low_savings",
                raw_bytes=size, session_id=session_id, turn_id=turn_id,
            )
            return None
        with self._lock:
            if self._scope_retired_locked(scope, session_scope):
                return None
        if not self._archive(archive_path, result):
            self._record_event(
                tool_name=tool_name, schema_version=version, outcome="archive_failed",
                raw_bytes=size, session_id=session_id, turn_id=turn_id,
            )
            return None
        self._seen(session_scope, turn_key, call_hash, record=True)
        with self._lock:
            if self._scope_retired_locked(scope, session_scope):
                return None
            self._counts["hits"] += 1
            self._counts["saved_bytes"] += saved_bytes
            self._counts["archives_written"] += 1
        self._record_event(
            tool_name=tool_name, schema_version=version, outcome="projected",
            raw_bytes=size, saved_bytes=saved_bytes, omitted_groups=omitted,
            session_id=session_id, turn_id=turn_id,
        )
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
            except Exception:  # never project without a valid archive target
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
            except Exception:  # never project without an archived original
                if created is not None:
                    try:
                        os.unlink(created)
                    except OSError:
                        pass
                return False


# ---------------------------------------------------------------------------
# Bounded, privacy-safe projection history (O(1) append-only JSONL)
# ---------------------------------------------------------------------------


def _safe_tool_name(value: Any) -> str:
    if isinstance(value, str) and _SAFE_TOOL_NAME_RE.fullmatch(value):
        return value
    return "unknown"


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


def projection_history_path(data_dir: Path | str | None = None) -> Path | None:
    """Return the path to ``projection-history.jsonl``, or None when storage is unavailable."""
    base = Path(data_dir) if data_dir is not None else receipt_state._plugin_data_dir()
    if base is None:
        return None
    try:
        return base.expanduser() / PROJECTION_HISTORY_FILENAME
    except OSError:
        return None


def build_projection_record(
    *,
    tool_name: Any,
    schema_version: Any,
    outcome: Any,
    raw_bytes: int,
    saved_bytes: int = 0,
    omitted_groups: Iterable[str] = (),
    session_id: Any = None,
    turn_id: Any = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build a closed-set, privacy-safe projection observation record."""
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    safe_outcome = outcome if isinstance(outcome, str) and outcome in PROJECTION_OUTCOMES else "skipped_unmatched_shape"
    safe_schema = schema_version if isinstance(schema_version, str) and schema_version in SCHEMAS else "search_results_v1"
    safe_raw = int(raw_bytes) if type(raw_bytes) is int and raw_bytes >= 0 else 0
    safe_saved = (
        int(saved_bytes)
        if safe_outcome == "projected" and type(saved_bytes) is int and 0 <= saved_bytes <= safe_raw
        else 0
    )
    safe_groups = (
        sorted({str(g) for g in omitted_groups if isinstance(g, str) and g in _ALL_GROUP_IDS})
        if safe_outcome == "projected"
        else []
    )
    return {
        "schema": PROJECTION_HISTORY_SCHEMA,
        "recorded_at": receipt_history.format_timestamp(moment),
        "session_id": receipt_history.sanitize_session_id(session_id),
        "turn_id": receipt_history.sanitize_turn_id(turn_id),
        "tool_name": _safe_tool_name(tool_name),
        "schema_version": safe_schema,
        "outcome": safe_outcome,
        "raw_bytes": safe_raw,
        "saved_bytes": safe_saved,
        "omitted_groups": safe_groups,
    }


def validate_projection_record(record: Any) -> bool:
    """Return True only when ``record`` conforms strictly to the closed projection schema."""
    if not isinstance(record, dict) or set(record) != _PROJECTION_RECORD_FIELDS:
        return False
    if type(record.get("schema")) is not int or record["schema"] != PROJECTION_HISTORY_SCHEMA:
        return False
    if receipt_history.parse_timestamp(record.get("recorded_at")) is None:
        return False
    session_value = record.get("session_id")
    if session_value is not None and receipt_history.sanitize_session_id(session_value) != session_value:
        return False
    turn_value = record.get("turn_id")
    if turn_value is not None and receipt_history.sanitize_turn_id(turn_value) != turn_value:
        return False
    tool_value = record.get("tool_name")
    if type(tool_value) is not str or not _SAFE_TOOL_NAME_RE.fullmatch(tool_value):
        return False
    schema_version = record.get("schema_version")
    if type(schema_version) is not str or schema_version not in SCHEMAS:
        return False
    outcome = record.get("outcome")
    if type(outcome) is not str or outcome not in PROJECTION_OUTCOMES:
        return False
    raw_bytes = record.get("raw_bytes")
    saved_bytes = record.get("saved_bytes")
    if type(raw_bytes) is not int or raw_bytes < 0 or type(saved_bytes) is not int or saved_bytes < 0:
        return False
    if outcome != "projected" and saved_bytes != 0:
        return False
    if saved_bytes > raw_bytes:
        return False
    groups = record.get("omitted_groups")
    if (
        not isinstance(groups, list)
        or len(groups) > len(_ALL_GROUP_IDS)
        or any(type(g) is not str or g not in _ALL_GROUP_IDS for g in groups)
        or len(set(groups)) != len(groups)
    ):
        return False
    if outcome != "projected" and groups:
        return False
    return True


def append_projection_record(
    record: Mapping[str, Any],
    *,
    data_dir: Path | str | None = None,
    max_records: int = PROJECTION_HISTORY_MAX_RECORDS,
    max_bytes: int = PROJECTION_HISTORY_MAX_BYTES,
    slack_records: int = PROJECTION_HISTORY_COMPACT_SLACK_RECORDS,
) -> bool:
    """Append one closed-set projection record to ``projection-history.jsonl``; never raises."""
    try:
        global _LAST_PROJECTION_LINE_COUNT
        plain = dict(record) if isinstance(record, Mapping) else None
        if not validate_projection_record(plain):
            return False
        base = Path(data_dir) if data_dir is not None else receipt_state._plugin_data_dir()
        if base is None:
            return False
        directory = receipt_state._ensure_private_dir(base.expanduser())
        if not _is_safe_directory(directory):
            return False
        path = directory / PROJECTION_HISTORY_FILENAME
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
        with receipt_history._HistoryLock(directory / PROJECTION_HISTORY_LOCK) as locked:
            if not locked:
                return False
            try:
                before = path.lstat()
            except FileNotFoundError:
                before = None
            if before is not None and not _is_safe_regular_file(before):
                return False
            key = str(path)
            cached = _LAST_PROJECTION_LINE_COUNT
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
                        _LAST_PROJECTION_LINE_COUNT = (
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
                if validate_projection_record(parsed):
                    valid_lines.append(
                        json.dumps(parsed, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
                    )
            valid_lines.append(encoded)
            compact_bytes = max(len(encoded) + 1, max_bytes - max_bytes // 8)
            trimmed = receipt_history._trim(valid_lines, max_records, compact_bytes)
            ok = receipt_history._write_lines(path, trimmed)
            if ok:
                after = path.lstat()
                _LAST_PROJECTION_LINE_COUNT = (
                    key, after.st_dev, after.st_ino, after.st_size, len(trimmed),
                )
            return ok
    except Exception:  # history is diagnostic; never break a turn
        return False


def read_projection_history(
    *,
    data_dir: Path | str | None = None,
    session_id: str | None = None,
    since: timedelta | None = None,
    now: datetime | None = None,
    max_bytes: int = PROJECTION_HISTORY_MAX_BYTES,
) -> list[dict[str, Any]]:
    """Read and validate retained projection records, newest-last."""
    path = projection_history_path(data_dir)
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
    session_filter = None
    if session_id is not None:
        session_filter = receipt_history.sanitize_session_id(session_id)
        if session_filter is None:
            return []
    records: list[dict[str, Any]] = []
    for line in receipt_history._read_lines(path, max_bytes):
        try:
            parsed = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not validate_projection_record(parsed):
            continue
        if session_filter is not None and parsed.get("session_id") != session_filter:
            continue
        if cutoff is not None:
            stamp = receipt_history.parse_timestamp(parsed.get("recorded_at"))
            if stamp is None or stamp < cutoff:
                continue
        records.append(parsed)
    return records


def projection_stats(
    *,
    since: timedelta | None = None,
    session_id: str | None = None,
    data_dir: Path | str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Summarize retained field-projection outcomes over the requested window."""
    records = read_projection_history(data_dir=data_dir, session_id=session_id, since=since, now=now)
    by_outcome = Counter(str(item["outcome"]) for item in records)
    by_schema = Counter(str(item["schema_version"]) for item in records)
    by_tool = Counter(str(item["tool_name"]) for item in records)
    projected = by_outcome.get("projected", 0)
    raw_bytes_total = sum(int(item["raw_bytes"]) for item in records)
    saved_bytes_total = sum(int(item["saved_bytes"]) for item in records)
    projected_raw_bytes = sum(int(item["raw_bytes"]) for item in records if item["outcome"] == "projected")
    stamps = sorted(str(item["recorded_at"]) for item in records)
    sessions = {item.get("session_id") for item in records if item.get("session_id")}
    return {
        "records": len(records),
        "sessions": len(sessions),
        "projected": projected,
        "projection_rate": round(projected / len(records), 4) if records else None,
        "raw_bytes_total": raw_bytes_total,
        "projected_raw_bytes": projected_raw_bytes,
        "saved_bytes_total": saved_bytes_total,
        "by_outcome": dict(sorted(by_outcome.items())),
        "by_schema": dict(sorted(by_schema.items())),
        "by_tool": dict(sorted(by_tool.items())),
        "first_recorded_at": stamps[0] if stamps else None,
        "last_recorded_at": stamps[-1] if stamps else None,
    }
