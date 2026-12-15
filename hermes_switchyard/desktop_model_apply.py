"""Opt-in Desktop apply authorization for ``jev_model_route_approved`` recommendations.

Keeps ``jev_model_route_approved`` strictly advisory (``applied: false``) and
unchanged by default. When an operator explicitly enables
``approved_model_desktop_apply: true`` on a Hermes host that exposes
``ctx.emit_to_session`` and ``ctx.register_rpc``, this module:

1. Tracks real, session-bound, unexpired recommendations produced exclusively
   by ``jev_model_route_approved`` on interactive Desktop/Web sessions (never
   ``jev_model_route``, assistant prose, messaging platforms, cron, delegated
   subagents, or detached forks).
2. Pushes a closed-set, non-sensitive session event
   (``plugin.hermes-switchyard.model_route_recommendation``) for a separate
   Desktop composer-top action banner in ``desktop/plugin.js``.
3. Exposes profile- and session-scoped plugin RPCs
   (``plugin.hermes-switchyard.model_route.authorize_apply`` and
   ``plugin.hermes-switchyard.model_route.dismiss``) so Desktop's deliberate
   click re-verifies offer authenticity, session binding, expiry, and CURRENT
   live profile approval constraints before calling Hermes's session-only
   ``config.set`` (``<model> --provider <provider> --session``) seam.
"""

from __future__ import annotations

import contextlib
import re
import secrets
import threading
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from .automatic import _catalog_scan_reason
from .egress_redaction import redact_for_jev
from .host_compat import ctx_get_config
from .model_policy import _parse_deadline, _validate_registry
from .session_disposal import DeletedSessions

DESKTOP_MODEL_ROUTE_EVENT = "model_route_recommendation"
DESKTOP_MODEL_ROUTE_WIRE_EVENT = f"plugin.hermes-switchyard.{DESKTOP_MODEL_ROUTE_EVENT}"
RPC_AUTHORIZE_APPLY = "model_route.authorize_apply"
RPC_DISMISS = "model_route.dismiss"
RPC_AUTHORIZE_APPLY_WIRE = f"plugin.hermes-switchyard.{RPC_AUTHORIZE_APPLY}"
RPC_DISMISS_WIRE = f"plugin.hermes-switchyard.{RPC_DISMISS}"

DEFAULT_OFFER_TTL_SECONDS = 900  # 15 minutes, always capped by registry valid_until
MAX_ACTIVE_OFFERS = 64
MAX_RETIRED_OFFERS = 256
MAX_SESSION_ID_LEN = 256
MAX_LABEL_LEN = 128
MAX_NOTE_LEN = 200

_DESKTOP_SURFACES = frozenset({"desktop", "gui", "webapp"})
_DESKTOP_CLIENT_KINDS = frozenset({"desktop", "webapp"})
_OFFER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
_SAFE_SWITCH_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}$")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")


def normalize_profile_name(value: Any) -> str:
    """Normalize a Hermes profile identifier to match Desktop's profile key."""
    if not isinstance(value, str):
        return "default"
    cleaned = _CTRL_RE.sub("", value).strip().lower()
    return cleaned or "default"


def _clean_session_id(value: Any) -> str | None:
    if type(value) is not str:
        return None
    cleaned = value.strip()
    if not cleaned or len(cleaned) > MAX_SESSION_ID_LEN or _CTRL_RE.search(cleaned):
        return None
    return cleaned


def _safe_switch_token(value: Any, *, forbid_reset: bool = False) -> str | None:
    """Validate a model or provider token for ``<model> --provider <provider> --session``.

    Refuses whitespace, control characters, leading hyphens (flag injection such
    as ``--global``), bare ``reset`` for model slugs, and values flagged by
    redaction or catalog screening.
    """
    if type(value) is not str:
        return None
    cleaned = value.strip()
    if not cleaned or len(cleaned) > MAX_LABEL_LEN:
        return None
    if not _SAFE_SWITCH_TOKEN_RE.fullmatch(cleaned):
        return None
    if forbid_reset and cleaned.lower() == "reset":
        return None
    if redact_for_jev(cleaned) != (cleaned, None):
        return None
    if _catalog_scan_reason(cleaned, cleaned) is not None:
        return None
    return cleaned


def _safe_label(value: Any, *, max_len: int = MAX_LABEL_LEN) -> str | None:
    if type(value) is not str:
        return None
    cleaned = _CTRL_RE.sub(" ", value).strip()
    if not cleaned or len(cleaned) > max_len:
        return None
    if redact_for_jev(cleaned) != (cleaned, None):
        return None
    if _catalog_scan_reason(cleaned, cleaned) is not None:
        return None
    return cleaned


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class _PendingOffer:
    offer_id: str
    target_session_id: str
    session_ids: frozenset[str]
    profile: str
    candidate_id: str
    provider: str
    model: str
    account: str
    registry_version: str
    issued_at: datetime
    expires_at: datetime


class ApprovedModelDesktopOfferManager:
    """Profile-scoped in-memory registry of active Desktop apply offers.

    Every offer is minted only from a real ``jev_model_route_approved`` call,
    bound to the originating session and profile, capped by both a short offer
    TTL and ``approved_model_registry_valid_until``, and re-checked against live
    profile config on explicit click before authorizing a session-only switch.
    """

    def __init__(
        self,
        ctx: Any,
        *,
        settings_reader: Callable[[str, Any], Any] | None = None,
        ttl_seconds: float = DEFAULT_OFFER_TTL_SECONDS,
        now_fn: Callable[[], datetime] | None = None,
        deleted_sessions: DeletedSessions | None = None,
    ) -> None:
        self._ctx = ctx
        self._read_setting = settings_reader or (
            lambda key, default=None: ctx_get_config(ctx, key, default=default)
        )
        self._ttl_seconds = max(1.0, float(ttl_seconds))
        self._now = now_fn or (lambda: datetime.now(timezone.utc))
        self._lock = threading.Lock()
        self._offers_by_id: OrderedDict[str, _PendingOffer] = OrderedDict()
        self._active_by_session: dict[str, str] = {}
        self._retired_ids: OrderedDict[str, str] = OrderedDict()
        self._deleted_sessions = deleted_sessions or DeletedSessions()
        self._closed = False

    def close(self) -> None:
        """Clear all pending offers on plugin unload/reload."""
        with self._lock:
            self._closed = True
            self._offers_by_id.clear()
            self._active_by_session.clear()
            self._retired_ids.clear()

    def dispose_sessions(self, session_ids: frozenset[str]) -> None:
        """Drop pending offers associated with the removed session rows."""
        with self._lock:
            self._deleted_sessions.update(session_ids)
            retired = self._retire_session_offers_locked(session_ids, "session_deleted")
        for offer in retired:
            self._emit(offer.target_session_id, {
                "action": "clear", "session_id": offer.target_session_id, "profile": offer.profile,
                "offer_id": offer.offer_id, "reason": "session_deleted",
            })

    def _current_utc(self) -> datetime:
        current = self._now()
        if current.tzinfo is None:
            return current.replace(tzinfo=timezone.utc)
        return current.astimezone(timezone.utc)

    def _profile_name(self) -> str:
        raw = getattr(self._ctx, "profile_name", "default")
        if callable(raw):
            try:
                raw = raw()
            except Exception:  # degrade to default profile name
                raw = "default"
        return normalize_profile_name(raw)

    def _is_desktop_turn(self) -> bool:
        """True only for non-delegated, non-forked local Desktop/Web turns."""
        delegated = getattr(self._ctx, "in_delegated_child", None)
        if callable(delegated):
            try:
                if delegated():
                    return False
            except Exception:  # fail closed
                return False
        fork_origin = getattr(self._ctx, "fork_origin", None)
        if callable(fork_origin):
            try:
                if fork_origin():
                    return False
            except Exception:  # fail closed
                return False
        cron_exec = getattr(self._ctx, "current_cron_execution", None)
        if callable(cron_exec):
            try:
                if cron_exec() is not None:
                    return False
            except Exception:  # fail closed
                return False
        turn_client = getattr(self._ctx, "turn_client", None)
        if callable(turn_client):
            try:
                client = turn_client()
            except Exception:  # fall through to session_surface
                client = None
            if isinstance(client, Mapping):
                kind = client.get("kind")
                if isinstance(kind, str) and kind.strip():
                    return kind.strip().lower() in _DESKTOP_CLIENT_KINDS
        surface = getattr(self._ctx, "session_surface", None)
        if callable(surface):
            try:
                bound = surface()
            except Exception:  # fail closed
                return False
            if isinstance(bound, str) and bound.strip():
                return bound.strip().lower() in _DESKTOP_SURFACES
        return False

    def _validate_live_approval(
        self,
        *,
        candidate_id: str,
        provider: str,
        model: str,
        account: str,
        registry_version: str,
        now: datetime,
    ) -> tuple[bool, str | None, datetime | None]:
        """Re-check live profile settings so revoked/expired approvals fail closed."""
        if self._read_setting("approved_model_desktop_apply", False) is not True:
            return False, "feature_disabled", None
        live_version = self._read_setting("approved_model_registry_version", "")
        if type(live_version) is not str or not live_version.strip():
            return False, "registry_invalid", None
        if live_version != registry_version:
            return False, "registry_version_changed", None
        live_valid_until = self._read_setting("approved_model_registry_valid_until", "")
        deadline = _parse_deadline(live_valid_until)
        if deadline is None:
            return False, "registry_invalid", None
        if deadline <= now:
            return False, "registry_expired", None
        live_registry = self._read_setting("approved_model_registry", [])
        try:
            candidates, metadata = _validate_registry(live_registry)
        except (TypeError, ValueError):
            return False, "registry_invalid", None
        entry = next((c for c in candidates if c.get("id") == candidate_id), None)
        meta = metadata.get(candidate_id)
        if entry is None or meta is None or entry.get("approved") is not True:
            return False, "approval_revoked", None
        if (
            meta.get("provider") != provider
            or meta.get("model") != model
            or meta.get("account") != account
        ):
            return False, "approval_revoked", None
        if (
            _safe_switch_token(provider) != provider
            or _safe_switch_token(model, forbid_reset=True) != model
        ):
            return False, "unsafe_model_token", None
        return True, None, deadline

    def _retire_offer_locked(self, offer_id: str, reason: str) -> None:
        offer = self._offers_by_id.pop(offer_id, None)
        if offer is not None:
            for sid in offer.session_ids:
                if self._active_by_session.get(sid) == offer_id:
                    self._active_by_session.pop(sid, None)
        self._retired_ids[offer_id] = reason
        self._retired_ids.move_to_end(offer_id)
        while len(self._retired_ids) > MAX_RETIRED_OFFERS:
            self._retired_ids.popitem(last=False)

    def _retire_session_offers_locked(self, session_ids: frozenset[str], reason: str) -> list[_PendingOffer]:
        retired: list[_PendingOffer] = []
        seen: set[str] = set()
        for sid in session_ids:
            existing_id = self._active_by_session.get(sid)
            if existing_id and existing_id not in seen:
                seen.add(existing_id)
                if offer := self._offers_by_id.get(existing_id):
                    retired.append(offer)
                self._retire_offer_locked(existing_id, reason)
        return retired

    def _emit(self, session_id: str, payload: dict[str, Any]) -> bool:
        emit = getattr(self._ctx, "emit_to_session", None)
        if not callable(emit):
            return False
        try:
            return bool(emit(session_id, DESKTOP_MODEL_ROUTE_EVENT, payload))
        except Exception:  # best-effort out-of-band delivery
            return False

    def publish_recommendation(
        self,
        result: Mapping[str, Any],
        *,
        session_id: Any = None,
        conversation_id: Any = None,
    ) -> bool:
        """Publish or clear a Desktop offer from a ``jev_model_route_approved`` result.

        Never mutates ``result`` and never raises. Returns ``True`` only when a
        new offer was delivered to a live Desktop/Web session viewer.
        """
        try:
            return self._publish_recommendation_inner(
                result, session_id=session_id, conversation_id=conversation_id
            )
        except Exception:  # must never affect jev_model_route_approved
            return False

    def _publish_recommendation_inner(
        self,
        result: Mapping[str, Any],
        *,
        session_id: Any = None,
        conversation_id: Any = None,
    ) -> bool:
        if not isinstance(result, Mapping):
            return False
        with self._lock:
            if self._closed:
                return False
        if self._read_setting("approved_model_desktop_apply", False) is not True:
            return False
        if not self._is_desktop_turn():
            return False

        clean_conv = _clean_session_id(conversation_id)
        clean_sess = _clean_session_id(session_id)
        target_sid = clean_conv or clean_sess
        if not target_sid:
            return False
        session_ids = frozenset(sid for sid in (clean_conv, clean_sess) if sid)
        if any(sid in self._deleted_sessions for sid in session_ids):
            return False
        profile = self._profile_name()

        status = result.get("status")
        if status != "selected":
            with self._lock:
                if self._closed or any(sid in self._deleted_sessions for sid in session_ids):
                    return False
                retired = self._retire_session_offers_locked(session_ids, "superseded")
            if retired:
                clear_reason = _safe_label(status, max_len=64) if isinstance(status, str) else "cleared"
                self._emit(
                    target_sid,
                    {
                        "action": "clear",
                        "session_id": target_sid,
                        "profile": profile,
                        "reason": clear_reason or "cleared",
                    },
                )
            return False

        rec = result.get("recommendation")
        if not isinstance(rec, Mapping):
            return False
        candidate_id = _safe_label(rec.get("id"))
        provider = _safe_switch_token(rec.get("provider"))
        model = _safe_switch_token(rec.get("model"), forbid_reset=True)
        account = rec.get("account")
        registry_version = _safe_label(result.get("registry_version"))
        if not (
            candidate_id
            and provider
            and model
            and type(account) is str
            and account.strip()
            and registry_version
        ):
            return False

        now = self._current_utc()
        valid, _reason, deadline = self._validate_live_approval(
            candidate_id=candidate_id,
            provider=provider,
            model=model,
            account=account,
            registry_version=registry_version,
            now=now,
        )
        if not valid or deadline is None:
            return False

        expires_at = min(deadline, now + timedelta(seconds=self._ttl_seconds))
        if expires_at <= now:
            return False

        offer = _PendingOffer(
            offer_id=secrets.token_urlsafe(24),
            target_session_id=target_sid,
            session_ids=session_ids,
            profile=profile,
            candidate_id=candidate_id,
            provider=provider,
            model=model,
            account=account,
            registry_version=registry_version,
            issued_at=now,
            expires_at=expires_at,
        )
        payload: dict[str, Any] = {
            "action": "offer",
            "offer_id": offer.offer_id,
            "session_id": target_sid,
            "profile": profile,
            "candidate_id": offer.candidate_id,
            "model": offer.model,
            "provider": offer.provider,
            "registry_version": offer.registry_version,
            "issued_at": _iso_utc(offer.issued_at),
            "expires_at": _iso_utc(offer.expires_at),
            "scope": "session",
        }
        # Optional sanitized advisory note for coordination with future advisory
        # reasoning metadata (e.g. cache-cost notes) without altering core tool output.
        advisory_note = result.get("desktop_advisory_note")
        if isinstance(advisory_note, str):
            safe_note = _safe_label(advisory_note, max_len=MAX_NOTE_LEN)
            if safe_note:
                payload["note"] = safe_note

        with self._lock:
            if self._closed or any(sid in self._deleted_sessions for sid in session_ids):
                return False
            self._retire_session_offers_locked(session_ids, "superseded")
            self._offers_by_id[offer.offer_id] = offer
            self._offers_by_id.move_to_end(offer.offer_id)
            for sid in session_ids:
                self._active_by_session[sid] = offer.offer_id
            while len(self._offers_by_id) > MAX_ACTIVE_OFFERS:
                oldest_id, _oldest = self._offers_by_id.popitem(last=False)
                for sid in _oldest.session_ids:
                    if self._active_by_session.get(sid) == oldest_id:
                        self._active_by_session.pop(sid, None)
                self._retired_ids[oldest_id] = "evicted"
                self._retired_ids.move_to_end(oldest_id)
                while len(self._retired_ids) > MAX_RETIRED_OFFERS:
                    self._retired_ids.popitem(last=False)

        delivered = not any(sid in self._deleted_sessions for sid in session_ids) and self._emit(target_sid, payload)
        if not delivered:
            with self._lock:
                if offer.offer_id in self._offers_by_id:
                    self._retire_offer_locked(offer.offer_id, "undelivered")
            return False
        return True

    def authorize_apply(
        self,
        params: Mapping[str, Any] | None,
        *,
        session_id: str | None = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        """RPC handler for ``plugin.hermes-switchyard.model_route.authorize_apply``.

        Verifies offer authenticity, authority-scoped session binding, expiry,
        payload agreement, and CURRENT live profile approval constraints before
        authorizing Desktop to issue ``config.set`` with ``--session``.
        """
        clean_sid = _clean_session_id(session_id)
        if not clean_sid:
            return {"ok": False, "authorized": False, "reason": "session_id_required", "clear": False}
        if not isinstance(params, Mapping):
            return {"ok": False, "authorized": False, "reason": "invalid_params", "clear": False}
        offer_id = params.get("offer_id")
        if type(offer_id) is not str or not _OFFER_ID_RE.fullmatch(offer_id):
            return {"ok": False, "authorized": False, "reason": "invalid_offer_id", "clear": True}

        with self._lock:
            if self._closed:
                return {"ok": False, "authorized": False, "reason": "offer_manager_closed", "clear": True}
            offer = self._offers_by_id.get(offer_id)
            retired_reason = self._retired_ids.get(offer_id)

        if offer is None:
            reason = "offer_retired" if retired_reason is not None else "offer_not_found"
            return {"ok": False, "authorized": False, "reason": reason, "clear": True}

        # Never clear another session's active offer on a mismatched session probe.
        if clean_sid not in offer.session_ids:
            return {"ok": False, "authorized": False, "reason": "session_mismatch", "clear": False}

        req_model = params.get("model")
        req_provider = params.get("provider")
        req_version = params.get("registry_version")
        if (
            req_model != offer.model
            or req_provider != offer.provider
            or req_version != offer.registry_version
        ):
            return {"ok": False, "authorized": False, "reason": "offer_payload_mismatch", "clear": False}

        now = self._current_utc()
        if now >= offer.expires_at:
            with self._lock:
                if offer.offer_id in self._offers_by_id:
                    self._retire_offer_locked(offer.offer_id, "expired")
            return {"ok": False, "authorized": False, "reason": "offer_expired", "clear": True}

        valid, fail_reason, live_deadline = self._validate_live_approval(
            candidate_id=offer.candidate_id,
            provider=offer.provider,
            model=offer.model,
            account=offer.account,
            registry_version=offer.registry_version,
            now=now,
        )
        if not valid or live_deadline is None:
            with self._lock:
                if offer.offer_id in self._offers_by_id:
                    self._retire_offer_locked(offer.offer_id, fail_reason or "approval_revoked")
            return {
                "ok": False,
                "authorized": False,
                "reason": fail_reason or "approval_revoked",
                "clear": True,
            }

        effective_expiry = min(offer.expires_at, live_deadline)
        with self._lock:
            if (self._offers_by_id.get(offer_id) is not offer
                    or any(sid in self._deleted_sessions for sid in offer.session_ids)):
                return {"ok": False, "authorized": False, "reason": "offer_retired", "clear": True}
        return {
            "ok": True,
            "authorized": True,
            "offer_id": offer.offer_id,
            "candidate_id": offer.candidate_id,
            "model": offer.model,
            "provider": offer.provider,
            "registry_version": offer.registry_version,
            "expires_at": _iso_utc(effective_expiry),
            "scope": "session",
            "config_set_value": f"{offer.model} --provider {offer.provider} --session",
        }

    def dismiss(
        self,
        params: Mapping[str, Any] | None,
        *,
        session_id: str | None = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        """RPC handler for ``plugin.hermes-switchyard.model_route.dismiss``."""
        clean_sid = _clean_session_id(session_id)
        if not clean_sid:
            return {"ok": False, "dismissed": False, "reason": "session_id_required"}
        if not isinstance(params, Mapping):
            return {"ok": False, "dismissed": False, "reason": "invalid_params"}
        offer_id = params.get("offer_id")
        if type(offer_id) is not str or not _OFFER_ID_RE.fullmatch(offer_id):
            return {"ok": False, "dismissed": False, "reason": "invalid_offer_id"}
        outcome = params.get("outcome")
        if outcome not in ("dismissed", "applied"):
            outcome = "dismissed"

        with self._lock:
            if self._closed:
                return {"ok": True, "dismissed": False, "reason": "offer_manager_closed"}
            offer = self._offers_by_id.get(offer_id)
            if offer is None:
                return {"ok": True, "dismissed": False}
            if clean_sid not in offer.session_ids:
                return {"ok": False, "dismissed": False, "reason": "session_mismatch"}
            self._retire_offer_locked(offer_id, outcome)
            return {"ok": True, "dismissed": True, "outcome": outcome}


def register_desktop_model_route_apply(
    ctx: Any,
    *,
    enabled: bool = False,
    settings_reader: Callable[[str, Any], Any] | None = None,
    deleted_sessions: DeletedSessions | None = None,
) -> tuple[ApprovedModelDesktopOfferManager | None, dict[str, Any]]:
    """Register opt-in Desktop model-route apply RPCs when supported by the host."""
    if enabled is not True:
        return None, {
            "enabled": False,
            "registered": False,
            "scope": "session",
            "reason": "opt_in_disabled",
        }
    emit = getattr(ctx, "emit_to_session", None)
    register_rpc = getattr(ctx, "register_rpc", None)
    if not (callable(emit) and callable(register_rpc)):
        return None, {
            "enabled": True,
            "registered": False,
            "scope": "session",
            "reason": "host_desktop_rpc_seam_unavailable",
        }
    manager = ApprovedModelDesktopOfferManager(ctx, settings_reader=settings_reader, deleted_sessions=deleted_sessions)
    try:
        register_rpc(RPC_AUTHORIZE_APPLY, manager.authorize_apply)
        register_rpc(RPC_DISMISS, manager.dismiss)
    except Exception:  # fail closed on incompatible host RPC seam
        manager.close()
        return None, {
            "enabled": True,
            "registered": False,
            "scope": "session",
            "reason": "host_desktop_rpc_registration_failed",
        }
    on_unload = getattr(ctx, "on_unload", None)
    if callable(on_unload):
        with contextlib.suppress(Exception):
            on_unload(manager.close)
    return manager, {
        "enabled": True,
        "registered": True,
        "event": DESKTOP_MODEL_ROUTE_WIRE_EVENT,
        "rpc_methods": [RPC_AUTHORIZE_APPLY_WIRE, RPC_DISMISS_WIRE],
        "scope": "session",
        "reason": None,
    }
