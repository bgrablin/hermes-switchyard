"""Bounded off-path executor for small Jev decisions.

Callers submit work under a local key and later poll it without waiting. A full
queue drops the new work, and a failed, cancelled, expired, or unfinished
decision reads as "no decision", so callers always keep stock behavior.
"""

from __future__ import annotations

import atexit
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Hashable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

_COUNTERS = ("submitted", "dropped_full", "ready_hits", "not_ready_misses", "errors")


class AsyncDecisionService:
    """Run at most ``max_pending`` decisions on a small lazily created pool."""

    def __init__(
        self,
        *,
        max_workers: int = 2,
        max_pending: int = 8,
        max_entries: int = 64,
        ttl_seconds: float = 120.0,
    ) -> None:
        self._max_workers = max_workers
        self._max_pending = max_pending
        self._max_entries = max_entries
        self._ttl = ttl_seconds
        self._lock = threading.Lock()
        self._executor: ThreadPoolExecutor | None = None
        self._exit_hook = False
        self._entries: OrderedDict[Hashable, tuple[Future, float, dict[str, Any]]] = OrderedDict()
        self._counts = dict.fromkeys(_COUNTERS, 0)

    def _evict(self, now: float) -> None:
        for key in [k for k, (_, at, _) in self._entries.items() if now - at > self._ttl]:
            self._entries.pop(key)[0].cancel()
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)[1][0].cancel()

    def submit(self, key: Hashable, fn: Callable[[], Any], *, metadata: dict[str, Any] | None = None) -> bool:
        """Queue ``fn`` without blocking; return False when the work was dropped."""
        with self._lock:
            now = time.monotonic()
            self._evict(now)
            if sum(1 for future, _, _ in self._entries.values() if not future.done()) >= self._max_pending:
                self._counts["dropped_full"] += 1
                return False
            try:
                if self._executor is None:
                    self._executor = ThreadPoolExecutor(
                        max_workers=self._max_workers, thread_name_prefix="switchyard-async"
                    )
                    if not self._exit_hook:
                        atexit.register(self.shutdown)
                        self._exit_hook = True
                future = self._executor.submit(fn)
            except RuntimeError:  # interpreter or pool shutting down
                self._counts["dropped_full"] += 1
                return False
            previous = self._entries.pop(key, None)
            if previous is not None:
                previous[0].cancel()
            self._entries[key] = (future, now, dict(metadata or {}))
            self._counts["submitted"] += 1
            self._evict(now)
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

    def stats(self) -> dict[str, int]:
        with self._lock:
            counts = dict(self._counts)
            counts["pending"] = sum(1 for future, _, _ in self._entries.values() if not future.done())
            return counts

    def shutdown(self) -> None:
        """Cancel queued work and release the pool without waiting for running calls."""
        with self._lock:
            executor, self._executor = self._executor, None
            for future, _, _ in self._entries.values():
                future.cancel()
            self._entries.clear()
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)
