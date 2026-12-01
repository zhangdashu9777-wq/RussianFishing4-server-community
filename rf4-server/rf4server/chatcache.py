"""Process-local chat cache, pruned at each server-local clock hour.

No offline replay or client-side history deletion is implied by this cache.
Request replay protection has a separate lifetime and is never pruned here.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import threading
import time


RETENTION_SECONDS = 2 * 60 * 60


def next_hour(now: float) -> float:
    return (datetime.fromtimestamp(now).replace(minute=0, second=0, microsecond=0)
            + timedelta(hours=1)).timestamp()


@dataclass(frozen=True)
class Entry:
    received_at: float
    payload: bytes
    userid: int | None
    place: str | None


class ChatCache:
    def __init__(self):
        self._lock = threading.Lock()
        self._entries: list[Entry] = []
        self._closed = False
        self._stop = threading.Event()
        self._worker: threading.Thread | None = None

    def append(self, payload: bytes, *, userid: int | None = None,
               place: str | None = None) -> None:
        with self._lock:
            if not self._closed:
                self._entries.append(Entry(time.time(), bytes(payload), userid, place))

    def snapshot(self, *, userid: int, place: str) -> tuple[Entry, ...]:
        """Apply the original delivery scope even to diagnostic readers."""
        with self._lock:
            return tuple(e for e in self._entries
                         if (e.userid is None or e.userid == userid)
                         and (e.place is None or e.place == place))

    def prune(self, now: float) -> int:
        cutoff = now - RETENTION_SECONDS
        with self._lock:
            before = len(self._entries)
            self._entries = [e for e in self._entries if e.received_at >= cutoff]
            return before - len(self._entries)

    def _run(self) -> None:
        due = next_hour(time.time())
        while not self._stop.is_set():
            now = time.time()
            if now >= due:
                self.prune(now)
                due = next_hour(now)
            # Recheck wall time after clock adjustments; idle servers also prune.
            if self._stop.wait(min(60.0, max(0.0, due - now))):
                break

    def start(self) -> None:
        if self._worker is None:
            self._worker = threading.Thread(target=self._run,
                                            name="chat-cache-cleanup", daemon=True)
            self._worker.start()

    def close(self) -> None:
        self._stop.set()
        if self._worker is not None:
            self._worker.join(timeout=2.0)
        with self._lock:
            self._closed = True
            self._entries.clear()
