"""Bounded off-path daemon worker pool for small Jev decisions.

Callers submit work under a local key and later poll it without waiting. A full
queue drops the new work, and a failed, cancelled, expired, or unfinished
decision reads as "no decision", so callers always keep stock behavior. Workers
are daemon threads so in-flight network calls never stall interpreter exit.
"""

from __future__ import annotations

import contextvars
import functools
import queue
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Hashable
from concurrent.futures import Future
from typing import Any

_COUNTERS = ("submitted", "dropped_full", "ready_hits", "not_ready_misses", "errors")


class AsyncDecisionService:
    """Run at most ``max_pending`` queued+active decisions on lazy daemon threads."""

    def __init__(
        self,
        *,
        max_workers: int = 2,
        max_pending: int = 8,
        max_entries: int = 64,
        ttl_seconds: float = 120.0,
    ) -> None:
        self._max_workers = max(1, int(max_workers))
        self._max_pending = max(1, int(max_pending))
        self._max_entries = max(1, int(max_entries))
        self._ttl = float(ttl_seconds)
        self._lock = threading.Lock()
        self._closed = False
        self._in_flight = 0  # counts every queued (including cancelled) and running item
        self._queue: queue.SimpleQueue[Future[Any] | None] = queue.SimpleQueue()
        self._queued_calls: dict[Future[Any], Callable[[], Any]] = {}
        self._workers: list[threading.Thread] = []
        self._entries: OrderedDict[Hashable, tuple[Future[Any], float, dict[str, Any]]] = OrderedDict()
        self._counts = dict.fromkeys(_COUNTERS, 0)

    def _evict(self, now: float) -> None:
        for key in [k for k, (_, at, _) in self._entries.items() if now - at > self._ttl]:
            self._cancel_locked(self._entries.pop(key)[0])
        while len(self._entries) > self._max_entries:
            self._cancel_locked(self._entries.popitem(last=False)[1][0])

    def _cancel_locked(self, future: Future[Any]) -> None:
        self._queued_calls.pop(future, None)
        future.cancel()

    def _worker_loop(self) -> None:
        while True:
            future = self._queue.get()
            if future is None:
                return
            with self._lock:
                fn = self._queued_calls.pop(future, None)
            try:
                if not future.set_running_or_notify_cancel():
                    continue
                try:
                    # A cancelled entry loses its callable before the worker sees it.
                    assert fn is not None
                    future.set_result(fn())
                except BaseException as exc:  # stored on Future, never leaked
                    future.set_exception(exc)
            finally:
                # Drop strong references to the captured Context / secret scope
                # before blocking idle on the next queue.get().
                future = None
                fn = None
                with self._lock:
                    self._in_flight = max(0, self._in_flight - 1)

    def _ensure_workers_locked(self) -> None:
        if len(self._workers) >= self._max_workers:
            return
        idx = len(self._workers)
        worker = threading.Thread(
            target=self._worker_loop,
            name=f"switchyard-async-{idx}",
            daemon=True,
        )
        self._workers.append(worker)
        worker.start()

    def submit(self, key: Hashable, fn: Callable[[], Any], *, metadata: dict[str, Any] | None = None) -> bool:
        """Queue ``fn`` without blocking; return False when the work was dropped."""
        with self._lock:
            now = time.monotonic()
            self._evict(now)
            if self._closed or self._in_flight >= self._max_pending:
                self._counts["dropped_full"] += 1
                return False
            self._ensure_workers_locked()
            future: Future[Any] = Future()
            previous = self._entries.pop(key, None)
            if previous is not None:
                self._cancel_locked(previous[0])
            self._entries[key] = (future, now, dict(metadata or {}))
            self._in_flight += 1
            self._counts["submitted"] += 1
            ctx = contextvars.copy_context()
            self._queued_calls[future] = functools.partial(ctx.run, fn)
            self._evict(now)
            self._queue.put(future)
            return True

    def pop_ready(self, key: Hashable) -> tuple[Any, dict[str, Any]] | None:
        """Return ``(value, metadata)`` for finished work; never waits."""
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            future, at, metadata = entry
            if not future.done():
                self._counts["not_ready_misses"] += 1
                return None
            self._entries.pop(key)
            if future.cancelled() or future.exception() is not None or time.monotonic() - at > self._ttl:
                self._counts["errors"] += 1
                return None
            self._counts["ready_hits"] += 1
            return future.result(), metadata

    def active(self, key: Hashable) -> bool:
        """True while ``key`` is queued, running, or finished successfully within the TTL."""
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return False
            future, at, _ = entry
            if future.cancelled() or time.monotonic() - at > self._ttl:
                return False
            return not future.done() or future.exception() is None

    def peek_ready_or_status(
        self, key: Hashable
    ) -> tuple[str, Any, dict[str, Any] | None]:
        """Inspect ``key`` without waiting or consuming a ready decision.

        Returns ``(status, value, metadata)`` where ``status`` is one of
        ``"ready"``, ``"pending"``, ``"error"``, ``"expired"``, or ``"absent"``.
        """
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return "absent", None, None
            future, at, metadata = entry
            if not future.done():
                self._counts["not_ready_misses"] += 1
                return "pending", None, None
            if future.cancelled() or future.exception() is not None:
                self._entries.pop(key)
                self._counts["errors"] += 1
                return "error", None, metadata
            if time.monotonic() - at > self._ttl:
                self._entries.pop(key)
                self._counts["errors"] += 1
                return "expired", None, None
            self._counts["ready_hits"] += 1
            return "ready", future.result(), metadata

    def peek_ready(self, key: Hashable) -> tuple[Any, dict[str, Any]] | None:
        """Like :meth:`pop_ready`, but leaves a finished decision for later readers."""
        status, value, metadata = self.peek_ready_or_status(key)
        if status == "ready" and metadata is not None:
            return value, metadata
        return None

    def stats(self) -> dict[str, int]:
        with self._lock:
            counts = dict(self._counts)
            counts["pending"] = self._in_flight
            return counts

    def cancel_where(self, predicate: Callable[[Hashable], bool]) -> int:
        """Cancel and drop queued or finished entries matching *predicate*."""
        removed = 0
        with self._lock:
            for key in [k for k in self._entries if predicate(k)]:
                self._cancel_locked(self._entries.pop(key)[0])
                removed += 1
        return removed

    def shutdown(self) -> None:
        """Cancel queued work and stop workers without waiting for running calls."""
        with self._lock:
            self._closed = True
            for future, _, _ in self._entries.values():
                self._cancel_locked(future)
            self._entries.clear()
            workers = len(self._workers)
            self._workers.clear()
        for _ in range(workers):
            self._queue.put(None)
