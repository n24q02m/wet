"""Two-tier TTL cache for web operations (search, extract, crawl, map).

Reads go through a small in-memory LRU (L1) first and fall back to SQLite
(L2), which persists across restarts. Writes go to both tiers, and an L2 hit
is promoted into L1. L1 is bounded by entry count and by content size, and
has its own lock; a re-entrant lock serializes access to the shared SQLite
connection, and WAL mode keeps reads persistence-friendly.

Cache entries expire based on a TTL per action type, or a TTL the caller
picks per entry (``ttl_override``). Search picks it per query intent from
``INTENT_TTLS``: news goes stale in minutes, a paper or a docs page lasts a
week. The TTL is folded into ``expires_at`` when the row is written, so the
schema carries no intent column and stays readable by older versions.

Cache is transparent — callers use ``get``/``set`` and the cache handles
expiry automatically. Old entries are purged periodically, once they are
past the stale-while-revalidate window as well.

Cache entries are namespaced per caller: the key folds in the caller's
``sub`` namespace (mode-3 isolation, spec §4 Q2), so one process serving
N users never leaks results across callers. Content snapshots are kept
per ``(sub, url)`` rather than per URL alone.

L1 lives in one process. A ``clear`` run by another process on the same
file reaches this process's L1 only when the entry's TTL ends.
"""

import hashlib
import json
import sqlite3
import sys
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from threading import Lock, RLock

from loguru import logger

# TTL per search intent (seconds). One table: search picks the entry's TTL
# from the query's intent, research caches like an academic query.
INTENT_TTLS: dict[str, int] = {
    "news": 300,  # 5 minutes
    "lookup": 3600,  # 1 hour
    "howto": 21600,  # 6 hours
    "comparison": 21600,  # 6 hours
    "academic": 604800,  # 1 week
    "docs": 604800,  # 1 week
}

# A query with an explicit recency filter never caches longer than this.
TIME_FILTERED_TTL = 300

# Default TTL per action (seconds)
_DEFAULT_TTLS: dict[str, int] = {
    "search": INTENT_TTLS["lookup"],
    "research": INTENT_TTLS["lookup"],
    "extract": 86400,  # 1 day
    "crawl": 86400,  # 1 day
    "map": 86400,  # 1 day
}

# Purge expired entries every N operations
_PURGE_INTERVAL = 50

# Snapshots kept per URL for change tracking (extract action="diff")
_SNAPSHOT_RETENTION = 5

# L1 bounds: entry count and total content size.
_L1_MAX_ENTRIES = 128
_L1_MAX_BYTES = 8 * 1024 * 1024

# L1 hits are counted in memory and written to ``hit_count`` in one batch
# once this many are pending (and on set, purge, stats and close).
_HIT_FLUSH_BATCH = 32


def ttl_for_intent(*intents: str, time_range: str | None = None) -> int:
    """TTL for a search classified as ``intents`` (the shortest one wins).

    An unknown or missing intent caches like a lookup. A ``time_range``
    filter caps the TTL at ``TIME_FILTERED_TTL``.
    """
    lookup = INTENT_TTLS["lookup"]
    ttl = min((INTENT_TTLS.get(intent, lookup) for intent in intents), default=lookup)
    return min(ttl, TIME_FILTERED_TTL) if time_range else ttl


def _wall_clock() -> float:
    # Resolved on every call so tests that patch ``wet.cache.time`` still
    # steer a cache built without an explicit clock.
    return time.time()


def _cache_key(action: str, params: dict, sub: str = "default") -> str:
    """Generate a deterministic cache key from caller namespace + action + params.

    The ``sub`` namespace is folded into the hashed dict (mode-3 isolation,
    spec §4 Q2) instead of concatenated onto the payload, so params of a
    different shape can never collide across namespaces.
    """
    # Sort keys for deterministic hashing
    raw = json.dumps(
        {"action": action, "sub": sub, "params": params},
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(raw.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class _L1Entry:
    content: str
    created_at: float
    expires_at: float
    action: str
    sub: str
    size: int

    def within_stale_window(self, now: float) -> bool:
        return self.expires_at + (self.expires_at - self.created_at) > now


class _MemoryLRU:
    """Size-bounded, thread-safe LRU of cache entries (the L1 tier)."""

    def __init__(self, max_entries: int, max_bytes: int) -> None:
        self._max_entries = max(0, max_entries)
        self._max_bytes = max(0, max_bytes)
        self._entries: OrderedDict[str, _L1Entry] = OrderedDict()
        self._lock = Lock()
        self.nbytes = 0

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def keys(self) -> list[str]:
        with self._lock:
            return list(self._entries)

    def get(self, key: str) -> _L1Entry | None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                self._entries.move_to_end(key)
            return entry

    def put(self, key: str, entry: _L1Entry) -> None:
        with self._lock:
            old = self._entries.pop(key, None)
            if old is not None:
                self.nbytes -= old.size
            if (
                self._max_entries == 0
                or self._max_bytes == 0
                or entry.size > self._max_bytes
            ):
                return
            self._entries[key] = entry
            self.nbytes += entry.size
            while (
                len(self._entries) > self._max_entries or self.nbytes > self._max_bytes
            ):
                _, evicted = self._entries.popitem(last=False)
                self.nbytes -= evicted.size

    def discard_where(self, predicate: Callable[[_L1Entry], bool]) -> None:
        with self._lock:
            for key in [k for k, e in self._entries.items() if predicate(e)]:
                self.nbytes -= self._entries.pop(key).size


class WebCache:
    """Two-tier TTL cache: in-memory LRU over SQLite."""

    def __init__(
        self,
        db_path: Path,
        ttls: dict[str, int] | None = None,
        *,
        l1_max_entries: int = _L1_MAX_ENTRIES,
        l1_max_bytes: int = _L1_MAX_BYTES,
        clock: Callable[[], float] | None = None,
    ):
        self._db_path = db_path
        self._ttls = {**_DEFAULT_TTLS, **(ttls or {})}
        self._op_count = 0
        self._lock = RLock()
        self._clock = clock or _wall_clock
        self._l1 = _MemoryLRU(l1_max_entries, l1_max_bytes)
        self._hits_lock = Lock()
        self._pending_hits: dict[str, int] = {}
        self._pending_total = 0

        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA synchronous = NORMAL")
        self._conn.execute("PRAGMA busy_timeout = 5000")
        self._conn.execute("PRAGMA mmap_size = 268435456")  # 256MB mmap
        self._conn.execute("PRAGMA temp_store = MEMORY")
        self._conn.execute("PRAGMA cache_size = -64000")  # 64MB cache (KB)

        try:
            self._create_tables()
        except Exception:
            self._conn.close()
            raise
        logger.debug(f"WebCache initialized at {db_path}")

    def _create_tables(self) -> None:
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS web_cache (
                key TEXT PRIMARY KEY,
                action TEXT NOT NULL,
                params TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                hit_count INTEGER NOT NULL DEFAULT 0,
                sub TEXT NOT NULL DEFAULT 'default'
            )
        """)
        self._conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_web_cache_expires
            ON web_cache(expires_at)
        """)
        self._conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_web_cache_action
            ON web_cache(action)
        """)
        # Append-only, unlike ``web_cache``'s INSERT OR REPLACE — a fresh
        # extract must not overwrite the prior fetch, or there is nothing
        # left to diff against.
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT NOT NULL,
                fetched_at REAL NOT NULL,
                content TEXT NOT NULL,
                sub TEXT NOT NULL DEFAULT 'default'
            )
        """)
        self._conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_snapshots_url_fetched
            ON snapshots(url, fetched_at DESC)
        """)
        # Legacy caches pre-date per-caller namespacing (mode-3 isolation,
        # spec §4 Q2) and lack the ``sub`` column; fresh tables carry it in
        # the DDL above.
        for table in ("web_cache", "snapshots"):
            self._add_sub_column(table)
        self._conn.commit()

    def _columns(self, table: str) -> set[str]:
        return {row[1] for row in self._conn.execute(f"PRAGMA table_info({table})")}

    def _add_sub_column(self, table: str) -> None:
        """Add ``sub`` to a legacy table, only when it is missing.

        Another process can add the column between the check and the
        ALTER; the duplicate-column error is then expected. Any other
        failure leaves the column missing and is raised.
        """
        if "sub" in self._columns(table):
            return
        try:
            self._conn.execute(
                f"ALTER TABLE {table} ADD COLUMN sub TEXT NOT NULL DEFAULT 'default'"
            )
            self._conn.commit()
        except sqlite3.OperationalError:
            if "sub" not in self._columns(table):
                raise
            return
        logger.debug("Migrated cache table: added sub column")

    # -- hit accounting ---------------------------------------------------

    def _count_hit(self, key: str) -> None:
        """Record an L1 hit; write the batch out once it is full."""
        with self._hits_lock:
            self._pending_hits[key] = self._pending_hits.get(key, 0) + 1
            self._pending_total += 1
            full = self._pending_total >= _HIT_FLUSH_BATCH
        if full:
            with self._lock:
                self._flush_hits()

    def _flush_hits(self) -> None:
        """Write pending L1 hits to ``hit_count``. Caller holds ``_lock``."""
        with self._hits_lock:
            pending = self._pending_hits
            self._pending_hits = {}
            self._pending_total = 0
        if pending:
            self._conn.executemany(
                "UPDATE web_cache SET hit_count = hit_count + ? WHERE key = ?",
                [(count, key) for key, count in pending.items()],
            )
            self._conn.commit()

    # -- reads ------------------------------------------------------------

    def _promote(
        self, key: str, action: str, sub: str, row: sqlite3.Row | tuple
    ) -> None:
        content, created_at, expires_at = row[0], row[1], row[2]
        self._l1.put(
            key,
            _L1Entry(
                content=content,
                created_at=created_at,
                expires_at=expires_at,
                action=action,
                sub=sub,
                size=sys.getsizeof(content),
            ),
        )

    def _get_fresh(
        self, action: str, params: dict, sub: str
    ) -> tuple[str, str, float, float] | None:
        """``(key, content, created_at, now)`` of an unexpired entry, or None."""
        key = _cache_key(action, params, sub)
        now = self._clock()

        entry = self._l1.get(key)
        if entry is not None and entry.expires_at > now:
            self._count_hit(key)
            logger.debug(f"Cache HIT (memory): {action} ({key[:12]}...)")
            return key, entry.content, entry.created_at, now

        # One connection is shared by asyncio worker threads, so the update
        # and transaction close must remain one serialized operation. The
        # promotion stays under the lock too: a set() or clear() landing
        # between the read and the promotion would otherwise be undone in L1.
        with self._lock:
            row = self._conn.execute(
                "UPDATE web_cache SET hit_count = hit_count + 1 WHERE key = ? AND expires_at > ? RETURNING content, created_at, expires_at",
                (key, now),
            ).fetchone()
            self._conn.commit()
            if row:
                self._promote(key, action, sub, row)

        if row:
            logger.debug(f"Cache HIT: {action} ({key[:12]}...)")
            return key, row["content"], row["created_at"], now

        logger.debug(f"Cache MISS: {action} ({key[:12]}...)")
        return None

    def get(self, action: str, params: dict, sub: str = "default") -> str | None:
        """Get cached result if exists and not expired (within ``sub``)."""
        hit = self._get_fresh(action, params, sub)
        return None if hit is None else hit[1]

    def get_with_age(
        self, action: str, params: dict, sub: str = "default"
    ) -> tuple[str, int] | None:
        """Like ``get`` but also returns ``cache_age_seconds`` (now - created_at).

        Returns ``None`` on miss or expiry. Used by callers that want to
        derive a freshness signal from the cache age.
        """
        hit = self._get_fresh(action, params, sub)
        if hit is None:
            return None
        _, content, created_at, now = hit
        return content, max(0, int(now - created_at))

    def get_stale_with_age(
        self, action: str, params: dict, sub: str = "default"
    ) -> tuple[str, int] | None:
        """Serve a TTL-expired entry for stale-while-revalidate reads.

        Returns ``(content, age)`` even when ``expires_at`` has passed, as
        long as the entry is still within the stale window (one extra TTL
        past expiry, so total staleness never exceeds 2x the entry's own
        TTL); ``None`` on miss or once the stale window is exhausted. The
        caller decides freshness: the existing per-result freshness signal
        already flags ``"stale"`` once ``age > ttl / 2``.
        """
        key = _cache_key(action, params, sub)
        now = self._clock()

        entry = self._l1.get(key)
        if entry is not None and entry.within_stale_window(now):
            age = max(0, int(now - entry.created_at))
            logger.debug(f"Cache STALE-HIT (memory): {action} ({key[:12]}...)")
            return entry.content, age

        with self._lock:
            row = self._conn.execute(
                """SELECT content, created_at, expires_at FROM web_cache
                   WHERE key = ? AND expires_at + (expires_at - created_at) > ?""",
                (key, now),
            ).fetchone()
            # Promoted under the lock, as in _get_fresh.
            if row is not None:
                self._promote(key, action, sub, row)
        if row is None:
            logger.debug(f"Cache STALE-MISS: {action} ({key[:12]}...)")
            return None

        age = max(0, int(now - row["created_at"]))
        logger.debug(f"Cache STALE-HIT: {action} ({key[:12]}...) age={age}s")
        return row["content"], age

    # -- writes -----------------------------------------------------------

    def set(
        self,
        action: str,
        params: dict,
        content: str,
        ttl_override: int | None = None,
        sub: str = "default",
    ) -> None:
        """Store result in both tiers with TTL.

        ``ttl_override`` lets callers pin a custom TTL (e.g. the per-intent
        TTL of a search) without mutating the per-action defaults shared by
        all callers. The entry is stored under the caller's ``sub``
        namespace; the persisted ``params`` column keeps the original params
        JSON, not the sub-wrapped key payload.
        """
        key = _cache_key(action, params, sub)
        now = self._clock()
        ttl = ttl_override if ttl_override is not None else self._ttls.get(action, 3600)
        expires_at = now + ttl

        with self._lock:
            # Pending L1 hits belong to the row being replaced.
            self._flush_hits()
            self._conn.execute(
                """INSERT OR REPLACE INTO web_cache
                   (key, action, params, content, created_at, expires_at, hit_count, sub)
                   VALUES (?, ?, ?, ?, ?, ?, 0, ?)""",
                (
                    key,
                    action,
                    json.dumps(params, sort_keys=True),
                    content,
                    now,
                    expires_at,
                    sub,
                ),
            )
            self._conn.commit()
            self._promote(key, action, sub, (content, now, expires_at))

            self._op_count += 1
            if self._op_count >= _PURGE_INTERVAL:
                self._purge_expired()
                self._op_count = 0

        logger.debug(f"Cache SET: {action} ({key[:12]}...) TTL={ttl}s")

    def record_snapshot(self, url: str, content: str, sub: str = "default") -> None:
        """Append a content snapshot for ``(sub, url)``, pruning to the last N.

        Unlike ``set()``, this never overwrites — each call adds a new row so
        ``latest_snapshots`` has history to diff against. Retention keeps at
        most ``_SNAPSHOT_RETENTION`` rows per ``(sub, url)`` pair.
        """
        now = self._clock()
        with self._lock:
            self._conn.execute(
                "INSERT INTO snapshots (url, fetched_at, content, sub) "
                "VALUES (?, ?, ?, ?)",
                (url, now, content, sub),
            )
            self._conn.execute(
                """
                DELETE FROM snapshots
                WHERE sub = ? AND url = ? AND id NOT IN (
                    SELECT id FROM snapshots
                    WHERE sub = ? AND url = ?
                    ORDER BY fetched_at DESC, id DESC
                    LIMIT ?
                )
                """,
                (sub, url, sub, url, _SNAPSHOT_RETENTION),
            )
            self._conn.commit()
        logger.debug(f"Snapshot recorded for {url}")

    def latest_snapshots(
        self, url: str, n: int = 2, sub: str = "default"
    ) -> list[dict]:
        """Return up to ``n`` most recent snapshots for ``(sub, url)``, newest first.

        Each item is ``{"fetched_at": float, "content": str}``.
        """
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT fetched_at, content FROM snapshots
                WHERE sub = ? AND url = ?
                ORDER BY fetched_at DESC, id DESC
                LIMIT ?
                """,
                (sub, url, n),
            ).fetchall()
        return [
            {"fetched_at": row["fetched_at"], "content": row["content"]} for row in rows
        ]

    def _purge_expired(self) -> None:
        """Remove entries past their stale-while-revalidate window.

        An expired entry stays readable by ``get_stale_with_age`` for one
        more TTL, so it is only deleted once that window has passed too.
        """
        now = self._clock()
        with self._lock:
            self._flush_hits()
            cursor = self._conn.execute(
                """DELETE FROM web_cache
                   WHERE expires_at <= ? AND expires_at + (expires_at - created_at) <= ?""",
                (now, now),
            )
            self._conn.commit()
            purged = cursor.rowcount
        self._l1.discard_where(lambda entry: not entry.within_stale_window(now))
        if purged > 0:
            logger.debug(f"Purged {purged} expired cache entries")

    def clear(self, action: str | None = None, sub: str = "default") -> int:
        """Clear this namespace's cache entries.

        If action specified, only clear that action; only rows belonging to
        ``sub`` are ever removed — other callers' entries are untouched.
        """
        with self._lock:
            if action:
                cursor = self._conn.execute(
                    "DELETE FROM web_cache WHERE sub = ? AND action = ?",
                    (sub, action),
                )
            else:
                cursor = self._conn.execute(
                    "DELETE FROM web_cache WHERE sub = ?", (sub,)
                )
            self._conn.commit()
            self._l1.discard_where(
                lambda entry: (
                    entry.sub == sub and (not action or entry.action == action)
                )
            )
            return cursor.rowcount

    def stats(self, sub: str | None = None) -> dict:
        """Get cache statistics.

        With ``sub``, returns counts for that caller namespace only;
        without it, counts span every namespace.
        """
        now = self._clock()
        with self._lock:
            self._flush_hits()
            sql = """
                SELECT action,
                       COUNT(*) as total,
                       SUM(CASE WHEN expires_at > ? THEN 1 ELSE 0 END) as active,
                       SUM(hit_count) as total_hits
                FROM web_cache
            """
            params: tuple = (now,)
            if sub is not None:
                sql += "WHERE sub = ? "
                params += (sub,)
            rows = self._conn.execute(sql + "GROUP BY action", params).fetchall()

        return {
            row["action"]: {
                "total": row["total"],
                "active": row["active"],
                "hits": row["total_hits"],
            }
            for row in rows
        }

    def close(self) -> None:
        """Write pending hits, then close the database connection."""
        try:
            with self._lock:
                try:
                    self._flush_hits()
                finally:
                    self._conn.close()
        except Exception as e:
            logger.debug(f"Failed to close cache database connection: {e}")
