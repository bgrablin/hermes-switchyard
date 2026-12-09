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
``send_excerpts`` on, redacted excerpts are sent instead: the first 800 characters of a
user message, or 400 head and 400 tail characters of a tool or assistant message;
restricted or unredactable blocks stay local. ``compress()`` then replaces low-value
scored tool results and superseded assistant text with a one-line tombstone, without
an auxiliary LLM call, and keeps every message, so tool_call pairing stays valid.
The inherited LLM summarizer runs only for a forced ``/compress`` or at or above the
stock threshold; a cold-cache pass below it never calls an LLM.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

from .async_decisions import AsyncDecisionService
from .client import request_budget_scope
from .egress_redaction import redact_for_jev
from .host_compat import context_compressor_base, host_cache_phase
from .reasoning_effort_adapter import _effort_scan_reason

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


class _SharedScorer:
    """Thread-safe state every clone shares: Jev client, worker pool, scores, counters."""

    def __init__(self, client_factory: Callable[[], Any], enabled: Callable[[], bool],
                 service: AsyncDecisionService | None, clock: Callable[[], float]) -> None:
        self.client_factory = client_factory
        self.enabled = enabled
        self.clock = clock
        self.service = service or AsyncDecisionService(max_workers=1, max_pending=4, ttl_seconds=3600.0)
        self.lock = threading.Lock()
        # block_id -> (kind, retention), or None for a block that must stay local.
        self.scores: OrderedDict[str, tuple[str, int] | None] = OrderedDict()
        self.in_flight: set[str] = set()
        self.counts = dict.fromkeys((
            "warm_deferrals", "cold_proactive_triggers", "extractive_compactions", "fallback_compactions",
            "blocks_scored", "tombstones_written", "jev_calls", "jev_errors", "batches_dropped",
        ), 0)

    def count(self, key: str, amount: int = 1) -> None:
        with self.lock:
            self.counts[key] += amount

    def remember(self, block_id: str, value: tuple[str, int] | None) -> None:
        with self.lock:
            self.scores[block_id] = value
            self.scores.move_to_end(block_id)
            while len(self.scores) > MAX_SCORED_BLOCKS:
                self.scores.popitem(last=False)

    def score(self, block_id: str) -> tuple[str, int] | None:
        with self.lock:
            return self.scores.get(block_id)

    def claim(self, block_id: str) -> bool:
        """Reserve an unscored block for one batch; False when known or already queued."""
        with self.lock:
            if block_id in self.scores or block_id in self.in_flight:
                return False
            self.in_flight.add(block_id)
            return True

    def release(self, block_ids: list[str]) -> None:
        with self.lock:
            self.in_flight.difference_update(block_ids)

    def score_batch(self, blocks: list[dict[str, Any]], block_ids: list[str]) -> None:
        try:
            if not self.enabled():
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
            try:
                with contextlib.closing(self.client_factory()) as client:
                    if not self.enabled():
                        return
                    self.count("jev_calls")
                    with request_budget_scope(client, max_requests=1, deadline_seconds=JEV_DEADLINE_SECONDS):
                        response = client.decide(state, questions, public_or_sanitized_data_ack=True)
                answers = response.get("answers") if isinstance(response, dict) else None
                if not isinstance(answers, dict):
                    raise TypeError("Jev response has no answers object")
            except Exception:  # noqa: BLE001 -- timeout, transport, or malformed answers: stay unscored
                self.count("jev_errors")
                return
            for i, block_id in enumerate(block_ids):
                kind = (answers.get(f"b{i}_kind") or {}).get("choice")
                retention = (answers.get(f"b{i}_retention") or {}).get("score")
                if (kind in KINDS and isinstance(retention, (int, float)) and not isinstance(retention, bool)
                        and 0 <= retention <= 3):
                    self.remember(block_id, (kind, int(round(retention))))
                    self.count("blocks_scored")
        finally:
            self.release(block_ids)

    def close(self) -> None:
        self.service.shutdown()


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
        _shared: _SharedScorer | None = None,
    ) -> None:
        if _shared is None:
            if client_factory is None:
                raise ValueError("client_factory is required")
            _shared = _SharedScorer(client_factory, enabled, service, clock)
        if _INHERITS_COMPRESSOR:
            # Model and window arrive later through update_model(); quiet keeps construction silent.
            super().__init__(model="", threshold_percent=0.75, protect_first_n=3, protect_last_n=6,
                             quiet_mode=True)
        self._shared = _shared
        self.cache_ttl_seconds = float(cache_ttl_seconds)
        self.warm_cache_tokens = int(warm_cache_tokens)
        self.hard_ceiling_ratio = hard_ceiling_ratio
        self.cold_proactive_ratio = cold_proactive_ratio
        self.send_excerpts = bool(send_excerpts)
        # A CacheWindow, its payload, or an agent Hermes' prompt-cache clock can read; None = own estimate.
        self.cache_clock_source: Any = None
        self.last_prompt_tokens = 0
        self.last_completion_tokens = 0
        self.last_total_tokens = 0
        self.context_length = 0  # set before threshold_tokens: no model-metadata probe before update_model()
        self.threshold_tokens = 0
        self.compression_count = 0
        self.threshold_percent = 0.75
        self.protect_first_n = 3
        self.protect_last_n = 6
        self.emit_automatic_compaction_status = True
        self.model = self.base_url = self.provider = self.api_mode = ""
        self.api_key = ""
        self._reset_cache_state()

    def _reset_cache_state(self) -> None:
        self.last_cache_read_tokens = 0
        self.last_cache_write_tokens = 0
        self.last_cache_hit_ratio = 0.0
        self.last_response_ts = 0.0
        self.responses_seen = 0
        self._last_warm_ts: float | None = None
        self._last_cache_tokens = 0
        # blocks_scored when a cold pass below the stock threshold last ran; retry only on new scores.
        self._cold_pass_scored = -1
        self._session_scope = f"eng-{id(self)}-{self._shared.clock()}"

    # -- per-agent copies -------------------------------------------------
    def clone_for_agent(self) -> CacheLockedContextEngine:
        """Fresh token/cache state; the scorer, worker pool, scores and counters stay shared."""
        clone = type(self)(
            cache_ttl_seconds=self.cache_ttl_seconds, warm_cache_tokens=self.warm_cache_tokens,
            hard_ceiling_ratio=self.hard_ceiling_ratio, cold_proactive_ratio=self.cold_proactive_ratio,
            send_excerpts=self.send_excerpts, _shared=self._shared,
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
        usage = usage if isinstance(usage, dict) else {}
        prompt = _int(usage.get("prompt_tokens"))
        completion = _int(usage.get("completion_tokens"))
        total = usage.get("total_tokens")
        total = _int(total) if total is not None else prompt + completion
        if _INHERITS_COMPRESSOR:
            # Stock bookkeeping: the anti-thrash verdict pairs the real prompt count with the last compaction.
            super().update_from_response(
                {**usage, "prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": total})
        self.last_prompt_tokens, self.last_completion_tokens, self.last_total_tokens = prompt, completion, total
        if "prompt_tokens" not in usage:
            return  # an empty usage reading says nothing about the cache
        cache_read = usage.get("cache_read_tokens")
        if cache_read is None:
            cache_read = usage.get("cache_read_input_tokens")
        cache_write = usage.get("cache_write_tokens")
        if cache_write is None:
            cache_write = usage.get("cache_creation_input_tokens")
        now = self._shared.clock()
        self.last_cache_read_tokens = _int(cache_read)
        self.last_cache_write_tokens = _int(cache_write)
        self.last_cache_hit_ratio = self.last_cache_read_tokens / max(prompt, 1)
        self.last_response_ts = now
        self.responses_seen += 1
        # A fresh write (the first request after a compaction) leaves a warm cache just like a read.
        cached = max(self.last_cache_read_tokens, self.last_cache_write_tokens)
        if cached >= self.warm_cache_tokens:
            self._last_warm_ts, self._last_cache_tokens = now, cached
        else:
            self._last_warm_ts, self._last_cache_tokens = None, cached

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
        except Exception:  # noqa: BLE001 -- drifted host guard: do not block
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
        _, decision = self._decide_compression(prompt_tokens)
        if decision == "warm_cache_deferred":
            self._shared.count("warm_deferrals")
        elif decision == "cold_cache_proactive":
            self._shared.count("cold_proactive_triggers")
        return self.should_compress_info(prompt_tokens)[0]

    def update_model(self, model: str, context_length: int, base_url: str = "", api_key: str = "",
                     provider: str = "", api_mode: str = "", **kwargs: Any) -> None:
        super().update_model(model, context_length, base_url=base_url, api_key=api_key,
                             provider=provider, api_mode=api_mode, **kwargs)
        self.model, self.base_url, self.api_key, self.provider, self.api_mode = (
            model, base_url, api_key, provider, api_mode)

    def on_session_start(self, session_id: str, **kwargs: Any) -> None:
        # Hermes 1.0 passes no clock source here; one is used only when a host or caller attaches it.
        if isinstance(session_id, str) and session_id.strip():
            self._session_scope = session_id.strip()
        source = kwargs.get("prompt_cache_window", kwargs.get("agent"))
        if source is not None:
            self.cache_clock_source = source
        super().on_session_start(session_id, **kwargs)

    def on_session_reset(self) -> None:
        super().on_session_reset()
        self._reset_cache_state()

    # -- off-path scoring ----------------------------------------------------
    def on_turn_complete(self, messages: list[dict[str, Any]], usage: dict[str, Any] | None = None,
                         **kwargs: Any) -> None:
        """Queue one background Jev batch for unscored middle blocks; never waits."""
        try:
            shared = self._shared
            if not isinstance(messages, list) or not shared.enabled():
                return None
            names = _tool_names(messages)
            ages = _users_after(messages)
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
                block_id = _block_id(role, text, self._session_scope)
                if not shared.claim(block_id):
                    continue
                block: dict[str, Any] = {"role": role}
                if role == "tool":
                    block["tool_name"] = _tool_name(message, names)
                if self.send_excerpts:
                    excerpt = self._excerpt(text, head_tail=role != "user")
                    if excerpt is None:
                        shared.remember(block_id, None)  # restricted or unredactable: keep local, never resend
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
            key = ("cache_locked_batch", hashlib.sha256("".join(block_ids).encode("ascii")).hexdigest()[:16])
            if not shared.service.submit(key, functools.partial(shared.score_batch, blocks, block_ids)):
                shared.release(block_ids)
                shared.count("batches_dropped")
        except Exception:  # noqa: BLE001 -- an observer must never affect the turn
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
            return self._compacted(result, "fallback_compactions", strip_persistence=True, count_pass=False)
        # The LLM summarizer is only for /compress or at or above the stock threshold (the hard
        # ceiling is never below it). A cold-cache pass below the threshold stays extractive.
        summarizer_allowed = tokens >= self.threshold_tokens
        out = [dict(message) if isinstance(message, dict) else message for message in messages]
        names = _tool_names(out)
        tombstones = chars_saved = 0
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
            score = self._shared.score(_block_id(role, text, self._session_scope))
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
        if tombstones:
            self._shared.count("tombstones_written", tombstones)
        if not summarizer_allowed:
            self._cold_pass_scored = self._blocks_scored()
            if tombstones:
                return self._compacted(out, "extractive_compactions", strip_persistence=True)
            return messages  # no-op: nothing scored to reclaim, and no LLM below the threshold
        estimated = tokens - chars_saved // 4
        fits = estimated < self.threshold_tokens or (
            tokens > 0 and estimated <= tokens * 0.8 and estimated < self.hard_ceiling())
        if tombstones and fits and not force:
            return self._compacted(out, "extractive_compactions", strip_persistence=True)
        result = self._summarize(out, current_tokens=tokens, focus_topic=focus_topic, force=force,
                                 memory_context=memory_context, **kwargs)
        if result is None:
            if tombstones:
                return self._compacted(out, "extractive_compactions", strip_persistence=True)
            return out
        # The inherited summarizer already counted its own pass.
        return self._compacted(result, "fallback_compactions", strip_persistence=True, count_pass=False)

    def _summarize(self, messages: list[dict[str, Any]], **kwargs: Any) -> list[dict[str, Any]] | None:
        """The inherited ``ContextCompressor.compress`` LLM summarizer, or None without one."""
        if not _INHERITS_COMPRESSOR or not self.model or self.context_length <= 0:
            return None
        return super().compress(messages, **kwargs)

    def _compacted(self, messages: list[dict[str, Any]], counter: str,
                   *, strip_persistence: bool = False, count_pass: bool = True) -> list[dict[str, Any]]:
        if strip_persistence:
            for item in messages:
                if isinstance(item, dict):
                    item.pop("_db_persisted", None)
        self._shared.count(counter)
        if count_pass:
            self.compression_count += 1
        self.last_prompt_tokens = -1  # Hermes convention: compaction ran, await real usage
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
        except Exception:  # noqa: BLE001 -- a broken config read reports disabled
            enabled = False
        return {"enabled": enabled, "registered": True, "engine_name": ENGINE_NAME,
                "cache_ttl_seconds": self.cache_ttl_seconds, "send_excerpts": self.send_excerpts, **counts}

    def close(self) -> None:
        self._shared.close()
