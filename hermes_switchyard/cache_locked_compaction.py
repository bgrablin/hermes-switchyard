"""Opt-in cache-phase-locked extractive context engine (``switchyard-cache-locked``).

Compaction rewrites the prompt prefix, so firing it while the provider prompt cache
is warm throws that cache away. This engine reads cache telemetry from each response
and defers compaction while the cache is warm (up to a hard safety ceiling), and
compacts early once the cache has gone cold, when a rewrite costs no cache break.

Scoring is off the live path: at turn end one background Jev batch labels completed
middle messages (kind and retention). Only redacted excerpts of at most 800 characters
are sent; restricted or unredactable blocks stay local. ``compress()`` then replaces
low-value scored tool results and superseded assistant text with a one-line tombstone,
without an auxiliary LLM call, and keeps every message, so tool_call pairing stays
valid. When that does not free enough room, or for a focused forced ``/compress``,
it hands off to Hermes' built-in ``ContextCompressor``.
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
from .host_compat import build_fallback_compressor, context_engine_base
from .reasoning_effort_adapter import _effort_scan_reason

ENGINE_NAME = "switchyard-cache-locked"
DEFAULT_CACHE_TTL_SECONDS = 3300.0
# A cache is warm when the last response read at least this share of the prompt from cache.
WARM_CACHE_RATIO = 0.70
# ... and at least this many cached tokens (tiny prompts are not worth protecting).
WARM_CACHE_MIN_TOKENS = 4_000
# Past this share of the window, compact even while warm.
HARD_CEILING_PERCENT = 0.88
# Once the cache is cold, compact from this share of the window (a rewrite is free).
COLD_PROACTIVE_PERCENT = 0.45
MAX_BLOCKS_PER_BATCH = 16
MAX_EXCERPT_CHARS = 800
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

_ContextEngineBase = context_engine_base()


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


def _block_id(role: str, text: str) -> str:
    # The full text is hashed: two results sharing an 800-character head never share a score.
    return hashlib.sha256(f"{role}\n{text}".encode("utf-8")).hexdigest()[:16]


def _head(text: str, limit: int) -> str:
    """Cut ``text`` at a whitespace boundary at or before ``limit`` so no token is split."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    space = max(cut.rfind(" "), cut.rfind("\n"), cut.rfind("\t"))
    return cut[:space] if space > 0 else ""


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

    def score_batch(self, blocks: list[dict[str, str]], block_ids: list[str]) -> None:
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
            self.count("jev_calls")
            try:
                with contextlib.closing(self.client_factory()) as client:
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
        cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS,
        service: AsyncDecisionService | None = None,
        clock: Callable[[], float] = time.monotonic,
        warm_cache_ratio: float = WARM_CACHE_RATIO,
        warm_cache_min_tokens: int = WARM_CACHE_MIN_TOKENS,
        hard_ceiling_percent: float = HARD_CEILING_PERCENT,
        cold_proactive_percent: float = COLD_PROACTIVE_PERCENT,
        _shared: _SharedScorer | None = None,
    ) -> None:
        if _shared is None:
            if client_factory is None:
                raise ValueError("client_factory is required")
            _shared = _SharedScorer(client_factory, enabled, service, clock)
        self._shared = _shared
        self.cache_ttl_seconds = float(cache_ttl_seconds)
        self.warm_cache_ratio = warm_cache_ratio
        self.warm_cache_min_tokens = warm_cache_min_tokens
        self.hard_ceiling_percent = hard_ceiling_percent
        self.cold_proactive_percent = cold_proactive_percent
        self.last_prompt_tokens = 0
        self.last_completion_tokens = 0
        self.last_total_tokens = 0
        self.threshold_tokens = 0
        self.context_length = 0
        self.compression_count = 0
        self.threshold_percent = 0.75
        self.protect_first_n = 3
        self.protect_last_n = 6
        self.emit_automatic_compaction_status = True
        self.model = self.base_url = self.provider = self.api_mode = ""
        self.api_key = ""
        self._fallback: Any = None
        self._reset_cache_state()

    def _reset_cache_state(self) -> None:
        self.last_cache_read_tokens = 0
        self.last_cache_hit_ratio = 0.0
        self.last_response_ts = 0.0
        self.responses_seen = 0

    # -- per-agent copies -------------------------------------------------
    def clone_for_agent(self) -> CacheLockedContextEngine:
        """Fresh token/cache state; the scorer, worker pool, scores and counters stay shared."""
        clone = type(self)(
            cache_ttl_seconds=self.cache_ttl_seconds, warm_cache_ratio=self.warm_cache_ratio,
            warm_cache_min_tokens=self.warm_cache_min_tokens, hard_ceiling_percent=self.hard_ceiling_percent,
            cold_proactive_percent=self.cold_proactive_percent, _shared=self._shared,
        )
        for attr in ("threshold_percent", "protect_first_n", "protect_last_n", "emit_automatic_compaction_status",
                     "context_length", "threshold_tokens", "model", "base_url", "api_key", "provider", "api_mode"):
            setattr(clone, attr, getattr(self, attr))
        for attr in ("model_thresholds", "_config_threshold_percent", "_base_threshold_percent"):
            if attr in self.__dict__:
                value = self.__dict__[attr]
                setattr(clone, attr, dict(value) if isinstance(value, dict) else value)
        return clone

    def __deepcopy__(self, memo: dict[int, Any]) -> CacheLockedContextEngine:
        return self.clone_for_agent()

    # -- usage and triggering ------------------------------------------------
    def update_from_response(self, usage: dict[str, Any]) -> None:
        usage = usage if isinstance(usage, dict) else {}
        self.last_prompt_tokens = _int(usage.get("prompt_tokens"))
        self.last_completion_tokens = _int(usage.get("completion_tokens"))
        total = usage.get("total_tokens")
        self.last_total_tokens = _int(total) if total is not None else self.last_prompt_tokens + self.last_completion_tokens
        if "prompt_tokens" not in usage:
            return  # an empty usage reading says nothing about the cache
        cache_read = usage.get("cache_read_tokens")
        if cache_read is None:
            cache_read = usage.get("cache_read_input_tokens")
        self.last_cache_read_tokens = _int(cache_read)
        self.last_cache_hit_ratio = self.last_cache_read_tokens / max(self.last_prompt_tokens, 1)
        self.last_response_ts = self._shared.clock()
        self.responses_seen += 1

    def hard_ceiling(self) -> int:
        return max(self.threshold_tokens, int(self.context_length * self.hard_ceiling_percent))

    def cache_phase(self) -> str:
        """``unknown`` before any response, else ``warm``, ``cold`` or ``lukewarm``."""
        if self.responses_seen <= 0:
            return "unknown"
        elapsed = self._shared.clock() - self.last_response_ts
        if elapsed >= self.cache_ttl_seconds or self.last_cache_read_tokens == 0:
            return "cold"
        if self.last_cache_read_tokens >= self.warm_cache_min_tokens and self.last_cache_hit_ratio >= self.warm_cache_ratio:
            return "warm"
        return "lukewarm"

    def _decide_compression(self, prompt_tokens: int | None = None) -> tuple[bool, str | None]:
        tokens = prompt_tokens if prompt_tokens is not None else max(self.last_prompt_tokens, 0)
        if self.context_length <= 0 or self.threshold_tokens <= 0:
            return False, None
        if tokens >= self.hard_ceiling():
            return True, "hard_ceiling"
        phase = self.cache_phase()
        if tokens >= self.threshold_tokens and phase == "warm":
            return False, "warm_cache_deferred"
        cold_threshold = min(self.threshold_tokens, int(self.context_length * self.cold_proactive_percent))
        if phase == "cold" and tokens >= cold_threshold:
            return True, "cold_cache_proactive"
        if tokens >= self.threshold_tokens:
            return True, None
        return False, None

    def should_compress_info(self, prompt_tokens: int | None = None) -> tuple[bool, str | None]:
        """Return ``(should_compress, block_reason)``.

        Intentional warm-cache deferrals return ``(False, None)`` rather than a block reason so
        Hermes does not emit an overflow-blocked user warning or double-count deferrals.
        """
        should, _ = self._decide_compression(prompt_tokens)
        return should, None

    def should_compress(self, prompt_tokens: int | None = None) -> bool:
        should, decision = self._decide_compression(prompt_tokens)
        if decision == "warm_cache_deferred":
            self._shared.count("warm_deferrals")
        elif decision == "cold_cache_proactive":
            self._shared.count("cold_proactive_triggers")
        return should

    def update_model(self, model: str, context_length: int, base_url: str = "", api_key: str = "",
                     provider: str = "", api_mode: str = "") -> None:
        super().update_model(model, context_length, base_url=base_url, api_key=api_key,
                             provider=provider, api_mode=api_mode)
        self.model, self.base_url, self.api_key, self.provider, self.api_mode = (
            model, base_url, api_key, provider, api_mode)
        self._fallback = None  # rebuilt lazily for the new model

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
            blocks: list[dict[str, str]] = []
            block_ids: list[str] = []
            for index in _middle_indices(messages, self.protect_first_n, self.protect_last_n):
                if len(blocks) >= MAX_BLOCKS_PER_BATCH:
                    break
                message = messages[index]
                role = message.get("role")
                text = _text(message)
                if role not in ("user", "assistant", "tool") or not text.strip() or text.startswith(TOMBSTONE_PREFIX):
                    continue
                block_id = _block_id(role, text)
                if not shared.claim(block_id):
                    continue
                excerpt = self._excerpt(text)
                if excerpt is None:
                    shared.remember(block_id, None)  # restricted or unredactable: keep local, never resend
                    shared.release([block_id])
                    continue
                block = {"role": role, "excerpt": excerpt}
                if role == "tool":
                    block["tool"] = _tool_name(message, names)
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
    def _excerpt(text: str) -> str | None:
        """Redacted, whitespace-collapsed excerpt of at most 800 characters, or None to keep local."""
        if _effort_scan_reason(text) is not None:
            return None
        head = _head(text, MAX_SCAN_CHARS)
        if not head.strip():
            return None
        redacted, reason = redact_for_jev(head)
        if redacted is None or reason is not None:
            return None
        excerpt = _head(" ".join(redacted.split()), MAX_EXCERPT_CHARS)
        return excerpt or None

    # -- compaction ----------------------------------------------------------
    _ASSISTANT_SIDECAR_KEYS = ("tool_calls", "reasoning_details", "codex_message_items", "reasoning_content", "reasoning")
    _TOMBSTONE_STALE_KEYS = ("_row_id", "_db_row_snapshot", "message_uid")

    @classmethod
    def _has_assistant_sidecar(cls, message: dict[str, Any]) -> bool:
        return any(bool(message.get(key)) for key in cls._ASSISTANT_SIDECAR_KEYS)

    def compress(self, messages: list[dict[str, Any]], current_tokens: int | None = None,
                 focus_topic: str | None = None, force: bool = False,
                 memory_context: str = "") -> list[dict[str, Any]]:
        tokens = current_tokens if current_tokens is not None else max(self.last_prompt_tokens, 0)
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
            text = _text(message)
            if not text.strip() or text.startswith(TOMBSTONE_PREFIX):
                continue
            score = self._shared.score(_block_id(role, text))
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
        estimated = tokens - chars_saved // 4
        fits = estimated < self.threshold_tokens or (
            tokens > 0 and estimated <= tokens * 0.8 and estimated < self.hard_ceiling())
        if tombstones and fits and not force:
            return self._compacted(out, "extractive_compactions", strip_persistence=True)
        fallback = self._fallback_compressor()
        if fallback is None:
            if tombstones:
                return self._compacted(out, "extractive_compactions", strip_persistence=True)
            return out
        result = fallback.compress(out, current_tokens=tokens, focus_topic=focus_topic, force=force,
                                   memory_context=memory_context)
        return self._compacted(result, "fallback_compactions", strip_persistence=True)

    def _compacted(self, messages: list[dict[str, Any]], counter: str,
                   *, strip_persistence: bool = False) -> list[dict[str, Any]]:
        if strip_persistence:
            for item in messages:
                if isinstance(item, dict):
                    item.pop("_db_persisted", None)
        self._shared.count(counter)
        self.compression_count += 1
        self.last_prompt_tokens = -1  # Hermes convention: compaction ran, await real usage
        return messages

    def _fallback_compressor(self) -> Any:
        if self._fallback is None and self.model and self.context_length > 0:
            cred = self.api_key
            self._fallback = build_fallback_compressor(
                model=self.model, threshold_percent=self.threshold_percent, protect_first_n=self.protect_first_n,
                protect_last_n=self.protect_last_n, quiet_mode=True, base_url=self.base_url,
                api_key=cred, config_context_length=self.context_length, provider=self.provider,
                api_mode=self.api_mode,
            )
        return self._fallback

    # -- status and cleanup --------------------------------------------------
    def get_status(self) -> dict[str, Any]:
        status = super().get_status()
        status.update({
            "engine": ENGINE_NAME,
            "cache_phase": self.cache_phase(),
            "last_cache_read_tokens": self.last_cache_read_tokens,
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
                "cache_ttl_seconds": self.cache_ttl_seconds, **counts}

    def close(self) -> None:
        self._shared.close()
