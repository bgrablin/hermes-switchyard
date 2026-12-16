"""Opt-in off-path skill facet fingerprints and post-turn predictive skill staging.

After a turn finishes (``post_llm_call``), one background Jev call predicts which
skill the next turn will need from a redacted turn summary of at most 500
characters, at most 8 workspace signals (``tool:<name>`` and ``ext:.<suffix>``
only), and at most 24 locally shortlisted skills. On the next turn,
:meth:`PredictiveSkillStager.resolve_for_turn` reads that staged result locally:

- ``zero_rtt``: a confident staged skill that the new message still matches is
  preloaded without a blocking Jev call;
- ``shortlist``: routing runs over at most 8 staged candidates instead of the
  full catalog;
- ``fallback``: a pivot, light turn, or missing stage keeps stock routing.

Skill facet fingerprints (16 Noul probabilities per skill) are computed in the
background too, at most 2 skills per call and 1 call per turn, and stored in a
private bounded cache keyed by ``sha256(name + "\\n" + description)``. Skill
text that fails the local scan or the Hermes redactor never leaves the host. A
failed, late, or missing decision always reads as "no stage".
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import math
import os
import re
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from . import receipt_state
from .async_decisions import AsyncDecisionService
from .automatic import (
    _catalog_scan_reason,
    _coerce_bounded_text,
    _local_scan_reason,
    _rank_candidates,
    _tokens,
    routing_candidate_pool,
)
from .client import request_budget_scope
from .egress import EGRESS_AUTHORITY_HOST_ENVELOPE
from .egress_redaction import redact_for_jev
from .reasoning_effort_adapter import _effort_scan_reason
from .session_disposal import DeletedSessions
from .trivial_turn import hosted_skill_bypass_reason

FACETS: tuple[tuple[str, str, frozenset[str]], ...] = (
    ("code", "Writing, editing, refactoring, or debugging source code", frozenset({"code", "function", "refactor", "bug", "debug", "python", "javascript", "typescript", "ext:.py", "ext:.js", "ext:.ts", "ext:.go", "ext:.rs"})),
    ("testing", "Running or writing tests, linters, and CI checks", frozenset({"test", "tests", "pytest", "unittest", "lint", "ci", "coverage"})),
    ("infra", "Containers, deployment, servers, and infrastructure", frozenset({"docker", "deploy", "kubernetes", "server", "container", "terraform", "ext:.yml", "ext:.yaml", "ext:.tf"})),
    ("data", "Databases, SQL, spreadsheets, and data processing", frozenset({"sql", "database", "query", "csv", "table", "data", "ext:.sql", "ext:.csv"})),
    ("web", "Web pages, browsers, HTTP APIs, and scraping", frozenset({"web", "browser", "http", "api", "url", "page", "tool:browser", "ext:.html", "ext:.css"})),
    ("docs", "Writing documents, reports, notes, and prose", frozenset({"doc", "docs", "document", "readme", "write", "report", "notes", "ext:.md"})),
    ("vcs", "Version control, commits, branches, and pull requests", frozenset({"git", "commit", "branch", "pr", "merge", "rebase", "github"})),
    ("security", "Security review, authentication, and access control", frozenset({"security", "auth", "vulnerability", "permission", "audit"})),
    ("media", "Images, diagrams, audio, video, and visual design", frozenset({"image", "diagram", "video", "audio", "design", "svg", "png"})),
    ("research", "Searching sources, reading papers, and investigating questions", frozenset({"research", "search", "find", "investigate", "paper", "compare"})),
    ("system", "Local shell, files, processes, and operating system tasks", frozenset({"shell", "terminal", "file", "files", "process", "tool:terminal", "ext:.sh"})),
    ("comms", "Email, chat, calendar, and messaging", frozenset({"email", "mail", "slack", "calendar", "message", "chat"})),
    ("planning", "Planning, task tracking, and project management", frozenset({"plan", "task", "todo", "roadmap", "kanban", "issue"})),
    ("ai", "Language models, prompts, agents, and machine learning", frozenset({"model", "llm", "prompt", "agent", "training", "ml"})),
    ("business", "Finance, sales, legal, and business operations", frozenset({"invoice", "finance", "budget", "contract", "sales"})),
    ("config", "Configuring tools, plugins, settings, and environments", frozenset({"config", "configure", "settings", "plugin", "setup", "install", "ext:.toml", "ext:.json"})),
)
FACET_IDS = tuple(facet[0] for facet in FACETS)

FACET_CACHE_FILE = "skill-facets.json"
MAX_FACET_ENTRIES = 1_024
FINGERPRINT_BATCH = 4
DEADLINE_SECONDS = 4.0
STAGE_TTL_SECONDS = 600.0
MAX_SUMMARY_CHARS = 500
MAX_SCANNED_CHARS = 16_000
MAX_SIGNALS = 8
MAX_SESSIONS = 64
MAX_STAGE_CANDIDATES = 24
MAX_CHOICE_OPTIONS = 8
MAX_SHORTLIST_SCORES = 6
MAX_SHORTLIST = 8
MAX_DOMAIN_TOKENS = 32
MAX_SKILL_DESCRIPTION_CHARS = 240
ZERO_RTT_MIN_FIT = 0.80
ZERO_RTT_MIN_SHARED_TOKENS = 2
# On large real-world catalogs (250+ skills), require a clear outside lead
# over an in-shortlist lexical match before discarding a valid staged shortlist.
# Scores from automatic._rank_candidates are in [0.0, 1.0], typically ~0.05-0.08
# for a single overlapping token and ~0.11+ for two overlapping tokens.
PIVOT_MIN_RATIO = 1.25
PIVOT_MIN_MARGIN = 0.02
MAX_HYBRID_SHORTLIST = 24
HARD_PIVOT_MIN_RATIO = 4.0
HARD_PIVOT_MIN_MARGIN = 0.50
HYBRID_OUTSIDE_CUTOFF_MARGIN = 0.03
HYBRID_OUTSIDE_TAIL_RATIO = 0.50
DOMAIN_MIN_SCORE = 0.5
NONE_CHOICE = "abstain_none"
_COUNTERS = ("fingerprint_jobs", "stage_jobs", "jev_errors", "zero_rtt_hits", "shortlist_hits", "pivot_fallbacks")
_TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
_SAFE_EXTENSIONS = frozenset({
    "py", "js", "ts", "tsx", "jsx", "go", "rs", "java", "rb", "c", "h", "cpp", "cs", "swift", "kt",
    "sh", "md", "rst", "txt", "yml", "yaml", "json", "toml", "ini", "sql", "csv", "html", "css",
    "ipynb", "tf", "svg", "png", "pdf",
})
_PATH_ARG_KEYS = ("path", "file_path", "filename", "file", "target_file")
_FILE_LOCK = threading.Lock()


def facet_key(name: str, description: str) -> str:
    return hashlib.sha256(f"{name}\n{description}".encode("utf-8")).hexdigest()


def _unit(value: Any) -> float | None:
    if type(value) in (int, float) and math.isfinite(value) and 0.0 <= value <= 1.0:
        return float(value)
    return None


def _noul(answers: Mapping[str, Any], name: str) -> float | None:
    answer = answers.get(name)
    return _unit(answer.get("noul")) if isinstance(answer, Mapping) else None


def _public_text(text: str) -> bool:
    """True only when ``text`` passes every local scan and the redactor leaves it unchanged."""
    if _catalog_scan_reason(text, text) is not None or _effort_scan_reason(text) is not None:
        return False
    redacted, reason = redact_for_jev(text)
    return redacted is not None and reason is None and redacted == text


def safe_skill(candidate: Any) -> tuple[str, str] | None:
    """Return a ``(name, bounded description)`` that may cross the boundary, or None."""
    if not isinstance(candidate, Mapping):
        return None
    name, description = candidate.get("name"), candidate.get("description", "")
    if not isinstance(name, str) or not name or len(name) > 128 or not isinstance(description, str):
        return None
    description = " ".join(description.split())[:MAX_SKILL_DESCRIPTION_CHARS]
    try:
        if not _public_text(name) or (description and not _public_text(description)):
            return None
    except Exception:  # any scan failure keeps the skill local
        return None
    return name, description


def _cosine(left: tuple[float, ...], right: tuple[float, ...]) -> float:
    dot = sum(a * b for a, b in zip(left, right))
    norm = math.sqrt(sum(a * a for a in left)) * math.sqrt(sum(b * b for b in right))
    return dot / norm if norm else 0.0


class SkillFacetCache:
    """Bounded LRU of per-skill facet vectors persisted to a private JSON file."""

    def __init__(self, data_dir: Callable[[], Any] | None = None) -> None:
        self._data_dir = data_dir or receipt_state._plugin_data_dir
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._loaded = False

    def _path(self) -> Path | None:
        base = self._data_dir()
        if base is None:
            return None
        directory = receipt_state._ensure_private_dir(Path(base))
        return None if directory.is_symlink() else directory / FACET_CACHE_FILE

    def _load_locked(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            path = self._path()
            if path is None or path.is_symlink() or not path.is_file():
                return
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # an unreadable cache starts empty
            return
        for key, entry in (raw.get("entries", {}) if isinstance(raw, dict) else {}).items():
            vector = entry.get("facets") if isinstance(entry, dict) else None
            name = entry.get("name") if isinstance(entry, dict) else None
            if (
                isinstance(key, str) and len(key) == 64 and isinstance(name, str)
                and isinstance(vector, list) and len(vector) == len(FACETS)
                and all(_unit(value) is not None for value in vector)
            ):
                self._entries[key] = {"name": name, "facets": [float(value) for value in vector]}
        while len(self._entries) > MAX_FACET_ENTRIES:
            self._entries.popitem(last=False)

    def _persist_locked(self) -> bool:
        with _FILE_LOCK:
            temporary: Path | None = None
            try:
                path = self._path()
                if path is None or path.is_symlink():
                    return False
                temporary = path.with_name(f".{FACET_CACHE_FILE}.{secrets.token_hex(6)}.tmp")
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(temporary, flags, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                    if os.name == "nt":
                        from . import _win_acl

                        _win_acl.set_private_dacl(temporary)
                    else:
                        os.fchmod(handle.fileno(), 0o600)
                    json.dump({"version": 1, "entries": dict(self._entries)}, handle, sort_keys=True)
                    handle.write("\n")
                os.replace(temporary, path)
                temporary = None
                return True
            except Exception:  # the cache is an optimization only
                return False
            finally:
                if temporary is not None:
                    with contextlib.suppress(OSError):
                        os.unlink(temporary)

    def get(self, name: str, description: str) -> tuple[float, ...] | None:
        key = facet_key(name, description)
        with self._lock:
            self._load_locked()
            entry = self._entries.get(key)
            if entry is None:
                return None
            self._entries.move_to_end(key)
            return tuple(entry["facets"])

    def put(self, name: str, description: str, vector: list[float]) -> None:
        with self._lock:
            self._load_locked()
            self._entries[facet_key(name, description)] = {"name": name, "facets": list(vector)}
            while len(self._entries) > MAX_FACET_ENTRIES:
                self._entries.popitem(last=False)
            self._persist_locked()

    def invalidate(self, name: str) -> int:
        with self._lock:
            self._load_locked()
            stale = [key for key, entry in self._entries.items() if entry["name"] == name]
            for key in stale:
                del self._entries[key]
            if stale:
                self._persist_locked()
            return len(stale)

    def cached_count(self) -> int:
        """Entries already in memory; never touches disk (safe for status at register time)."""
        with self._lock:
            return len(self._entries)

    def __len__(self) -> int:
        with self._lock:
            self._load_locked()
            return len(self._entries)


class PredictiveSkillStager:
    """Hook handlers for post-turn staging and the turn-T+1 resolution."""

    def __init__(
        self,
        client_factory: Callable[[], Any],
        *,
        enabled: Callable[[], bool] = lambda: True,
        send_descriptions: bool = True,
        hybrid_shortlist: bool = False,
        service: AsyncDecisionService | None = None,
        cache: SkillFacetCache | None = None,
        clock: Callable[[], float] = time.monotonic,
        deleted_sessions: DeletedSessions | None = None,
    ) -> None:
        self.client_factory = client_factory
        self.enabled = enabled
        self.send_descriptions = bool(send_descriptions)
        self.hybrid_shortlist = hybrid_shortlist is True
        self.service = (
            service if service is not None
            else AsyncDecisionService(max_workers=1, max_pending=4, ttl_seconds=STAGE_TTL_SECONDS)
        )
        self.cache = cache if cache is not None else SkillFacetCache()  # an empty cache is falsy
        self.clock = clock
        self._lock = threading.Lock()
        self._signals: OrderedDict[str, list[str]] = OrderedDict()
        self._stages: OrderedDict[str, dict[str, Any]] = OrderedDict()
        # session -> (turn_id, egress_allowed, seq, egress_authority, host allowed_payload)
        self._turns: OrderedDict[str, tuple[str | None, bool, int, str | None, str | None]] = OrderedDict()
        # A job can outlive its session's bounded entry. Never reuse a turn sequence.
        self._next_turn_seq = 0
        self._turn_seq: OrderedDict[str, int] = OrderedDict()
        self._catalogs: OrderedDict[str, tuple[tuple[str, str], ...]] = OrderedDict()
        self._last_resolutions: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._turn_resolutions: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
        self._retired_sessions = deleted_sessions or DeletedSessions()
        self._fingerprinting: set[str] = set()
        self._invalidation_gen: int = 0
        self._counts = dict.fromkeys(_COUNTERS, 0)

    def dispose_sessions(self, session_ids: frozenset[str]) -> None:
        """Drop per-session staging state and cancel queued staging jobs for deleted sessions."""
        with self._lock:
            self._retired_sessions.update(session_ids)
            for sid in session_ids:
                self._signals.pop(sid, None)
                self._stages.pop(sid, None)
                self._turns.pop(sid, None)
                self._turn_seq.pop(sid, None)
                self._catalogs.pop(sid, None)
                self._last_resolutions.pop(sid, None)
            for key in [k for k in self._turn_resolutions if k[0] in session_ids]:
                self._turn_resolutions.pop(key, None)
        self.service.cancel_where(
            lambda key: isinstance(key, tuple) and len(key) >= 2 and key[0] == "stage" and key[1] in session_ids
        )

    def _record_resolution(
        self,
        session: str | None,
        mode: str,
        reason: str,
        narrowed_count: int = 0,
        *,
        turn_id: Any = None,
        fallback_reason: str | None = None,
    ) -> bool:
        if session is None:
            return False
        entry: dict[str, Any] = {"mode": mode, "reason": reason, "narrowed_count": max(0, int(narrowed_count))}
        if fallback_reason in receipt_state.STAGING_FALLBACK_REASONS:
            entry["fallback_reason"] = fallback_reason
        turn_key = turn_id.strip() if isinstance(turn_id, str) and turn_id.strip() else None
        with self._lock:
            if session in self._retired_sessions:
                return False
            if mode in ("zero_rtt", "shortlist"):
                self._counts[f"{mode}_hits"] += 1
            self._last_resolutions.pop(session, None)
            self._last_resolutions[session] = entry
            while len(self._last_resolutions) > MAX_SESSIONS:
                self._last_resolutions.popitem(last=False)
            if turn_key is not None:
                key = (session, turn_key)
                self._turn_resolutions.pop(key, None)
                self._turn_resolutions[key] = entry
                while len(self._turn_resolutions) > MAX_SESSIONS * 4:
                    self._turn_resolutions.popitem(last=False)
            return True

    def last_resolution(self, session_id: Any, *, turn_id: Any = None) -> dict[str, Any] | None:
        """Return the closed-set staging outcome recorded for ``session_id`` (keyed by ``turn_id`` when given)."""
        session = self._session(session_id)
        if session is None:
            return None
        turn_key = turn_id.strip() if isinstance(turn_id, str) and turn_id.strip() else None
        with self._lock:
            if session in self._retired_sessions:
                return None
            if turn_key is not None:
                entry = self._turn_resolutions.get((session, turn_key))
                if entry is not None:
                    return dict(entry)
            entry = self._last_resolutions.get(session)
            return dict(entry) if entry is not None else None

    def clear_turn(self, session_id: Any, *, drop_stage: bool = False) -> None:
        """Drop the post-turn permit and, when requested, retire existing and pending stages."""
        session = self._session(session_id)
        if session is None:
            return
        with self._lock:
            self._turns.pop(session, None)
            if drop_stage:
                self._turn_seq.pop(session, None)
                self._stages.pop(session, None)

    def _count(self, name: str) -> None:
        with self._lock:
            self._counts[name] += 1

    def _is_enabled(self) -> bool:
        try:
            return self.enabled() is True
        except Exception:  # unreadable settings mean off
            return False

    @staticmethod
    def _session(session_id: Any) -> str | None:
        return session_id if isinstance(session_id, str) and 0 < len(session_id) <= 256 else None

    def status(self) -> dict[str, Any]:
        with self._lock:
            counts = dict(self._counts)
        return {"enabled": self._is_enabled(), "fingerprints_cached": self.cache.cached_count(), **counts}

    def close(self) -> None:
        self.service.shutdown()

    # -- post_tool_call: bounded safe workspace signals ---------------------------------
    @staticmethod
    def safe_signals(tool_name: Any, args: Any) -> list[str]:
        """Return ``tool:<name>`` and allowlisted ``ext:.<suffix>`` signals only."""
        signals: list[str] = []
        if isinstance(tool_name, str) and _TOOL_NAME_RE.match(tool_name):
            signals.append(f"tool:{tool_name}")
        if isinstance(args, Mapping):
            for key in _PATH_ARG_KEYS:
                value = args.get(key)
                if not isinstance(value, str) or len(value) > 4_096:
                    continue
                base = re.split(r"[\\/]", value)[-1]
                suffix = base.rsplit(".", 1)[-1].lower() if "." in base[1:] else ""
                if suffix in _SAFE_EXTENSIONS:
                    signals.append(f"ext:.{suffix}")
        return signals

    def post_tool_call(self, tool_name: Any = None, args: Any = None, session_id: Any = None, **_: Any) -> None:
        try:
            session = self._session(session_id)
            if session is None or not self._is_enabled():
                return None
            new = self.safe_signals(tool_name, args)
            if not new:
                return None
            with self._lock:
                if session in self._retired_sessions:
                    return None
                kept = [item for item in self._signals.pop(session, []) if item not in new]
                self._signals[session] = (kept + new)[-MAX_SIGNALS:]
                while len(self._signals) > MAX_SESSIONS:
                    self._signals.popitem(last=False)
        except Exception:  # an observer never affects the tool
            pass
        return None

    # -- post_llm_call: one background staging job --------------------------------------
    @staticmethod
    def safe_summary(user_message: Any) -> str | None:
        text = _coerce_bounded_text(user_message, MAX_SCANNED_CHARS + 1)
        if not text or len(text) > MAX_SCANNED_CHARS or hosted_skill_bypass_reason(text) is not None:
            return None
        if _local_scan_reason(user_message, text) is not None or _effort_scan_reason(text) is not None:
            return None
        redacted, reason = redact_for_jev(text)
        if redacted is None or reason is not None:
            return None
        return " ".join(redacted.split())[:MAX_SUMMARY_CHARS] or None

    def post_llm_call(
        self, session_id: Any = None, user_message: Any = None, turn_id: Any = None, **_: Any
    ) -> None:
        try:
            session = self._session(session_id)
            if session is None:
                return None
            if not self._is_enabled():
                self.clear_turn(session, drop_stage=True)
                return None
            with self._lock:
                if session in self._retired_sessions:
                    return None
                # Strictly single-use permit so omitted turn_id=None cannot stay sticky across turns.
                noted = self._turns.pop(session, None)
            expected_tid = turn_id if isinstance(turn_id, str) else None
            # Stage only a turn whose own pre_llm_call routing egress was allowed.
            if noted is None or noted[0] != expected_tid or noted[1] is not True:
                return None
            source_seq = noted[2]
            # A host envelope authorizes only its own allowed_payload, never the
            # raw message around it. Summarize that text, or stage nothing.
            if noted[3] == EGRESS_AUTHORITY_HOST_ENVELOPE:
                if not isinstance(noted[4], str) or not noted[4].strip():
                    return None
                source_text: Any = noted[4]
            else:
                source_text = user_message
            summary = self.safe_summary(source_text)
            if summary is None:
                return None
            with self._lock:
                if session in self._retired_sessions:
                    return None
                signals = list(self._signals.get(session, ()))
                catalog = self._catalogs.get(session, ())
            if not catalog:
                return None
            if self.service.submit(
                ("stage", session, source_seq),
                functools.partial(self._stage, session, summary, signals, catalog, source_seq, expected_tid),
            ):
                with self._lock:
                    retired_now = session in self._retired_sessions
                if retired_now:
                    self.service.cancel_where(
                        lambda key: isinstance(key, tuple)
                        and len(key) >= 2
                        and key[0] == "stage"
                        and key[1] == session
                    )
                else:
                    self._count("stage_jobs")
        except Exception:  # staging is best-effort
            pass
        return None

    def _query_facets(self, tokens: set[str]) -> tuple[float, ...]:
        return tuple(1.0 if tokens & keywords else 0.0 for _, _, keywords in FACETS)

    def local_shortlist(
        self, summary: str, signals: list[str], catalog: tuple[tuple[str, str], ...]
    ) -> list[tuple[str, str]]:
        """Rank at most 24 skills by token overlap plus facet similarity; zero scores drop."""
        tokens = _tokens(summary) | set(signals)
        query = self._query_facets(tokens)
        scored: list[tuple[float, int, tuple[str, str]]] = []
        for index, (name, description) in enumerate(catalog):
            skill_tokens = _tokens(f"{name} {description}")
            overlap = len(tokens & skill_tokens) / max(1, min(len(tokens), len(skill_tokens)))
            facets = self.cache.get(name, description)
            similarity = _cosine(query, facets) if facets is not None and any(query) else 0.0
            score = overlap + 0.5 * similarity
            if score > 0:
                scored.append((-score, index, (name, description)))
        return [item for _, _, item in sorted(scored)[:MAX_STAGE_CANDIDATES]]

    def _stage(
        self,
        session: str,
        summary: str,
        signals: list[str],
        catalog: tuple[tuple[str, str], ...],
        source_seq: int,
        source_turn_id: str | None = None,
    ) -> None:
        ranked = self.local_shortlist(summary, signals, catalog)
        if not ranked or not self._is_enabled():
            return
        with self._lock:
            if session in self._retired_sessions or self._turn_seq.get(session) != source_seq:
                return
        options = ranked[:MAX_CHOICE_OPTIONS]
        criteria = {name: f"The next turn will need the {name} skill" for name, _ in options}
        criteria[NONE_CHOICE] = "No offered skill will be needed on the next turn"
        questions: dict[str, dict[str, Any]] = {
            "next_skill": {
                "type": "choice",
                "instructions": "Given state.turn_summary and state.workspace_signals, which offered skill will the user's next turn most likely need?",
                "criteria": criteria,
            },
            "next_fit": {
                "type": "noul",
                "instructions": "Will the skill chosen in next_skill be needed on the next turn?",
                "criteria": {"true": "The next turn needs that skill", "false": "The next turn will not need it"},
            },
        }
        for index, (name, _) in enumerate(ranked[:MAX_SHORTLIST_SCORES]):
            questions[f"domain_{index}"] = {
                "type": "noul",
                "instructions": f"Is the skill {name} relevant to the domain of this session's work?",
                "criteria": {"true": "The skill fits the session domain", "false": "The skill is off-domain"},
            }
        skill_rows = (
            [{"name": name, "description": description} for name, description in ranked]
            if self.send_descriptions
            else [{"name": name} for name, _ in ranked]
        )
        state = {
            "turn_summary": summary,
            "workspace_signals": signals[:MAX_SIGNALS],
            "skills": skill_rows,
        }
        if session in self._retired_sessions:
            return
        answers = self._decide(state, questions, stage_turn=(session, source_seq))
        if answers is None:
            return
        choice = answers.get("next_skill")
        picked = choice.get("choice") if isinstance(choice, Mapping) else None
        top_skill = picked if isinstance(picked, str) and picked in criteria and picked != NONE_CHOICE else None
        top_fit = _noul(answers, "next_fit") if top_skill else None
        scores = {name: _noul(answers, f"domain_{index}") for index, (name, _) in enumerate(ranked[:MAX_SHORTLIST_SCORES])}
        # Filter out skills Jev scored off-domain before ranking kept skills by score then local order.
        kept = [
            (i, name) for i, (name, _) in enumerate(ranked)
            if name != top_skill and (scores.get(name) is None or scores[name] >= DOMAIN_MIN_SCORE)
        ]
        kept.sort(key=lambda pair: (-(scores.get(pair[1]) or 0.0), pair[0]))
        shortlist = ([top_skill] if top_skill else []) + [name for _, name in kept]
        shortlist = shortlist[:MAX_SHORTLIST]
        if not shortlist:
            return
        descriptions = dict(ranked)
        skill_tokens: set[str] = set()
        for name in shortlist:
            skill_tokens |= _tokens(f"{name} {descriptions.get(name, '')}")
        domain = sorted((_tokens(summary) & skill_tokens) | (_tokens(top_skill) if top_skill else set()))
        entry = {
            "top_skill": top_skill,
            "top_fit": top_fit or 0.0,
            "shortlist": shortlist,
            "domain_tokens": domain[:MAX_DOMAIN_TOKENS],
            "source_seq": source_seq,
            "source_turn_id": source_turn_id,
            "ts": self.clock(),
        }
        if not self._is_enabled():
            return
        with self._lock:
            # Never publish a late stage after the next turn has already started or session was deleted.
            if session in self._retired_sessions or self._turn_seq.get(session) != source_seq:
                return
            self._stages.pop(session, None)
            self._stages[session] = entry
            while len(self._stages) > MAX_SESSIONS:
                self._stages.popitem(last=False)

    def _decide(
        self,
        state: dict[str, Any],
        questions: dict[str, Any],
        *,
        stage_turn: tuple[str, int] | None = None,
    ) -> Mapping[str, Any] | None:
        """One bounded Jev call; consent is re-read before and after the client exists."""
        if not self._is_enabled():
            return None
        try:
            with contextlib.closing(self.client_factory()) as client:
                if not self._is_enabled():
                    return None
                with request_budget_scope(client, max_requests=1, deadline_seconds=DEADLINE_SECONDS):
                    if stage_turn is not None:
                        session, source_seq = stage_turn
                        with self._lock:
                            if session in self._retired_sessions or self._turn_seq.get(session) != source_seq:
                                return None
                    response = client.decide(state, questions, public_or_sanitized_data_ack=True)
            answers = response.get("answers") if isinstance(response, Mapping) else None
            if not isinstance(answers, Mapping):
                raise ValueError("Jev response has no answers")
            return answers
        except Exception:  # a failed decision is "no stage"
            self._count("jev_errors")
            return None

    # -- facet fingerprinting -----------------------------------------------------------
    def _schedule_fingerprints(self, catalog: tuple[tuple[str, str], ...]) -> None:
        batch: list[tuple[str, str]] = []
        with self._lock:
            pending = set(self._fingerprinting)
            gen = self._invalidation_gen
        for name, description in catalog:
            key = facet_key(name, description)
            if key in pending or self.cache.get(name, description) is not None:
                continue
            batch.append((name, description))
            if len(batch) == FINGERPRINT_BATCH:
                break
        if not batch:
            return
        keys = {facet_key(name, description) for name, description in batch}
        with self._lock:
            self._fingerprinting |= keys
        if self.service.submit(
            ("facets", *sorted(keys)), functools.partial(self._fingerprint, batch, keys, gen)
        ):
            self._count("fingerprint_jobs")
        else:
            with self._lock:
                self._fingerprinting -= keys

    def _fingerprint(
        self, batch: list[tuple[str, str]], keys: set[str], gen: int
    ) -> None:
        try:
            questions = {
                f"s{index}_{facet}": {
                    "type": "noul",
                    "instructions": f"Does skill state.skills[{index}] ({name}) belong to this facet: {text}?",
                    "criteria": {"true": "The skill belongs to the facet", "false": "It does not"},
                }
                for index, (name, _) in enumerate(batch)
                for facet, text, _ in FACETS
            }
            skill_rows = (
                [{"name": name, "description": description} for name, description in batch]
                if self.send_descriptions
                else [{"name": name} for name, _ in batch]
            )
            state = {"skills": skill_rows}
            answers = self._decide(state, questions)
            if answers is None:
                return
            for index, (name, description) in enumerate(batch):
                vector = [_noul(answers, f"s{index}_{facet}") for facet in FACET_IDS]
                if not all(value is not None for value in vector) or not self._is_enabled():
                    continue
                with self._lock:
                    if self._invalidation_gen == gen:
                        self.cache.put(name, description, vector)  # type: ignore[arg-type]
        finally:
            with self._lock:
                self._fingerprinting -= keys

    def invalidate_skill(self, name: Any) -> int:
        if not isinstance(name, str) or not name:
            return 0
        with self._lock:
            self._invalidation_gen += 1
            return self.cache.invalidate(name)

    def on_skill_lifecycle(self, action: Any = None, skill_name: Any = None, **_: Any) -> None:
        """Drop a skill's fingerprints when Hermes reports it created, edited, or removed."""
        try:
            if action != "loaded":
                self.invalidate_skill(skill_name)
        except Exception:  # lifecycle observation is optional
            pass
        return None

    @staticmethod
    def _build_hybrid_shortlist(
        *,
        shortlist: list[str],
        by_name: Mapping[str, Any],
        inside: float,
        outside: float,
        outside_ranked: list[tuple[float, int, Any]],
    ) -> tuple[Any, ...] | None:
        """Build a <=24-skill union pool on soft outside_outscored pivots, else fail closed."""
        if inside <= 0.0:
            return None
        if outside >= inside * HARD_PIVOT_MIN_RATIO and (outside - inside) >= HARD_PIVOT_MIN_MARGIN:
            return None
        outside_budget = MAX_HYBRID_SHORTLIST - len(shortlist)
        if outside_budget < 1:
            return None
        positive_outside = [item for item in outside_ranked if item[0] > 0.0]
        if not positive_outside:
            return None
        if len(positive_outside) > outside_budget:
            kept_floor = positive_outside[outside_budget - 1][0]
            dropped_top = positive_outside[outside_budget][0]
            if kept_floor <= dropped_top or (
                (kept_floor - dropped_top) < HYBRID_OUTSIDE_CUTOFF_MARGIN
                and dropped_top > outside * HYBRID_OUTSIDE_TAIL_RATIO
            ):
                return None
            positive_outside = positive_outside[:outside_budget]
        return tuple(by_name[name] for name in shortlist) + tuple(item[2] for item in positive_outside)

    # -- turn T+1 resolution ------------------------------------------------------------
    def resolve_for_turn(
        self,
        session_id: Any,
        user_message: Any,
        candidates: Any,
        *,
        turn_id: Any = None,
        egress_allowed: bool = False,
        egress_authority: str | None = None,
        allowed_payload: str | None = None,
    ) -> tuple[str, str | None, tuple[Any, ...] | None]:
        """Return ``(mode, skill, narrowed)``; never blocks on Jev.

        ``egress_allowed`` is this turn's automatic-routing egress verdict. Only
        a turn that was allowed may be summarized for staging after it ends, and
        a denied turn never consumes a stage. When ``egress_authority`` is
        ``host_envelope``, the post-turn summary is built from the envelope's
        ``allowed_payload`` only; without that text the turn is not staged.
        """
        fallback: tuple[str, str | None, tuple[Any, ...] | None] = ("fallback", None, None)
        session = self._session(session_id)
        enabled = self._is_enabled()
        if not enabled or egress_allowed is not True:
            self.clear_turn(session, drop_stage=True)
            self._record_resolution(session, "fallback", "egress_denied" if enabled else "disabled", 0, turn_id=turn_id)
            return fallback
        previous_seq = None
        if session is not None:
            with self._lock:
                if session in self._retired_sessions:
                    return fallback
                previous_seq = self._turn_seq.pop(session, None)
                self._next_turn_seq += 1
                seq = self._next_turn_seq
                self._turn_seq[session] = seq
                while len(self._turn_seq) > MAX_SESSIONS:
                    self._turn_seq.popitem(last=False)
                self._turns.pop(session, None)
                self._turns[session] = (
                    turn_id if isinstance(turn_id, str) else None,
                    True,
                    seq,
                    egress_authority if isinstance(egress_authority, str) else None,
                    allowed_payload if isinstance(allowed_payload, str) else None,
                )
                while len(self._turns) > MAX_SESSIONS:
                    self._turns.popitem(last=False)
        pool = routing_candidate_pool(user_message, candidates)
        by_name = {item["name"]: item for item in pool if isinstance(item, Mapping) and isinstance(item.get("name"), str)}
        # Re-scan with the live redactor every turn (never memoize across redactor revocations),
        # and exclude Switchyard's bundled operations skill from future-turn staging catalogs.
        catalog = tuple(skill for skill in map(safe_skill, pool) if skill is not None)
        stage_catalog = tuple(item for item in catalog if item[0] != "hermes-switchyard-operations")
        if session is not None:
            with self._lock:
                if session in self._retired_sessions:
                    return fallback
                self._catalogs.pop(session, None)
                self._catalogs[session] = stage_catalog
                while len(self._catalogs) > MAX_SESSIONS:
                    self._catalogs.popitem(last=False)
        self._schedule_fingerprints(stage_catalog)
        if session is None:
            return fallback
        with self._lock:
            entry = self._stages.pop(session, None)
        if entry is None:
            self._record_resolution(session, "fallback", "no_stage", 0, turn_id=turn_id)
            return fallback
        if entry.get("source_seq") != previous_seq or self.clock() - entry["ts"] > STAGE_TTL_SECONDS:
            self._record_resolution(session, "fallback", "stale_stage", 0, turn_id=turn_id)
            return fallback
        text = _coerce_bounded_text(user_message, MAX_SCANNED_CHARS)
        tokens = _tokens(text)
        shortlist = [name for name in entry["shortlist"] if name in by_name]
        if not text or not tokens or not shortlist or hosted_skill_bypass_reason(text) is not None:
            self._count("pivot_fallbacks")
            self._record_resolution(
                session, "fallback", "pivot_fallback", 0, turn_id=turn_id, fallback_reason="bypass_or_empty"
            )
            return fallback
        # A cold pivot: either nothing in the staged shortlist matches the new turn while an
        # outside skill does, or an outside skill decisively outscores the best staged skill.
        ranked = _rank_candidates(text, tuple(by_name[name] for name in by_name))
        shortlist_set = frozenset(shortlist)
        inside = max((score for score, _, item in ranked if item["name"] in shortlist_set), default=0.0)
        outside_ranked = [item for item in ranked if item[2]["name"] not in shortlist_set]
        outside = outside_ranked[0][0] if outside_ranked else 0.0
        domain = set(entry["domain_tokens"])
        top = entry["top_skill"]
        no_inside_match = inside <= 0.0 and outside > 0.0
        outside_outscored = (
            inside > 0.0 and outside >= inside * PIVOT_MIN_RATIO and (outside - inside) >= PIVOT_MIN_MARGIN
        )
        if no_inside_match or outside_outscored:
            subreason = "no_inside_match" if no_inside_match else "outside_outscored"
            if outside_outscored and self.hybrid_shortlist:
                hybrid = self._build_hybrid_shortlist(
                    shortlist=shortlist,
                    by_name=by_name,
                    inside=inside,
                    outside=outside,
                    outside_ranked=outside_ranked,
                )
                if hybrid is not None:
                    if not self._record_resolution(
                        session,
                        "shortlist",
                        "hybrid_shortlist_hit",
                        len(hybrid),
                        turn_id=turn_id,
                        fallback_reason="outside_outscored",
                    ):
                        return fallback
                    return "shortlist", None, hybrid
            self._count("pivot_fallbacks")
            self._record_resolution(
                session, "fallback", "pivot_fallback", 0, turn_id=turn_id, fallback_reason=subreason
            )
            return fallback
        if top in by_name and entry["top_fit"] >= ZERO_RTT_MIN_FIT and top in shortlist:
            top_tokens = _tokens(f"{top} {by_name[top].get('description', '')}")
            top_score = ranked[0][0] if ranked else 0.0
            sole_rank_one = (
                bool(ranked)
                and top_score > 0.0
                and ranked[0][2]["name"] == top
                and sum(1 for score, _, _ in ranked if score == top_score) == 1
            )
            if sole_rank_one and len(tokens & (top_tokens | domain)) >= ZERO_RTT_MIN_SHARED_TOKENS:
                if not self._record_resolution(session, "zero_rtt", "zero_rtt_hit", 1, turn_id=turn_id):
                    return fallback
                return "zero_rtt", top, None
        shortlist_tokens = set(domain)
        for name in shortlist:
            shortlist_tokens |= _tokens(f"{name} {by_name[name].get('description', '')}")
        if tokens & shortlist_tokens:
            narrowed = tuple(by_name[name] for name in shortlist)
            if not self._record_resolution(session, "shortlist", "shortlist_hit", len(narrowed), turn_id=turn_id):
                return fallback
            return "shortlist", None, narrowed
        self._count("pivot_fallbacks")
        self._record_resolution(
            session, "fallback", "pivot_fallback", 0, turn_id=turn_id, fallback_reason="no_shortlist_tokens"
        )
        return fallback
