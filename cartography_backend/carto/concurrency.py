"""Small concurrency primitives used by the control plane and query builder."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from typing import Callable, Iterable, Iterator, TypeVar

T = TypeVar("T")
R = TypeVar("R")


class KeyedLocks:
    """One independent lock per key.

    Correction serialization is per street corner, never a single global
    correction lock.  Unrelated corners and unrelated cells can therefore
    make progress concurrently.
    """

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}

    def lock_for(self, key: str) -> threading.Lock:
        with self._guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._locks[key] = lock
            return lock

    @contextmanager
    def acquire(self, key: str, timeout: float | None = None) -> Iterator[None]:
        lock = self.lock_for(key)
        if timeout is None:
            lock.acquire()
            try:
                yield
            finally:
                lock.release()
        else:
            if not lock.acquire(timeout=timeout):
                raise TimeoutError(f"timed out waiting for key lock {key!r}")
            try:
                yield
            finally:
                lock.release()


def parallel_map(items: Iterable[T], worker: Callable[[T], R], max_workers: int | None = None) -> list[R]:
    """Run independent read/query tasks in parallel and preserve input order."""
    items = list(items)
    if not items:
        return []
    if max_workers is None:
        max_workers = min(8, max(1, len(items)))
    results: list[R | None] = [None] * len(items)
    with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="carto-query") as pool:
        futures = {pool.submit(worker, item): index for index, item in enumerate(items)}
        for future in as_completed(futures):
            index = futures[future]
            results[index] = future.result()
    return [result for result in results if result is not None]  # type: ignore[return-value]
