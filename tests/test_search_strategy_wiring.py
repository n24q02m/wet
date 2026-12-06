"""The ``strategy`` parameter of the search tool, end to end through server.py.

A real ``WebCache`` sits under the isolated HOME so the per-intent TTL can be
read back from the SQLite row. Only the backend chain is mocked
(``_run_configured_search``), plus the reranker model so no ONNX download
starts.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest
from structured import payload

from wet import server
from wet.cache import _cache_key
from wet.sources.search_strategies import SCHOLARLY_DOMAINS


@pytest.fixture(autouse=True)
def _no_real_searxng_spawn():
    with patch(
        "wet.sources.searxng._ensure_searxng_healthy",
        new_callable=AsyncMock,
        side_effect=lambda url: url,
    ):
        yield


@pytest.fixture
def live_cache(monkeypatch):
    cache = server._PerSubCache()
    monkeypatch.setattr(server, "_web_cache", cache)
    monkeypatch.setattr(server.settings, "tool_timeout", 0)
    yield cache
    cache.close()


@pytest.fixture(autouse=True)
def no_reranker():
    with patch("wet.reranker.resolve_rerank_backend_for_request", return_value=None):
        yield


def _search_params(query: str, **overrides) -> dict:
    params = {
        "query": query,
        "categories": "general",
        "max_results": 10,
        "time_range": None,
        "language": None,
        "region": None,
        "include_domains": None,
        "exclude_domains": None,
        "parallel": False,
    }
    params.update(overrides)
    return params


def _row_ttl(cache, action: str, params: dict) -> float | None:
    row = (
        cache._for("default")
        ._conn.execute(
            "SELECT created_at, expires_at FROM web_cache WHERE key = ?",
            (_cache_key(action, params, "default"),),
        )
        .fetchone()
    )
    return None if row is None else row["expires_at"] - row["created_at"]


def _envelope(*results: dict) -> str:
    return json.dumps(
        {
            "results": list(results),
            "total": len(results),
            "search_backend": {"selected": "duckduckgo"},
        }
    )


def _hit(url: str, **extra) -> dict:
    return {"url": url, "title": url, "content": f"body of {url}", **extra}


def _by_query(responses: dict[str, str], default: str | None = None):
    """A chain mock that answers per query and records every call."""

    async def _chain(**kwargs):
        if kwargs["query"] in responses:
            return responses[kwargs["query"]]
        if default is not None:
            return default
        raise AssertionError(f"unexpected query {kwargs['query']!r}")

    return AsyncMock(side_effect=_chain)


def _calls(chain: AsyncMock) -> list[dict]:
    return [dict(call.kwargs) for call in chain.await_args_list]


# ---------------------------------------------------------------------------
# validation
# ---------------------------------------------------------------------------


async def test_unknown_strategy_is_rejected(live_cache):
    chain = AsyncMock()

    with patch.object(server, "_run_configured_search", chain):
        result = payload(await server.search("search", query="x", strategy="fast"))

    chain.assert_not_called()
    assert "Invalid strategy='fast'" in result["error"]
    assert "auto, plan, single" in result["error"]


async def test_strategy_is_case_and_space_insensitive(live_cache):
    chain = AsyncMock(return_value=_envelope(_hit("https://a.com")))

    with patch.object(server, "_run_configured_search", chain):
        result = payload(
            await server.search("search", query="react vs vue", strategy=" Plan ")
        )

    assert result["intent"]["strategy"] == "plan"


# ---------------------------------------------------------------------------
# strategy="auto" (default): one chain call, intent-driven TTL and locale
# ---------------------------------------------------------------------------


async def test_auto_caches_a_howto_query_with_the_howto_ttl(live_cache):
    query = "how to install docker on ubuntu"
    chain = AsyncMock(return_value=_envelope(_hit("https://docs.docker.com")))

    with patch.object(server, "_run_configured_search", chain):
        result = payload(await server.search("search", query=query))

    chain.assert_awaited_once()
    assert _calls(chain)[0]["query"] == query
    assert _calls(chain)[0]["language"] is None
    assert result["intent"]["type"] == "howto"
    assert result["intent"]["strategy"] == "auto"
    assert result["intent"]["cache_ttl_seconds"] == 21600
    # the default key is unchanged, so entries written before still hit
    assert _row_ttl(live_cache, "search", _search_params(query)) == 21600


async def test_auto_caches_news_briefly_without_adding_a_filter(live_cache):
    query = "latest ai news"
    chain = AsyncMock(return_value=_envelope(_hit("https://news.example")))

    with patch.object(server, "_run_configured_search", chain):
        result = payload(await server.search("search", query=query))

    assert _calls(chain)[0]["time_range"] is None
    assert result["intent"]["type"] == "news"
    assert _row_ttl(live_cache, "search", _search_params(query)) == 300


async def test_auto_caller_time_range_caps_the_ttl(live_cache):
    query = "transformer attention paper arxiv"
    chain = AsyncMock(return_value=_envelope(_hit("https://arxiv.org/abs/1")))

    with patch.object(server, "_run_configured_search", chain):
        await server.search("search", query=query, time_range="week")

    assert (
        _row_ttl(live_cache, "search", _search_params(query, time_range="week")) == 300
    )


async def test_auto_academic_query_is_cached_long_and_boosts_scholarly_hosts(
    live_cache,
):
    query = "transformer attention paper arxiv"
    chain = AsyncMock(
        return_value=_envelope(
            _hit("https://blog.example/attention", score=0.80),
            _hit("https://arxiv.org/abs/1706.03762", score=0.75),
        )
    )

    with patch.object(server, "_run_configured_search", chain):
        result = payload(await server.search("search", query=query))

    assert [r["url"] for r in result["results"]] == [
        "https://arxiv.org/abs/1706.03762",
        "https://blog.example/attention",
    ]
    assert result["results"][0]["site_boost"]["reason"] == "scholarly"
    assert _row_ttl(live_cache, "search", _search_params(query)) == 604800


async def test_auto_vietnamese_query_searches_in_vietnamese(live_cache):
    query = "hướng dẫn cài đặt docker"
    chain = AsyncMock(
        return_value=_envelope(
            _hit("https://docs.docker.com/install", score=0.90),
            _hit("https://viblo.asia/p/cai-dat-docker", score=0.85),
        )
    )

    with patch.object(server, "_run_configured_search", chain):
        result = payload(await server.search("search", query=query))

    assert _calls(chain)[0]["language"] == "vi"
    assert _calls(chain)[0]["region"] is None  # never narrows the chain
    assert [r["url"] for r in result["results"]] == [
        "https://viblo.asia/p/cai-dat-docker",
        "https://docs.docker.com/install",
    ]
    assert result["results"][0]["site_boost"] == {"reason": "vi-VN", "value": 0.1}
    assert result["results"][0]["score"] == 0.85
    assert result["intent"]["locale"] == "vi-VN"
    assert result["intent"]["signals"] == ["hướng dẫn", "cài đặt"]


async def test_auto_decomposed_vietnamese_reaches_the_chain_composed(live_cache):
    import unicodedata

    chain = AsyncMock(return_value=_envelope(_hit("https://vnexpress.net/a")))

    with patch.object(server, "_run_configured_search", chain):
        await server.search(
            "search", query=unicodedata.normalize("NFD", "Tin tức công nghệ")
        )

    assert _calls(chain)[0]["query"] == "tin tức công nghệ"


async def test_auto_keeps_the_callers_language(live_cache):
    chain = AsyncMock(
        return_value=_envelope(
            _hit("https://docs.docker.com/install", score=0.90),
            _hit("https://viblo.asia/p/cai-dat-docker", score=0.85),
        )
    )

    with patch.object(server, "_run_configured_search", chain):
        result = payload(
            await server.search(
                "search", query="hướng dẫn cài đặt docker", language="en"
            )
        )

    assert _calls(chain)[0]["language"] == "en"
    assert result["results"][0]["url"] == "https://docs.docker.com/install"
    assert all("site_boost" not in r for r in result["results"])


async def test_auto_cache_hit_replays_without_a_chain_call(live_cache):
    query = "how to install docker on ubuntu"
    first = AsyncMock(return_value=_envelope(_hit("https://docs.docker.com")))
    with patch.object(server, "_run_configured_search", first):
        await server.search("search", query=query)

    second = AsyncMock()
    with patch.object(server, "_run_configured_search", second):
        result = payload(await server.search("search", query=query))

    second.assert_not_called()
    assert result["results"][0]["url"] == "https://docs.docker.com"


# ---------------------------------------------------------------------------
# strategy="single": the behaviour before intents existed
# ---------------------------------------------------------------------------


async def test_single_keeps_the_static_ttl_and_the_callers_language(live_cache):
    query = "hướng dẫn cài đặt docker"
    chain = AsyncMock(
        return_value=_envelope(
            _hit("https://docs.docker.com/install", score=0.90),
            _hit("https://viblo.asia/p/cai-dat-docker", score=0.85),
        )
    )

    with patch.object(server, "_run_configured_search", chain):
        result = payload(await server.search("search", query=query, strategy="single"))

    chain.assert_awaited_once()
    assert _calls(chain)[0]["language"] is None
    assert "intent" not in result
    assert result["results"][0]["url"] == "https://docs.docker.com/install"
    assert all("site_boost" not in r for r in result["results"])
    assert _row_ttl(live_cache, "search", _search_params(query, strategy="single")) == (
        3600
    )
    assert _row_ttl(live_cache, "search", _search_params(query)) is None


async def test_single_time_filtered_ttl_is_unchanged(live_cache):
    chain = AsyncMock(return_value=_envelope(_hit("https://a.com")))

    with patch.object(server, "_run_configured_search", chain):
        await server.search(
            "search", query="react vs vue", time_range="day", strategy="single"
        )

    params = _search_params("react vs vue", time_range="day", strategy="single")
    assert _row_ttl(live_cache, "search", params) == 300


# ---------------------------------------------------------------------------
# strategy="plan": several chain calls merged into one envelope
# ---------------------------------------------------------------------------


async def test_plan_comparison_runs_every_step_and_merges(live_cache):
    query = "difference between tcp and udp"
    chain = _by_query(
        {
            query: _envelope(_hit("https://a.com/diff")),
            "tcp vs udp": _envelope(
                _hit("https://b.com/vs"), _hit("https://a.com/diff")
            ),
            "tcp": _envelope(_hit("https://c.com/tcp")),
            "udp": _envelope(_hit("https://d.com/udp")),
        }
    )

    with patch.object(server, "_run_configured_search", chain):
        result = payload(await server.search("search", query=query, strategy="plan"))

    assert sorted(c["query"] for c in _calls(chain)) == sorted(
        [query, "tcp vs udp", "tcp", "udp"]
    )
    assert all(c["max_results"] == 10 for c in _calls(chain))
    assert [r["url"] for r in result["results"]] == [
        "https://a.com/diff",
        "https://b.com/vs",
        "https://c.com/tcp",
        "https://d.com/udp",
    ]
    assert [r["plan_step"] for r in result["results"]] == [
        "original",
        "versus",
        "item",
        "item",
    ]
    assert [step["results"] for step in result["plan"]] == [1, 2, 1, 1]
    assert result["intent"]["strategy"] == "plan"
    assert result["search_backend"] == {"selected": "duckduckgo"}
    params = _search_params(query, strategy="plan")
    assert _row_ttl(live_cache, "search", params) == 21600


async def test_plan_news_adds_the_recency_filter(live_cache):
    chain = AsyncMock(return_value=_envelope(_hit("https://news.example/a")))

    with patch.object(server, "_run_configured_search", chain):
        await server.search("search", query="latest ai news", strategy="plan")

    assert [c["time_range"] for c in _calls(chain)] == ["week"]
    params = _search_params("latest ai news", strategy="plan")
    assert _row_ttl(live_cache, "search", params) == 300


async def test_plan_academic_adds_the_scholarly_step(live_cache):
    chain = AsyncMock(return_value=_envelope(_hit("https://arxiv.org/abs/1")))

    with patch.object(server, "_run_configured_search", chain):
        result = payload(
            await server.search(
                "search", query="transformer attention research paper", strategy="plan"
            )
        )

    calls = sorted(_calls(chain), key=lambda c: c["include_domains"] is not None)
    assert calls[0]["categories"] == "science"
    assert calls[0]["include_domains"] is None
    assert calls[1]["include_domains"] == list(SCHOLARLY_DOMAINS)
    assert [step["purpose"] for step in result["plan"]] == ["original", "scholarly"]


async def test_plan_vietnamese_variant_step(live_cache):
    chain = _by_query({}, default=_envelope(_hit("https://vnexpress.net/a")))

    with patch.object(server, "_run_configured_search", chain):
        await server.search(
            "search", query="tin tức công nghệ hôm nay", strategy="plan"
        )

    calls = {c["query"]: c for c in _calls(chain)}
    assert set(calls) == {"tin tức công nghệ hôm nay", "tin tuc cong nghe hom nay"}
    assert {c["language"] for c in calls.values()} == {"vi"}
    assert {c["time_range"] for c in calls.values()} == {"day"}


async def test_plan_with_every_step_failing_returns_the_error(live_cache):
    chain = AsyncMock(return_value="Error: all backends down")

    with patch.object(server, "_run_configured_search", chain):
        result = payload(
            await server.search("search", query="react vs vue", strategy="plan")
        )

    assert chain.await_count == 3
    assert result["error"] == "Error: all backends down"
    assert (
        _row_ttl(live_cache, "search", _search_params("react vs vue", strategy="plan"))
        is None
    )


async def test_plan_survives_a_step_that_raises(live_cache):
    async def _chain(**kwargs):
        if kwargs["query"] == "vue":
            raise RuntimeError("socket closed")
        return _envelope(_hit(f"https://{kwargs['query'].replace(' ', '-')}.com"))

    with patch.object(server, "_run_configured_search", AsyncMock(side_effect=_chain)):
        result = payload(
            await server.search("search", query="react vs vue", strategy="plan")
        )

    assert [r["url"] for r in result["results"]] == [
        "https://react-vs-vue.com",
        "https://react.com",
    ]
    failed = [step for step in result["plan"] if step["error"]]
    assert [step["query"] for step in failed] == ["vue"]
    assert "socket closed" in failed[0]["error"]


async def test_plan_with_a_failed_step_is_returned_but_not_cached(live_cache):
    async def _flaky(**kwargs):
        if kwargs["query"] == "vue":
            raise RuntimeError("socket closed")
        return _envelope(_hit(f"https://{kwargs['query'].replace(' ', '-')}.com"))

    params = _search_params("react vs vue", strategy="plan")
    with patch.object(server, "_run_configured_search", AsyncMock(side_effect=_flaky)):
        partial = payload(
            await server.search("search", query="react vs vue", strategy="plan")
        )

    assert partial["intent"]["cache_ttl_seconds"] == 0
    assert _row_ttl(live_cache, "search", params) is None

    # the next call runs the plan again instead of replaying the partial answer
    healthy = _by_query({}, default=_envelope(_hit("https://ok.com")))
    with patch.object(server, "_run_configured_search", healthy):
        complete = payload(
            await server.search("search", query="react vs vue", strategy="plan")
        )

    assert healthy.await_count == 3
    assert all(step["error"] is None for step in complete["plan"])
    assert complete["intent"]["cache_ttl_seconds"] == 21600
    assert _row_ttl(live_cache, "search", params) == 21600


async def test_plan_with_every_step_unparseable_is_not_cached(live_cache):
    chain = AsyncMock(return_value="<html>rate limited</html>")

    with patch.object(server, "_run_configured_search", chain):
        await server.search("search", query="react vs vue", strategy="plan")

    assert chain.await_count == 3
    assert (
        _row_ttl(live_cache, "search", _search_params("react vs vue", strategy="plan"))
        is None
    )


async def test_plan_single_step_query_makes_one_call(live_cache):
    chain = AsyncMock(return_value=_envelope(_hit("https://a.com")))

    with patch.object(server, "_run_configured_search", chain):
        result = payload(
            await server.search(
                "search", query="what is a vector database", strategy="plan"
            )
        )

    chain.assert_awaited_once()
    assert [step["purpose"] for step in result["plan"]] == ["original"]


async def test_plan_first_step_uses_the_expanded_query(live_cache):
    chain = _by_query({}, default=_envelope(_hit("https://a.com")))

    with (
        patch.object(server, "_run_configured_search", chain),
        patch("wet.jev.query_clear", AsyncMock(return_value=None)),
        patch(
            "wet.sources.search_strategies.expand_query",
            AsyncMock(return_value=["react vs vue", "react versus vue"]),
        ),
    ):
        await server.search(
            "search", query="react vs vue", strategy="plan", expand=True
        )

    assert sorted(c["query"] for c in _calls(chain)) == sorted(
        ["react vs vue OR react versus vue", "react", "vue"]
    )


async def test_plan_refine_round_is_a_single_call(live_cache):
    query = "react vs vue"
    chain = _by_query(
        {"react vue comparison": _envelope(_hit("https://r.com"))},
        default=json.dumps({"results": []}),
    )

    with (
        patch.object(server, "_run_configured_search", chain),
        patch(
            "wet.sources.search_strategies.rewrite_query",
            AsyncMock(side_effect=["react vue comparison", None]),
        ),
    ):
        result = payload(
            await server.search("search", query=query, strategy="plan", refine=True)
        )

    queries = [c["query"] for c in _calls(chain)]
    assert sorted(queries[:3]) == sorted([query, "react", "vue"])
    assert queries[3:] == ["react vue comparison"]
    assert result["results"][0]["url"] == "https://r.com"


# ---------------------------------------------------------------------------
# research: academic TTL
# ---------------------------------------------------------------------------


def _research_params(query: str, **overrides) -> dict:
    params = {
        "query": query,
        "max_results": 10,
        "time_range": None,
        "language": None,
        "include_domains": None,
        "exclude_domains": None,
        "parallel": False,
    }
    params.update(overrides)
    return params


async def test_research_is_cached_with_the_academic_ttl(live_cache):
    research = AsyncMock(return_value=_envelope(_hit("https://arxiv.org/abs/1")))

    with patch.object(server, "_do_research", research):
        await server.search("research", query="attention mechanism")

    assert _row_ttl(
        live_cache, "research", _research_params("attention mechanism")
    ) == (604800)


async def test_research_with_a_time_filter_is_cached_briefly(live_cache):
    research = AsyncMock(return_value=_envelope(_hit("https://arxiv.org/abs/1")))

    with patch.object(server, "_do_research", research):
        await server.search("research", query="attention", time_range="month")

    params = _research_params("attention", time_range="month")
    assert _row_ttl(live_cache, "research", params) == 300
