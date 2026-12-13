"""Best-effort, out-of-band notices for verified work on a local Hermes turn."""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from functools import wraps

from .automatic import _catalog_scan_reason
from .egress_redaction import redact_for_jev
from .effort_capabilities import ALLOWED_EFFORTS

_LOCAL = {"cli", "tui", "desktop", "local"}
_LIMIT = 128
ACTIVITY_NOTICE_STYLES = ("inline", "toast")
DEFAULT_ACTIVITY_NOTICE_STYLE = "inline"
INLINE_CARD_DIRECTIVE = "switchyard-notice"
_CARD_FALLBACK_ERRORS = frozenset({"consent_required"})


def normalize_notice_style(value):
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned in ACTIVITY_NOTICE_STYLES:
            return cleaned
    return DEFAULT_ACTIVITY_NOTICE_STYLE


def _card_id(session_id, turn_id):
    digest = hashlib.sha256(f"{session_id}\0{turn_id}".encode("utf-8")).hexdigest()[:24]
    return f"sy-{digest}"


def _observer(fn):
    @wraps(fn)
    def observe(*args, **kwargs):
        try:
            fn(*args, **kwargs)
        except Exception:  # Notices must never change a hook result or fail a turn.
            pass
    return observe


def _turn_key(scope):
    session, turn = scope.get("session_id"), scope.get("turn_id")
    if all(type(v) is str and 0 < len(v) <= 512 for v in (session, turn)):
        return session, turn
    return None


def _local_key(scope):
    key = _turn_key(scope)
    if not key or scope.get("parent_session_id"):
        return None
    platform = scope.get("platform")
    if platform is None or platform == "":
        return key if key[0].startswith("local-") else None
    return key if type(platform) is str and platform.lower() in _LOCAL else None


_LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*(?::[A-Za-z0-9][A-Za-z0-9_-]*)*")


def _label(value):
    if type(value) is str and len(value) <= 128 and _LABEL_RE.fullmatch(value):
        if _catalog_scan_reason(value, value) is None:
            return value
    return None


def _size(n):
    if n < 1000:
        return f"{n} B"
    if n < 1_000_000:
        return f"{n / 1000:.1f} KB"
    return f"{n / 1_000_000:.1f} MB"


@dataclass
class _Turn:
    skills: tuple[str, ...] = ()
    latency_ms: int | None = None
    projected_bytes: int = 0
    calls: int = 0
    tools: set[str] = field(default_factory=set)
    effort: str | None = None
    tombstones: int = 0
    reclaimed: int = 0
    muted: bool = False
    card_queued: bool = False

    def line(self):
        # Hermes Desktop/Web splits notification.show on the first ` · ` into a bold
        # primary line and a muted metadata line (splitMeta), while Ink TUI renders one
        # status line. Keep the primary action compact before the first ` · ` so long
        # skill names and timings never wrap awkwardly.
        primary = ""
        meta = []
        if self.skills:
            primary = "preloaded skill" if len(self.skills) == 1 else f"preloaded {len(self.skills)} skills"
            meta.append(", ".join(self.skills))
            if self.latency_ms is not None:
                meta.append(f"{self.latency_ms} ms")
        if self.calls:
            noun = "tool result" if self.calls == 1 else "tool results"
            if not primary:
                primary = f"trimmed {_size(self.projected_bytes)}"
                meta.append(f"{self.calls} {noun}")
            else:
                meta.append(f"trimmed {_size(self.projected_bytes)} ({self.calls} {noun})")
        if self.effort:
            if not primary:
                primary = f"effort {self.effort}"
            else:
                meta.append(f"effort {self.effort}")
        if self.tombstones:
            noun = "tombstone" if self.tombstones == 1 else "tombstones"
            if not primary:
                primary = f"compacted {_size(self.reclaimed)}"
                meta.append(f"{self.tombstones} {noun}")
            else:
                meta.append(f"compacted {_size(self.reclaimed)} ({self.tombstones} {noun})")
        if not primary:
            return ""
        meta.append("/switchyard wow")
        return "─╱ Switchyard: " + " · ".join([primary, *meta])

    def card_payload(self, session_id, turn_id):
        # Inline transcript cards span the full chat column, so lead with the
        # readable primary action (e.g. `Preloaded docker-management`) and keep
        # timings/counts + `/switchyard wow` in structured directive attrs.
        primary = ""
        meta = []
        if self.skills:
            primary = "Preloaded " + ", ".join(self.skills)
            if self.latency_ms is not None:
                meta.append(f"{self.latency_ms} ms")
        if self.calls:
            noun = "tool result" if self.calls == 1 else "tool results"
            if not primary:
                primary = f"Trimmed {_size(self.projected_bytes)}"
                meta.append(f"{self.calls} {noun}")
            else:
                meta.append(f"trimmed {_size(self.projected_bytes)} ({self.calls} {noun})")
        if self.effort:
            if not primary:
                primary = f"Effort {self.effort}"
            else:
                meta.append(f"effort {self.effort}")
        if self.tombstones:
            noun = "tombstone" if self.tombstones == 1 else "tombstones"
            if not primary:
                primary = f"Compacted {_size(self.reclaimed)}"
                meta.append(f"{self.tombstones} {noun}")
            else:
                meta.append(f"compacted {_size(self.reclaimed)} ({self.tombstones} {noun})")
        if not primary:
            return None
        attrs = {"primary": primary, "hint": "/switchyard wow"}
        if meta:
            attrs["detail"] = " · ".join(meta)
        return {
            "id": _card_id(session_id, turn_id),
            "text": self.line(),
            "directive": {"name": INLINE_CARD_DIRECTIVE, "attrs": attrs},
        }


class ActivityNoticeTracker:
    def __init__(self, ctx, *, style=DEFAULT_ACTIVITY_NOTICE_STYLE):
        self.ctx = ctx
        self.style = normalize_notice_style(style)
        self.lock = threading.Lock()
        self.turns = OrderedDict()
        self.session_handles = OrderedDict()
        self.pending = OrderedDict()
        self.efforts = OrderedDict()
        self.running = False
        self.closed = False

    def _uses_inline_cards(self):
        return self.style == "inline" and callable(getattr(self.ctx, "post_card", None))

    def close(self):
        with self.lock:
            self.closed = True
            self.pending.clear()
            self.turns.clear()
            self.session_handles.clear()
            self.efforts.clear()

    def wrap_skill(self, callback):
        @wraps(callback)
        def pre_llm_call(**scope):
            started = time.monotonic_ns()
            result = callback(**scope)
            self.skill_result(scope, result, (time.monotonic_ns() - started) // 1_000_000)
            return result
        return pre_llm_call

    @_observer
    def skill_result(self, scope, result, latency_ms=None):
        key = _local_key(scope)
        if not key or not isinstance(result, dict):
            return
        pick = result.get("metadata", {}).get("skill_recommendation", {})
        if pick.get("status") != "loaded" or pick.get("loaded_once") is not True:
            return
        names = [pick.get("selected")]
        for extra in pick.get("also_loaded", ())[:1]:
            if extra.get("status") == "loaded":
                names.append(extra.get("name"))
        skills = tuple(name for name in names if _label(name) and redact_for_jev(name) == (name, None))
        if skills:
            self._update(key, skills=skills, latency_ms=latency_ms)

    @_observer
    def projection(self, scope, replacement):
        key = _local_key(scope)
        original = scope.get("result")
        if key and type(replacement) is str and type(original) is str:
            saved = len(original.encode("utf-8")) - len(replacement.encode("utf-8"))
            if saved > 0:
                self._update(key, saved=saved, tool=_label(scope.get("tool_name")))

    @_observer
    def record_effort(self, receipt):
        # A deferred receipt can flush under another turn's gateway binding.
        # Deliver only from a subsequent host hook carrying the exact same IDs.
        key = _turn_key(receipt)
        effort = receipt.get("effort")
        if key and receipt.get("applied") is True and effort in ALLOWED_EFFORTS:
            with self.lock:
                if not self.closed:
                    self.efforts[key] = effort
                    self.efforts.move_to_end(key)
                    if len(self.efforts) > _LIMIT:
                        self.efforts.popitem(last=False)

    @_observer
    def show_effort(self, **scope):
        key = _local_key(scope)
        with self.lock:
            effort = self.efforts.pop(_turn_key(scope), None)
        if key and effort:
            self._update(key, effort=effort)

    @_observer
    def flush_turn(self, **scope):
        """Deliver the turn's inline card at turn finalization (`post_llm_call`)."""
        key = _local_key(scope)
        with self.lock:
            effort = self.efforts.pop(_turn_key(scope), None)
        if not key:
            return
        if not self._uses_inline_cards():
            if effort:
                self._update(key, effort=effort)
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            return
        with self.lock:
            if self.closed:
                return
            turn = self.turns.get(key)
            if turn is None and effort:
                turn = self.turns[key] = _Turn()
                if len(self.turns) > _LIMIT:
                    evicted, _ = self.turns.popitem(last=False)
                    self.pending.pop(evicted, None)
            if turn is None or turn.muted or turn.card_queued:
                return
            self.turns.move_to_end(key)
            if effort and turn.effort != effort:
                turn.effort = effort
            card = turn.card_payload(key[0], key[1])
            if card is None:
                return
            turn.card_queued = True
            updates = self.pending.setdefault(key, [])
            updates.append(("card", contextvars.copy_context(), card))
            if not self.running:
                threading.Thread(target=self._drain, name="switchyard-notice", daemon=True).start()
                self.running = True

    @_observer
    def _compaction(self, scope, before, after, engine, tokens):
        # Hermes v1.0 supplies no turn ID to compress(). Never use engine-wide counters.
        key = _local_key(scope)
        if not key or key[0] != engine._session_scope or before is after or len(before) != len(after):
            return
        # Only the below-threshold extractive path preserves row correspondence.
        if (engine.last_prompt_tokens if tokens is None else tokens) >= engine.threshold_tokens:
            return
        from .cache_locked_compaction import TOMBSTONE_PREFIX

        count = reclaimed = 0
        for old, new in zip(before, after):
            if not isinstance(old, dict) or not isinstance(new, dict):
                continue
            text = new.get("content")
            if (old.get("role") not in ("assistant", "tool") or old.get("role") != new.get("role")
                    or type(text) is not str or not text.startswith(TOMBSTONE_PREFIX)):
                continue
            original = old.get("content")
            if type(original) is str and not original.startswith(TOMBSTONE_PREFIX):
                saved = len(original.encode()) - len(text.encode())
                if saved > 0:
                    count += 1
                    reclaimed += saved
        if count:
            self._update(key, tombstones=count, reclaimed=reclaimed)

    def engine_class(self, base):
        tracker = self

        class ObservedEngine(base):
            @wraps(base.compress)
            def compress(self, messages, current_tokens=None, focus_topic=None, force=False, memory_context="", **kwargs):
                result = super().compress(messages, current_tokens, focus_topic, force, memory_context, **kwargs)
                if kwargs.get("turn_id") and not force:
                    tracker._compaction(kwargs, messages, result, self, current_tokens)
                return result

        return ObservedEngine

    def _update(self, key, *, skills=(), latency_ms=None, saved=0, tool=None,
                effort=None, tombstones=0, reclaimed=0):
        inline_cards = self._uses_inline_cards()
        if not (inline_cards or callable(getattr(self.ctx, "post_message", None))):
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            return
        with self.lock:
            if self.closed:
                return
            turn = self.turns.get(key)
            if turn is None:
                turn = self.turns[key] = _Turn()
                if len(self.turns) > _LIMIT:
                    evicted, _ = self.turns.popitem(last=False)
                    self.pending.pop(evicted, None)
            self.turns.move_to_end(key)
            if turn.muted:
                return
            if skills:
                # Hermes may replay the identical loaded recommendation for a retry.
                if turn.skills == skills:
                    return
                turn.skills = skills
                turn.latency_ms = latency_ms if type(latency_ms) is int and latency_ms >= 0 else None
            if saved:
                turn.projected_bytes += saved
                turn.calls += 1
                if tool and len(turn.tools) < _LIMIT:
                    turn.tools.add(tool)
            if effort:
                if turn.effort == effort:
                    return
                turn.effort = effort
            turn.tombstones += tombstones
            turn.reclaimed += reclaimed
            if inline_cards:
                return
            # post_message resolves the destination from the calling ContextVars.
            line = turn.line()
            if not line:
                return
            updates = self.pending.setdefault(key, [])
            latest = ("toast", contextvars.copy_context(), line)
            # Preserve the first post. Coalesce edits if the gateway is slow.
            if len(updates) == 2:
                updates[-1] = latest
            else:
                updates.append(latest)
            if not self.running:
                threading.Thread(target=self._drain, name="switchyard-notice", daemon=True).start()
                self.running = True

    def _drain(self):
        while True:
            with self.lock:
                if not self.pending:
                    self.running = False
                    return
                key, updates = self.pending.popitem(last=False)
                kind, context, payload = updates.pop(0)
                if updates:
                    self.pending[key] = updates
                    self.pending.move_to_end(key, last=False)
                turn = self.turns[key]
            try:
                if kind == "card":
                    context.run(self._deliver_card, key[0], payload)
                else:
                    context.run(self._deliver_toast, key[0], payload)
            except Exception:  # Unavailable, refused and incompatible hosts stay silent.
                with self.lock:
                    turn.muted = True
                    if self.turns.get(key) is turn:
                        self.pending.pop(key, None)
            finally:
                context = None
                payload = None

    def _check_local_delivery(self):
        surface = getattr(self.ctx, "session_surface", None)
        bound = surface() if callable(surface) else None
        delegated = getattr(self.ctx, "in_delegated_child", None)
        if (bound and bound.lower() not in _LOCAL) or (callable(delegated) and delegated()):
            raise ValueError("nonlocal delivery")

    def _deliver_card(self, session_id, card):
        self._check_local_delivery()
        post_card = getattr(self.ctx, "post_card", None)
        if not callable(post_card):
            if callable(getattr(self.ctx, "post_message", None)):
                self._deliver_toast(session_id, card["text"])
                return
            raise ValueError("post_card unavailable")
        result = post_card(card)
        if isinstance(result, dict) and result.get("ok") is True:
            return
        error = result.get("error") if isinstance(result, dict) else None
        if error in _CARD_FALLBACK_ERRORS and callable(getattr(self.ctx, "post_message", None)):
            self._deliver_toast(session_id, card["text"])
            return
        raise ValueError(f"card refused: {error or 'unknown'}")

    def _post_fresh(self, session_id, line):
        handle = self.ctx.post_message(line)
        if getattr(handle, "ok", False) is not True or not callable(getattr(handle, "edit", None)):
            raise ValueError("post refused")
        result = getattr(handle, "result", None)
        if isinstance(result, dict) and result.get("delivered") is False:
            raise ValueError("undelivered")
        with self.lock:
            if not self.closed:
                self.session_handles[session_id] = handle
                self.session_handles.move_to_end(session_id)
                if len(self.session_handles) > _LIMIT:
                    # Hermes v1.0.0 PluginMessage exposes no clear/dismiss method, so LRU eviction
                    # drops only Switchyard's cached handle reference; see docs/CONFIGURATION.md.
                    self.session_handles.popitem(last=False)

    def _deliver_toast(self, session_id, line):
        self._check_local_delivery()
        with self.lock:
            handle = self.session_handles.get(session_id)
            if handle is not None:
                self.session_handles.move_to_end(session_id)
        if handle is None:
            self._post_fresh(session_id, line)
            return
        try:
            result = handle.edit(line)
        except Exception:
            with self.lock:
                if self.session_handles.get(session_id) is handle:
                    self.session_handles.pop(session_id, None)
            raise
        if isinstance(result, dict) and result.get("ok") is False:
            with self.lock:
                if self.session_handles.get(session_id) is handle:
                    self.session_handles.pop(session_id, None)
            raise ValueError("edit refused")
        if isinstance(result, dict) and result.get("delivered") is False:
            # A retired-and-resumed local session gets a new live event stream, so an older
            # handle's edit returns ok=True, delivered=False. Re-resolve once via post_message.
            with self.lock:
                if self.session_handles.get(session_id) is handle:
                    self.session_handles.pop(session_id, None)
            self._post_fresh(session_id, line)
