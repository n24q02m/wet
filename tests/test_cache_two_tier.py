"""Two-tier cache: in-memory LRU (L1) in front of SQLite (L2), per-intent TTL.

Time is driven by an injected clock, so expiry and the stale window are
tested without sleeping. SQLite rows are inspected and edited directly to
prove which tier served a read.
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from wet import cache as cache_module
from wet.cache import (
    INTENT_TTLS,
    TIME_FILTERED_TTL,
    WebCache,
    _cache_key,
    ttl_for_intent,
)


class FakeClock:
    def __init__(self, start: float = 1_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def db_path(tmp_path) -> Path:
    return tmp_path / "cache.db"


@pytest.fixture
def cache(db_path, clock):
    c = WebCache(db_path, clock=clock)
    yield c
    c.close()


def _l2_content(cache: WebCache, action: str, params: dict, sub="default"):
    row = cache._conn.execute(
        "SELECT content FROM web_cache WHERE key = ?",
        (_cache_key(action, params, sub),),
    ).fetchone()
    return None if row is None else row["content"]


def _l2_overwrite(cache: WebCache, action: str, params: dict, content: str) -> None:
    with cache._conn:
        cache._conn.execute(
            "UPDATE web_cache SET content = ? WHERE key = ?",
            (content, _cache_key(action, params)),
        )


def _l2_delete(cache: WebCache, action: str, params: dict) -> None:
    with cache._conn:
        cache._conn.execute(
            "DELETE FROM web_cache WHERE key = ?", (_cache_key(action, params),)
        )


def _l2_ttl(cache: WebCache, action: str, params: dict) -> float:
    row = cache._conn.execute(
        "SELECT created_at, expires_at FROM web_cache WHERE key = ?",
        (_cache_key(action, params),),
    ).fetchone()
    return row["expires_at"] - row["created_at"]


# ---------------------------------------------------------------------------
# Per-intent TTL table
# ---------------------------------------------------------------------------


class TestIntentTtl:
    def test_table(self):
        assert INTENT_TTLS == {
            "news": 300,
            "lookup": 3600,
            "howto": 21600,
            "comparison": 21600,
            "academic": 604800,
            "docs": 604800,
        }
        assert TIME_FILTERED_TTL == 300

    def test_news_is_shortest_and_academic_docs_longest(self):
        assert INTENT_TTLS["news"] < INTENT_TTLS["lookup"] < INTENT_TTLS["academic"]
        assert INTENT_TTLS["docs"] == max(INTENT_TTLS.values())

    @pytest.mark.parametrize(("intent", "ttl"), sorted(INTENT_TTLS.items()))
    def test_each_intent(self, intent, ttl):
        assert ttl_for_intent(intent) == ttl

    def test_unknown_or_missing_intent_uses_lookup(self):
        assert ttl_for_intent("weather") == INTENT_TTLS["lookup"]
        assert ttl_for_intent() == INTENT_TTLS["lookup"]

    def test_several_intents_take_the_shortest(self):
        assert ttl_for_intent("academic", "news") == 300
        assert ttl_for_intent("howto", "lookup") == 3600

    def test_time_filter_caps_the_ttl(self):
        assert ttl_for_intent("academic", time_range="week") == TIME_FILTERED_TTL
        assert ttl_for_intent("news", time_range="day") == 300
        assert ttl_for_intent("academic", time_range=None) == 604800

    def test_entries_expire_per_intent(self, cache, clock):
        cache.set("search", {"q": "news"}, "n", ttl_override=ttl_for_intent("news"))
        cache.set("search", {"q": "look"}, "l", ttl_override=ttl_for_intent("lookup"))
        cache.set(
            "search", {"q": "paper"}, "p", ttl_override=ttl_for_intent("academic")
        )

        clock.advance(301)
        assert cache.get("search", {"q": "news"}) is None
        assert cache.get("search", {"q": "look"}) == "l"

        clock.advance(86400)
        assert cache.get("search", {"q": "look"}) is None
        assert cache.get("search", {"q": "paper"}) == "p"

        assert _l2_ttl(cache, "search", {"q": "news"}) == 300
        assert _l2_ttl(cache, "search", {"q": "paper"}) == 604800


# ---------------------------------------------------------------------------
# Read-through / write-through / promotion
# ---------------------------------------------------------------------------


class TestTwoTierReads:
    def test_write_goes_through_both_tiers(self, cache):
        cache.set("search", {"q": "a"}, "body")

        assert _l2_content(cache, "search", {"q": "a"}) == "body"
        assert len(cache._l1) == 1

    def test_l1_hit_does_not_need_l2(self, cache):
        cache.set("search", {"q": "a"}, "body")
        _l2_overwrite(cache, "search", {"q": "a"}, "changed underneath")

        assert cache.get("search", {"q": "a"}) == "body"
        assert cache.get_with_age("search", {"q": "a"}) == ("body", 0)

    def test_l2_hit_is_promoted_into_l1(self, db_path, clock):
        writer = WebCache(db_path, clock=clock)
        writer.set("search", {"q": "a"}, "body")
        writer.close()

        reader = WebCache(db_path, clock=clock)
        try:
            assert len(reader._l1) == 0
            assert reader.get("search", {"q": "a"}) == "body"
            assert len(reader._l1) == 1

            _l2_delete(reader, "search", {"q": "a"})
            assert reader.get("search", {"q": "a"}) == "body"
        finally:
            reader.close()

    def test_get_with_age_promotes_and_reports_age(self, db_path, clock):
        writer = WebCache(db_path, clock=clock)
        writer.set("search", {"q": "a"}, "body")
        writer.close()

        clock.advance(42)
        reader = WebCache(db_path, clock=clock)
        try:
            assert reader.get_with_age("search", {"q": "a"}) == ("body", 42)
            _l2_delete(reader, "search", {"q": "a"})
            assert reader.get_with_age("search", {"q": "a"}) == ("body", 42)
        finally:
            reader.close()

    def test_miss_in_both_tiers(self, cache):
        assert cache.get("search", {"q": "none"}) is None
        assert cache.get_with_age("search", {"q": "none"}) is None
        assert cache.get_stale_with_age("search", {"q": "none"}) is None

    def test_overwrite_replaces_the_l1_copy(self, cache):
        cache.set("search", {"q": "a"}, "old")
        cache.set("search", {"q": "a"}, "new")

        assert cache.get("search", {"q": "a"}) == "new"
        assert len(cache._l1) == 1

    def test_namespaces_stay_apart_in_l1(self, cache):
        cache.set("search", {"q": "a"}, "alice body", sub="alice")

        assert cache.get("search", {"q": "a"}, sub="alice") == "alice body"
        assert cache.get("search", {"q": "a"}, sub="bob") is None

    def test_disabled_l1_reads_every_time_from_l2(self, db_path, clock):
        c = WebCache(db_path, clock=clock, l1_max_entries=0)
        try:
            c.set("search", {"q": "a"}, "body")
            assert len(c._l1) == 0
            _l2_overwrite(c, "search", {"q": "a"}, "changed")
            assert c.get("search", {"q": "a"}) == "changed"
        finally:
            c.close()


# ---------------------------------------------------------------------------
# Expiry and stale-while-revalidate across both tiers
# ---------------------------------------------------------------------------


class TestExpiryAndStale:
    def test_expired_l1_entry_is_a_fresh_miss(self, cache, clock):
        cache.set("search", {"q": "a"}, "body", ttl_override=100)

        clock.advance(101)
        assert cache.get("search", {"q": "a"}) is None
        assert cache.get_with_age("search", {"q": "a"}) is None

    def test_fresh_read_after_l1_expiry_sees_a_newer_l2_row(self, db_path, clock):
        first = WebCache(db_path, clock=clock)
        other = WebCache(db_path, clock=clock)
        try:
            first.set("search", {"q": "a"}, "old", ttl_override=100)
            clock.advance(101)
            other.set("search", {"q": "a"}, "refreshed elsewhere", ttl_override=100)

            assert first.get("search", {"q": "a"}) == "refreshed elsewhere"
        finally:
            first.close()
            other.close()

    def test_stale_read_from_l1(self, cache, clock):
        cache.set("search", {"q": "a"}, "body", ttl_override=100)
        _l2_delete(cache, "search", {"q": "a"})

        clock.advance(150)
        assert cache.get_stale_with_age("search", {"q": "a"}) == ("body", 150)

        clock.advance(51)  # past 2x the TTL
        assert cache.get_stale_with_age("search", {"q": "a"}) is None

    def test_stale_read_from_l2_is_promoted(self, db_path, clock):
        writer = WebCache(db_path, clock=clock)
        writer.set("search", {"q": "a"}, "body", ttl_override=100)
        writer.close()

        clock.advance(150)
        reader = WebCache(db_path, clock=clock)
        try:
            assert reader.get_stale_with_age("search", {"q": "a"}) == ("body", 150)
            assert len(reader._l1) == 1
            _l2_delete(reader, "search", {"q": "a"})
            assert reader.get_stale_with_age("search", {"q": "a"}) == ("body", 150)
            # a stale promotion never turns into a fresh hit
            assert reader.get("search", {"q": "a"}) is None
        finally:
            reader.close()

    def test_purge_keeps_rows_inside_the_stale_window(self, cache, clock):
        cache.set("search", {"q": "a"}, "body", ttl_override=100)

        clock.advance(150)
        cache._purge_expired()
        assert _l2_content(cache, "search", {"q": "a"}) == "body"
        assert cache.get_stale_with_age("search", {"q": "a"}) == ("body", 150)

        clock.advance(100)  # 250s: past the 200s stale window
        cache._purge_expired()
        assert _l2_content(cache, "search", {"q": "a"}) is None
        assert len(cache._l1) == 0
        assert cache.get_stale_with_age("search", {"q": "a"}) is None

    def test_record_snapshot_uses_the_injected_clock(self, cache, clock):
        cache.record_snapshot("https://e.com", "v1")

        assert cache.latest_snapshots("https://e.com")[0]["fetched_at"] == clock.now


# ---------------------------------------------------------------------------
# LRU eviction
# ---------------------------------------------------------------------------


class TestEviction:
    def test_evicts_least_recently_used_by_count(self, db_path, clock):
        c = WebCache(db_path, clock=clock, l1_max_entries=2)
        try:
            c.set("search", {"q": "a"}, "A")
            c.set("search", {"q": "b"}, "B")
            assert c.get("search", {"q": "a"}) == "A"  # a is now most recent
            c.set("search", {"q": "c"}, "C")

            assert len(c._l1) == 2
            keys = set(c._l1.keys())
            assert _cache_key("search", {"q": "b"}) not in keys
            assert _cache_key("search", {"q": "a"}) in keys
            # the evicted entry is still served by L2 and promoted back
            assert c.get("search", {"q": "b"}) == "B"
            assert _cache_key("search", {"q": "b"}) in set(c._l1.keys())
        finally:
            c.close()

    def test_evicts_by_size(self, db_path, clock):
        c = WebCache(db_path, clock=clock, l1_max_bytes=4096)
        try:
            for i in range(10):
                c.set("search", {"q": i}, "x" * 1000)

            assert c._l1.nbytes <= 4096
            assert 0 < len(c._l1) < 10
            assert c.get("search", {"q": 0}) == "x" * 1000  # back from L2
        finally:
            c.close()

    def test_entry_larger_than_l1_lives_only_in_l2(self, db_path, clock):
        c = WebCache(db_path, clock=clock, l1_max_bytes=2048)
        try:
            c.set("extract", {"u": 1}, "small")
            c.set("extract", {"u": 1}, "y" * 10_000)

            assert len(c._l1) == 0  # the old small copy is gone too
            assert c.get("extract", {"u": 1}) == "y" * 10_000
        finally:
            c.close()

    def test_negative_bounds_disable_l1(self, db_path, clock):
        c = WebCache(db_path, clock=clock, l1_max_entries=-5, l1_max_bytes=-1)
        try:
            c.set("search", {"q": "a"}, "body")
            assert len(c._l1) == 0
            assert c.get("search", {"q": "a"}) == "body"
        finally:
            c.close()


# ---------------------------------------------------------------------------
# Hit counting with L1 hits, clear, close
# ---------------------------------------------------------------------------


class TestHitsClearClose:
    def test_l1_hits_reach_stats(self, cache):
        cache.set("search", {"q": "a"}, "body")
        for _ in range(3):
            cache.get("search", {"q": "a"})
        cache.get_with_age("search", {"q": "a"})

        assert cache.stats()["search"]["hits"] == 4

    def test_l1_hits_are_flushed_in_batches(self, cache):
        cache.set("search", {"q": "a"}, "body")
        for _ in range(cache_module._HIT_FLUSH_BATCH):
            cache.get("search", {"q": "a"})

        row = cache._conn.execute("SELECT hit_count FROM web_cache").fetchone()
        assert row["hit_count"] == cache_module._HIT_FLUSH_BATCH

    def test_overwrite_resets_hits(self, cache):
        cache.set("search", {"q": "a"}, "body")
        cache.get("search", {"q": "a"})
        cache.set("search", {"q": "a"}, "body 2")

        assert cache.stats()["search"]["hits"] == 0

    def test_close_flushes_pending_hits(self, db_path, clock):
        c = WebCache(db_path, clock=clock)
        c.set("search", {"q": "a"}, "body")
        c.get("search", {"q": "a"})
        c.get("search", {"q": "a"})
        c.close()

        reopened = WebCache(db_path, clock=clock)
        try:
            assert reopened.stats()["search"]["hits"] == 2
        finally:
            reopened.close()

    def test_clear_drops_l1_entries_of_that_namespace_only(self, cache):
        cache.set("search", {"q": "a"}, "alice", sub="alice")
        cache.set("search", {"q": "a"}, "bob", sub="bob")

        assert cache.clear(sub="alice") == 1
        assert cache.get("search", {"q": "a"}, sub="alice") is None
        assert cache.get("search", {"q": "a"}, sub="bob") == "bob"

    def test_clear_by_action_drops_only_that_action_from_l1(self, cache):
        cache.set("search", {"q": "a"}, "s")
        cache.set("extract", {"u": "a"}, "e")
        _l2_delete(cache, "extract", {"u": "a"})

        assert cache.clear("search") == 1
        assert cache.get("search", {"q": "a"}) is None
        assert cache.get("extract", {"u": "a"}) == "e"  # still in L1

    def test_close_still_closes_when_the_flush_fails(self, db_path, clock):
        c = WebCache(db_path, clock=clock)
        c.set("search", {"q": "a"}, "body")
        c.get("search", {"q": "a"})
        c._conn.execute("DROP TABLE web_cache")

        c.close()  # flush fails on the dropped table; must not raise

        with pytest.raises(sqlite3.ProgrammingError):
            c._conn.execute("SELECT 1")


# ---------------------------------------------------------------------------
# Thread safety
# ---------------------------------------------------------------------------


def test_concurrent_reads_and_writes_keep_the_bounds(db_path, clock):
    c = WebCache(db_path, clock=clock, l1_max_entries=16, l1_max_bytes=64 * 1024)
    errors: list[BaseException] = []

    def worker(seed: int) -> None:
        try:
            for i in range(200):
                key = {"q": (seed * 7 + i) % 40}
                if i % 3 == 0:
                    c.set("search", key, f"body {seed} {i}")
                else:
                    c.get("search", key)
                    c.get_stale_with_age("search", key)
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    try:
        assert errors == []
        assert len(c._l1) <= 16
        assert c._l1.nbytes <= 64 * 1024
        stats = c.stats()["search"]
        assert stats["total"] <= 40
        assert stats["hits"] > 0
    finally:
        c.close()


@pytest.mark.parametrize("read", ["get", "get_with_age", "get_stale_with_age"])
@pytest.mark.parametrize("write", ["set", "clear"])
def test_l2_read_never_puts_an_older_row_back_into_l1(db_path, clock, read, write):
    """A write landing between a read's L2 lookup and its L1 promotion wins."""
    writer = WebCache(db_path, clock=clock)
    writer.set("search", {"q": "a"}, "old")
    writer.close()

    c = WebCache(db_path, clock=clock)
    promoting = threading.Event()
    release = threading.Event()
    promote = c._promote

    def paused_promote(key: str, action: str, sub: str, row) -> None:
        if threading.current_thread() is reader:
            promoting.set()
            release.wait(5)
        promote(key, action, sub, row)

    c._promote = paused_promote
    reader = threading.Thread(target=getattr(c, read), args=("search", {"q": "a"}))
    if write == "set":
        target, args, expected = c.set, ("search", {"q": "a"}, "new"), "new"
    else:
        target, args, expected = c.clear, (), None
    writing = threading.Thread(target=target, args=args)
    try:
        reader.start()
        assert promoting.wait(5)
        writing.start()
        # Holding the cache lock through the promotion makes the write wait
        # for it; an unlocked promotion would run after the write instead.
        writing.join(0.5)
        release.set()
        reader.join(5)
        writing.join(5)

        assert c.get("search", {"q": "a"}) == expected
        assert _l2_content(c, "search", {"q": "a"}) == expected
    finally:
        release.set()
        c.close()


def test_per_sub_cache_opens_one_cache_per_namespace_under_concurrency(monkeypatch):
    """Two first calls for one namespace share one WebCache (and one L1)."""
    from wet import server

    opened: list[WebCache] = []
    second_open = threading.Event()

    def opening(path: Path) -> WebCache:
        opened.append(WebCache(path))
        if len(opened) == 1:
            # Give a concurrent first call the chance to open a second one.
            second_open.wait(1)
        else:
            second_open.set()
        return opened[-1]

    monkeypatch.setattr(server, "WebCache", opening)
    per_sub = server._PerSubCache()
    start = threading.Barrier(2)
    got: list[WebCache] = []

    def first_call() -> None:
        start.wait(5)
        got.append(per_sub._for("alice"))

    threads = [threading.Thread(target=first_call) for _ in range(2)]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)

        assert len(opened) == 1
        assert got[0] is got[1] is opened[0]
    finally:
        per_sub.close()
        for c in opened:
            c.close()


# ---------------------------------------------------------------------------
# Old-format databases
# ---------------------------------------------------------------------------


def _legacy_db(path: Path, *, with_sub: bool, with_snapshots: bool) -> None:
    conn = sqlite3.connect(str(path))
    sub_col = ", sub TEXT NOT NULL DEFAULT 'default'" if with_sub else ""
    conn.execute(
        f"""CREATE TABLE web_cache (
            key TEXT PRIMARY KEY,
            action TEXT NOT NULL,
            params TEXT NOT NULL,
            content TEXT NOT NULL,
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            hit_count INTEGER NOT NULL DEFAULT 0{sub_col}
        )"""
    )
    if with_snapshots:
        conn.execute(
            """CREATE TABLE snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT NOT NULL,
                fetched_at REAL NOT NULL,
                content TEXT NOT NULL
            )"""
        )
    conn.execute(
        "INSERT INTO web_cache VALUES (?, 'search', '{}', 'legacy body', ?, ?, 3"
        + (", 'default'" if with_sub else "")
        + ")",
        (_cache_key("search", {"q": "old"}), 1_000_000.0, 1_003_600.0),
    )
    conn.commit()
    conn.close()


def _columns(path: Path, table: str) -> set[str]:
    conn = sqlite3.connect(str(path))
    try:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("with_sub", "with_snapshots"), [(False, False), (False, True), (True, True)]
)
def test_old_format_database_is_read_and_written(
    db_path, clock, with_sub, with_snapshots
):
    _legacy_db(db_path, with_sub=with_sub, with_snapshots=with_snapshots)

    c = WebCache(db_path, clock=clock)
    try:
        assert "sub" in _columns(db_path, "web_cache")
        assert "sub" in _columns(db_path, "snapshots")
        # the legacy row is served (L2), promoted, and keeps its hit count
        assert c.get_with_age("search", {"q": "old"}) == ("legacy body", 0)
        assert c.get("search", {"q": "old"}) == "legacy body"
        assert c.stats()["search"]["hits"] == 5
        # new writes and snapshots land in the migrated tables
        c.set("search", {"q": "new"}, "new body", ttl_override=ttl_for_intent("news"))
        c.record_snapshot("https://e.com", "v1")
        assert c.latest_snapshots("https://e.com")[0]["content"] == "v1"
    finally:
        c.close()

    # reopening an already-migrated file is a no-op
    again = WebCache(db_path, clock=clock)
    try:
        assert again.get("search", {"q": "new"}) == "new body"
        assert again.stats()["search"]["total"] == 2
    finally:
        again.close()


def test_migration_reraises_when_a_column_cannot_be_added(db_path, monkeypatch):
    _legacy_db(db_path, with_sub=False, with_snapshots=True)

    real_connect = sqlite3.connect

    class _NoAlter:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, *args):
            if sql.startswith("ALTER TABLE"):
                raise sqlite3.OperationalError("database is locked")
            return self._conn.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    monkeypatch.setattr(
        cache_module.sqlite3,
        "connect",
        lambda *a, **kw: _NoAlter(real_connect(*a, **kw)),
    )

    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        WebCache(db_path)


def test_migration_tolerates_a_concurrent_add(db_path, monkeypatch):
    """Another process adding the column between the check and the ALTER
    raises duplicate-column; the migration re-checks and carries on."""
    _legacy_db(db_path, with_sub=False, with_snapshots=True)

    real_connect = sqlite3.connect

    class _RacingAlter:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, *args):
            if sql.startswith("ALTER TABLE"):
                self._conn.execute(sql, *args)
                raise sqlite3.OperationalError("duplicate column name: sub")
            return self._conn.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    monkeypatch.setattr(
        cache_module.sqlite3,
        "connect",
        lambda *a, **kw: _RacingAlter(real_connect(*a, **kw)),
    )

    c = WebCache(db_path)
    try:
        assert "sub" in _columns(db_path, "web_cache")
    finally:
        c.close()
