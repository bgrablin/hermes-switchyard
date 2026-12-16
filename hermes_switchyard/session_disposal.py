"""Observe committed Hermes session deletions within the receiving profile."""

from __future__ import annotations

import hashlib
import secrets
import threading
from collections.abc import Callable, Container, Sequence
from typing import Any

GENUINE_DELETE_REASONS = frozenset({"delete", "empty_sweep", "prune", "profile_repair"})
_MISSING = object()


class DeletedSessions:
    """Remember revoked sessions by fingerprint for this plugin instance's lifetime."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._key = secrets.token_bytes(32)
        self._fingerprints: set[bytes] = set()

    def _fingerprint(self, session_id: str) -> bytes:
        return hashlib.blake2b(session_id.encode("utf-8", "surrogatepass"), key=self._key, digest_size=32).digest()

    def __contains__(self, session_id: str | None) -> bool:
        with self._lock:
            return (
                bool(self._fingerprints) and isinstance(session_id, str)
                and self._fingerprint(session_id) in self._fingerprints
            )

    def update(self, session_ids: frozenset[str]) -> None:
        fingerprints = {self._fingerprint(session_id) for session_id in session_ids}
        with self._lock:
            self._fingerprints.update(fingerprints)

    def commit_if_live(self, session_id: str, commit: Callable[[], None]) -> bool:
        """Serialize a short in-memory change with revocation. The caller already holds its state lock."""
        fingerprint = self._fingerprint(session_id)
        with self._lock:
            if fingerprint in self._fingerprints:
                return False
            commit()
            return True


def scope_matches_sessions(scope: Any, session_ids: Container[str]) -> bool:
    """Match a captured turn by its owning session ID."""
    return (
        isinstance(scope, tuple) and len(scope) >= 2 and scope[0] in ("session", "task")
        and bool(scope[1]) and scope[1] in session_ids
    )


def _valid_session_id(value: Any) -> bool:
    return type(value) is str and bool(value) and value == value.strip() and value.isprintable() and value != "_default"


def parse_session_delete_event(
    *,
    session_id: Any = None,
    reason: Any = None,
    deleted_ids: Any = _MISSING,
    profile: Any = None,
    registered_profile: str | None = None,
) -> frozenset[str]:
    """Return the verified IDs carried by Hermes' post-commit hook."""
    if registered_profile is None or type(profile) is not str or profile != registered_profile:
        return frozenset()
    if type(reason) is not str or reason not in GENUINE_DELETE_REASONS or not _valid_session_id(session_id):
        return frozenset()
    if deleted_ids is _MISSING:
        return frozenset({session_id})
    if type(deleted_ids) is not list or not all(map(_valid_session_id, deleted_ids)):
        return frozenset()
    targets = frozenset(deleted_ids)
    return targets if session_id in targets else frozenset()


def build_session_delete_hook(
    disposers: Sequence[Callable[[frozenset[str]], None]],
    *,
    registered_profile: str | None,
    deleted_sessions: DeletedSessions | None = None,
) -> Callable[..., None]:
    """Build a fail-open observer for already registered components."""
    active_disposers = tuple(disposers)

    def on_session_delete(**kwargs: Any) -> None:
        targets = parse_session_delete_event(
            session_id=kwargs.get("session_id"), reason=kwargs.get("reason"),
            deleted_ids=kwargs.get("deleted_ids", _MISSING), profile=kwargs.get("profile"),
            registered_profile=registered_profile,
        )
        if not targets:
            return
        if deleted_sessions is not None:
            deleted_sessions.update(targets)
        for dispose in active_disposers:
            try:
                dispose(targets)
            except Exception:
                # Continue disposing the other features if one fails.
                continue

    return on_session_delete
