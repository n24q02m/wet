"""Regression tests for the W13 wet residuals."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from wet import server as srv
from wet.sources import crawler
from wet.sources.resilience import (
    OutcomeReportingStrategy,
    is_transient_headless_error,
)
from wet.sources.search_strategies import classify_intent

# ---------------------------------------------------------------------------
# _PerSubCache: stats() and close() hold the lock while touching the dict
# ---------------------------------------------------------------------------


class _SpyLock:
    def __init__(self) -> None:
        self.entered = 0

    def __enter__(self) -> _SpyLock:
        self.entered += 1
        return self

    def __exit__(self, *exc: object) -> None:
        return None


def test_per_sub_cache_stats_and_close_take_the_lock() -> None:
    cache = srv._PerSubCache()
    inner = MagicMock()
    inner.stats.return_value = {"search": {"total": 2, "active": 1, "hits": 3}}
    cache._caches["alice"] = inner
    spy = _SpyLock()
    cache._lock = spy  # ty: ignore[invalid-assignment]

    merged = cache.stats()
    assert merged == {"search": {"total": 2, "active": 1, "hits": 3}}
    assert spy.entered == 1

    cache.close()
    assert spy.entered == 2
    inner.close.assert_called_once()
    assert cache._caches == {}


# ---------------------------------------------------------------------------
# sub_root validates the namespace
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("ns", ["../escape", "a/b", "..", "", "a\\b"])
def test_sub_root_rejects_unsafe_namespace(ns: str) -> None:
    from wet.runtime import sub_root

    with pytest.raises(ValueError):
        sub_root(ns)


def test_sub_root_accepts_a_safe_namespace() -> None:
    from wet.runtime import sub_root

    assert sub_root("alice").name == "alice"


# ---------------------------------------------------------------------------
# Headless transient classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "exc",
    [
        TimeoutError("slow"),
        ConnectionError("reset"),
        httpx.ReadTimeout("t"),
        httpx.ConnectError("c"),
        RuntimeError("Page.goto: net::ERR_CONNECTION_RESET at https://x"),
        RuntimeError("Page.goto: net::ERR_NAME_NOT_RESOLVED at https://x"),
        RuntimeError("Timeout 30000ms exceeded."),
    ],
)
def test_headless_transient_errors(exc: BaseException) -> None:
    assert is_transient_headless_error(exc) is True


@pytest.mark.parametrize(
    "exc",
    [
        RuntimeError("Page.goto: net::ERR_CERT_AUTHORITY_INVALID at https://x"),
        RuntimeError("net::ERR_SSL_PROTOCOL_ERROR timeout"),
        ValueError("bad selector"),
    ],
)
def test_headless_permanent_errors(exc: BaseException) -> None:
    assert is_transient_headless_error(exc) is False


def test_scraping_agent_headless_leg_reports_transient_errors() -> None:
    agent = crawler._build_scraping_agent(stealth=False)
    leg = agent.strategies.get("headless") if hasattr(agent, "strategies") else None
    if leg is None:
        pytest.skip("headless leg absent in this configuration")
    assert isinstance(leg, OutcomeReportingStrategy)
    assert leg._is_transient_error is is_transient_headless_error


# ---------------------------------------------------------------------------
# "paper towels" is not an academic query
# ---------------------------------------------------------------------------


def test_paper_towels_is_not_academic() -> None:
    result = classify_intent("best paper towels for kitchen")
    assert result.intent != "academic"
    assert "academic" not in result.scores or result.scores["academic"] < 1.0


@pytest.mark.parametrize(
    "query",
    ["attention is all you need research paper", "white paper on zero trust"],
)
def test_qualified_papers_stay_academic(query: str) -> None:
    assert classify_intent(query).intent == "academic"


# ---------------------------------------------------------------------------
# Multi-user gate is an allowlist of single-user modes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("served", "expected"),
    [
        ("no-auth", False),
        ("token", False),
        ("multi", True),
        (None, True),
        ("something-new", True),
    ],
)
def test_multi_user_server_is_an_allowlist(
    monkeypatch: pytest.MonkeyPatch, served: str | None, expected: bool
) -> None:
    monkeypatch.setattr(srv, "_served_auth_mode", served)
    assert srv._multi_user_server() is expected


def test_run_stdio_uses_the_settings_it_is_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(srv, "_served_auth_mode", None)
    given = SimpleNamespace(server=SimpleNamespace(auth="token"))
    with patch.object(srv.mcp, "run"):
        srv.run_stdio(given)
    assert srv._served_auth_mode == "token"


# ---------------------------------------------------------------------------
# A stealth change never closes a browser that is still leased
# ---------------------------------------------------------------------------


class _FakeCrawler:
    def __init__(self, *args: object, **kwargs: object) -> None:
        self.__aenter__ = AsyncMock(return_value=self)
        self.__aexit__ = AsyncMock()


async def test_stealth_change_waits_for_the_active_lease() -> None:
    with patch("wet.sources.crawler.AsyncWebCrawler", new=_FakeCrawler):
        first = await crawler._get_crawler(stealth=True)
        waiter = asyncio.create_task(crawler._get_crawler(stealth=False))
        await asyncio.sleep(0.05)

        assert not waiter.done()
        first.__aexit__.assert_not_called()

        await crawler._release_crawler(first)
        second = await asyncio.wait_for(waiter, timeout=2)

        assert second is not first
        first.__aexit__.assert_called_once()
        assert crawler._browsers["default"].stealth is False


async def test_stealth_change_times_out_when_the_lease_never_ends() -> None:
    with (
        patch("wet.sources.crawler.AsyncWebCrawler", new=_FakeCrawler),
        patch("wet.sources.crawler._browser_wait_seconds", return_value=0.1),
    ):
        first = await crawler._get_crawler(stealth=True)
        with pytest.raises(crawler.BrowsersBusyError):
            await crawler._get_crawler(stealth=False)
        first.__aexit__.assert_not_called()


# ---------------------------------------------------------------------------
# A redirect to an unsafe address is blocked before it is fetched
# ---------------------------------------------------------------------------


class _Resp:
    def __init__(
        self,
        content: bytes = b"x",
        status_code: int = 200,
        is_redirect: bool = False,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.content = content
        self.status_code = status_code
        self.is_redirect = is_redirect
        self.headers = headers or {}

    def raise_for_status(self) -> None:
        return None


async def test_download_redirect_to_metadata_address_is_blocked(tmp_path) -> None:
    client = AsyncMock()
    client.get.return_value = _Resp(
        is_redirect=True,
        headers={"Location": "http://169.254.169.254/latest/meta-data/"},
    )

    def _safe(url: str) -> bool:
        return "169.254.169.254" not in url

    with (
        patch("wet.sources.crawler.is_safe_url", side_effect=_safe),
        patch(
            "httpx.AsyncClient",
            return_value=AsyncMock(
                __aenter__=AsyncMock(return_value=client), __aexit__=AsyncMock()
            ),
        ),
    ):
        out = json.loads(
            await crawler.download_media(["http://safe.example/a.jpg"], str(tmp_path))
        )

    assert out[0]["error"] == "Security Alert: Unsafe URL blocked"
    assert client.get.await_count == 1
    assert list(tmp_path.iterdir()) == []
