"""A cache that keeps answering while its entries are brought up to date.

The site's analysis queries change only when an analysis build lands (every 15 minutes), but a
cache that drops everything at that moment makes the next visitor wait for the database on
every question at once. This one keeps each entry with the version it was computed for (the
build it read). An entry from an earlier version is still returned, for up to `max_stale_s`,
while a background refresher recomputes it; so a visitor waits for the database only on a
question nobody has asked lately.

Plain Python, no Streamlit or pandas: app/common.py wraps it around its queries, and
tests/test_stale_cache.py exercises it on its own. Safe to use from several threads.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Hashable
from dataclasses import dataclass
from typing import Any

_MISSING = object()


@dataclass
class _Entry:
    extra: Any = None  # whatever the owner needs to compute the entry again
    version: Any = None
    value: Any = _MISSING
    stored_at: float = 0.0
    used_at: float = 0.0
    size: int = 0  # of the value, as size_of gives it
    tried: Any = None  # the version a refresh last failed for, so it isn't retried in a loop


class StaleCache:
    def __init__(
        self,
        max_entries: int = 3000,
        max_stale_s: float = 40 * 60,
        max_unused_s: float = 24 * 3600,
        clock: Callable[[], float] = time.time,
        max_size: int | None = None,
        size_of: Callable[[Any], int] | None = None,
    ) -> None:
        """max_size, with size_of (the size of one value, in bytes say), bounds the values
        kept in total as max_entries bounds their number: over either, the least recently used
        go first."""
        self.max_entries = max_entries
        self.max_stale_s = max_stale_s
        self.max_unused_s = max_unused_s
        self.max_size = max_size
        self._size_of = size_of
        self._clock = clock
        self._entries: dict[Hashable, _Entry] = {}
        self._lock = threading.Lock()
        self._computing: dict[Hashable, threading.Lock] = {}

    def get(self, key: Hashable, version: Any) -> tuple[Any, bool] | None:
        """(value, is_current) for a key asked for by a visitor, or None when there is nothing
        to return: never computed, or computed for another version too long ago to show. Notes
        the use, which keeps the entry in the cache and near the front of the refresher's list."""
        now = self._clock()
        with self._lock:
            e = self._entries.get(key)
            if e is None or e.value is _MISSING:
                return None
            current = e.version == version
            if not current and now - e.stored_at > self.max_stale_s:
                return None
            e.used_at = now
            return e.value, current

    def put(self, key: Hashable, version: Any, value: Any, extra: Any = None) -> None:
        """Store a value computed for `version`. A new key counts as used now; an existing one
        keeps its last use (a refresh is not a visitor)."""
        now = self._clock()
        size = self._size_of(value) if self._size_of else 0  # measured outside the lock
        with self._lock:
            e = self._entries.get(key)
            if e is None:
                e = self._entries[key] = _Entry(used_at=now)
            e.version, e.value, e.stored_at, e.tried, e.size = version, value, now, None, size
            if extra is not None:
                e.extra = extra
            self._trim()

    def remember(self, key: Hashable, extra: Any, used_at: float) -> None:
        """Add a key with no value yet (from the list saved before a restart), so the refresher
        computes it before anyone asks."""
        with self._lock:
            if key not in self._entries:
                self._entries[key] = _Entry(extra=extra, used_at=used_at)
                self._trim()

    def failed(self, key: Hashable, version: Any) -> None:
        """A refresh for `version` failed: leave the entry as it is and don't list it again
        until the version changes."""
        with self._lock:
            e = self._entries.get(key)
            if e is not None:
                e.tried = version

    def outdated(
        self, version: Any, limit: int | None = None, used_since: float | None = None
    ) -> list[tuple[Hashable, Any]]:
        """(key, extra) of the entries to bring up to `version`: those without a value or with
        one from another version, most recently used first; with used_since, only those a
        visitor has asked for since that time. Entries nobody has used for `max_unused_s` are
        dropped instead."""
        now = self._clock()
        with self._lock:
            for key in [k for k, e in self._entries.items() if now - e.used_at > self.max_unused_s]:
                del self._entries[key]
            todo = [
                (e.used_at, key, e.extra)
                for key, e in self._entries.items()
                if (e.value is _MISSING or e.version != version)
                and e.tried != version
                and (used_since is None or e.used_at >= used_since)
            ]
        todo.sort(key=lambda t: -t[0])
        return [(key, extra) for _, key, extra in todo[:limit]]

    def used(self) -> list[tuple[Hashable, Any, float]]:
        """(key, extra, last used) of every entry, for saving across a restart."""
        with self._lock:
            return [(k, e.extra, e.used_at) for k, e in self._entries.items()]

    def computing(self, key: Hashable) -> threading.Lock:
        """A lock per key: hold it while computing a missing entry, and look again once you
        have it, so two visitors asking the same new question run it once."""
        with self._lock:
            if len(self._computing) > 4 * self.max_entries:  # locks of long-gone keys
                self._computing = {k: v for k, v in self._computing.items() if v.locked()}
            return self._computing.setdefault(key, threading.Lock())

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        return len(self._entries)

    def size(self) -> int:
        """The values kept, in size_of's units."""
        with self._lock:
            return sum(e.size for e in self._entries.values())

    def _trim(self) -> None:
        """Over a limit: drop the least recently used (called with the lock held)."""
        extra = len(self._entries) - self.max_entries
        over = sum(e.size for e in self._entries.values()) - self.max_size if self.max_size else 0
        if extra <= 0 and over <= 0:
            return
        for key, e in sorted(self._entries.items(), key=lambda kv: kv[1].used_at):
            if extra <= 0 and over <= 0:
                break
            extra -= 1
            over -= e.size
            del self._entries[key]
