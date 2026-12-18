from __future__ import annotations

import asyncio
import json
import socket
from unittest.mock import AsyncMock

import httpx
import pytest

from wet import __version__
from wet.handlers.config_handlers import config_status_providers
from wet.sources import parallel_search
from wet.sources.parallel_search import ParallelBackend
from wet.sources.search_backends import (
    KeenableBackend,
    chain_backend_names,
    has_uvx_runnable_backend,
    run_search_chain,
    search_backend_from_env,
    search_backends_from_env,
)

_ROWS = [
    {"url": "https://docs.python.org.evil.test/", "title": "Wrong suffix"},
    {"url": "https://archive.docs.python.org/", "title": "Excluded"},
    {"url": "https://python.org/", "title": "Outside site:"},
    {
        "url": "https://docs.python.org/3/",
        "title": "Python docs",
        "excerpts": ["Python", "docs"],
    },
    {"url": "https://tutorial.docs.python.org/", "title": "Subdomain"},
]


class OpenEventStream(httpx.AsyncByteStream):
    def __init__(self, payload):
        self.payload = payload
        self.closed = False
        self.reached_idle = False

    async def __aiter__(self):
        yield b': ping\r\ndata: {"jsonrpc":"2.0","method":"notifications/progress"}\r'
        yield b'\n\r\ndata: {"jsonrpc":"2.0","id":99,"result":{}}\n\n'
        yield b"data: " + json.dumps(self.payload).encode() + b"\n\n"
        self.reached_idle = True
        await asyncio.Event().wait()

    async def aclose(self):
        self.closed = True


@pytest.fixture
def install_transport(monkeypatch):
    client = httpx.AsyncClient

    def install(handler):
        monkeypatch.setattr(
            parallel_search.httpx,
            "AsyncClient",
            lambda **kwargs: client(transport=httpx.MockTransport(handler), **kwargs),
        )

    return install


@pytest.mark.parametrize("streaming", [False, True])
async def test_parallel_requests_and_cleanup(install_transport, streaming):
    requests = []
    streams = []

    def handler(request):
        assert str(request.url) == "https://mcp.parallel.ai/mcp"
        assert request.headers["User-Agent"] == f"n24q02m-wet/{__version__}"
        assert "authorization" not in request.headers
        if request.method == "DELETE":
            assert request.headers["Mcp-Session-Id"] == "test-session"
            assert request.headers["Mcp-Protocol-Version"] == "2025-03-26"
            assert all(stream.closed for stream in streams)
            requests.append("DELETE")
            return httpx.Response(405)
        body = json.loads(request.content)
        method = body["method"]
        requests.append(method)
        if method == "initialize":
            assert "Mcp-Session-Id" not in request.headers
            assert body["params"]["clientInfo"] == {
                "name": "n24q02m-wet",
                "version": __version__,
            }
            data = {"protocolVersion": "2025-03-26"}
        else:
            assert request.headers["Mcp-Session-Id"] == "test-session"
            assert request.headers["Mcp-Protocol-Version"] == "2025-03-26"
            if method == "notifications/initialized":
                assert "id" not in body
                return httpx.Response(202)
            assert body["params"]["name"] == "web_search"
            args = body["params"]["arguments"]
            assert args["objective"] == "Find web results for this request: Python"
            assert args["search_queries"] == ["resources about Python"]
            if streaming:
                data = {"structuredContent": {"results": _ROWS}}
            else:
                data = {
                    "content": [
                        {"type": "text", "text": json.dumps({"results": _ROWS})}
                    ]
                }
        message = {"jsonrpc": "2.0", "id": body["id"], "result": data}
        headers = {"Mcp-Session-Id": "test-session"} if method == "initialize" else {}
        if not streaming:
            return httpx.Response(200, json=message, headers=headers)
        stream = OpenEventStream(message)
        streams.append(stream)
        return httpx.Response(
            200, headers={**headers, "Content-Type": "text/event-stream"}, stream=stream
        )

    install_transport(handler)
    payload = json.loads(
        await asyncio.wait_for(ParallelBackend().search("Python"), timeout=1)
    )
    assert payload["results"][3] == {
        "url": "https://docs.python.org/3/",
        "title": "Python docs",
        "snippet": "Python docs",
        "source": "parallel",
    }
    assert requests == [
        "initialize",
        "notifications/initialized",
        "tools/call",
        "DELETE",
    ]
    assert all(stream.closed and not stream.reached_idle for stream in streams)


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (
            "How do Python async generators work?",
            "Python async generators work? site:docs.python.org",
        ),
        (
            "Python asyncio task groups cancellation timeouts exception handling examples and reference site:docs.python.org",
            "Python asyncio task groups cancellation site:docs.python.org",
        ),
    ],
)
async def test_parallel_arguments_and_strict_domains(monkeypatch, query, expected):
    call = AsyncMock(return_value={"results": _ROWS})
    monkeypatch.setattr(ParallelBackend, "_call_search", call)
    result = json.loads(
        await ParallelBackend().search(
            query,
            include_domains=["DOCS.PYTHON.ORG."],
            exclude_domains=["archive.docs.python.org"],
            language="en",
            time_range="week",
            categories="science",
            max_results=1,
        )
    )
    assert call.await_args is not None
    arguments = call.await_args.args[0]
    assert query in arguments["objective"]
    assert "past week" in arguments["objective"]
    assert "science" in arguments["objective"]
    assert "language: en" in arguments["objective"]
    assert arguments["search_queries"][0] == expected
    assert len(arguments["search_queries"]) == len(set(arguments["search_queries"]))
    assert all(3 <= len(part.split()) <= 6 for part in arguments["search_queries"])
    assert [row["url"] for row in result["results"]] == ["https://docs.python.org/3/"]


async def test_inline_domains_are_enforced_without_explicit_filters(monkeypatch):
    monkeypatch.setattr(
        ParallelBackend, "_call_search", AsyncMock(return_value={"results": _ROWS})
    )
    payload = json.loads(
        await ParallelBackend().search(
            "Python site:docs.python.org/3/ -site:archive.docs.python.org"
        )
    )
    assert [row["url"] for row in payload["results"]] == [
        "https://docs.python.org/3/",
        "https://tutorial.docs.python.org/",
    ]


@pytest.mark.parametrize(
    "failure", ["http", "init", "rpc", "tool", "oversize", "timeout"]
)
async def test_parallel_cleans_up_after_failure(
    monkeypatch, install_transport, failure
):
    cleanup = []
    idle = OpenEventStream({"id": 99, "result": {}})

    async def handler(request):
        if request.method == "DELETE":
            assert request.headers["User-Agent"] == f"n24q02m-wet/{__version__}"
            cleanup.append(request.headers["Mcp-Session-Id"])
            raise httpx.ConnectError("cleanup unavailable")
        body = json.loads(request.content)
        if body["method"] == "initialize":
            return httpx.Response(
                200,
                json={
                    "id": 1,
                    "result": {
                        "protocolVersion": "unsupported"
                        if failure == "init"
                        else "2025-03-26"
                    },
                },
                headers={"Mcp-Session-Id": "test-session"},
            )
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        if failure == "http":
            return httpx.Response(429)
        if failure == "rpc":
            return httpx.Response(200, json={"id": 2, "error": {"code": -32603}})
        if failure == "tool":
            return httpx.Response(200, json={"id": 2, "result": {"isError": True}})
        if failure == "oversize":
            return httpx.Response(
                200,
                content=b"x" * (parallel_search._MAX_BYTES + 1),
                headers={"Content-Type": "application/json"},
            )
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, stream=idle
        )

    if failure == "timeout":
        monkeypatch.setattr(parallel_search, "_TIMEOUT", 0.05)
    install_transport(handler)
    response = json.loads(await ParallelBackend().search("Python programming tutorial"))
    assert response["error"].startswith("Parallel")
    assert cleanup == ["test-session"]
    if failure == "timeout":
        assert idle.reached_idle and idle.closed


@pytest.mark.parametrize("configured", [None, "parallel", "keenable,firecrawl"])
async def test_opt_in_listing_matches_execution(monkeypatch, configured):
    if configured is None:
        monkeypatch.delenv("SEARCH_BACKENDS", raising=False)
        assert chain_backend_names() == ["tavily", "keenable", "firecrawl"]
    else:
        monkeypatch.setenv("SEARCH_BACKENDS", configured)
    monkeypatch.delenv("SEARCH_BACKEND", raising=False)
    selected = configured == "parallel"
    assert config_status_providers()["providers"]["parallel"]["enabled"] is selected
    assert (
        "parallel" in [backend.name for backend in search_backends_from_env()]
    ) is selected
    assert has_uvx_runnable_backend()

    calls = AsyncMock(
        return_value=json.dumps({"results": [{"url": "https://example.com/"}]})
    )
    monkeypatch.setattr(ParallelBackend, "search", calls)
    monkeypatch.setattr(
        KeenableBackend, "search", calls if not selected else AsyncMock()
    )
    payload = json.loads(await run_search_chain("Python", max_results=1))
    assert payload["search_backend"]["selected"] == (
        "parallel" if selected else "keenable"
    )
    assert ("parallel" in payload["search_backend"]["attempted"]) is selected


def test_legacy_explicit_backend(monkeypatch):
    monkeypatch.setenv("SEARCH_BACKEND", "parallel")
    assert isinstance(search_backend_from_env(), ParallelBackend)


async def test_proxy_failure_uses_existing_fallback(monkeypatch):
    monkeypatch.setenv("SEARCH_BACKENDS", "parallel,keenable")
    fallback = AsyncMock(
        return_value=json.dumps({"results": [{"url": "https://example.com/"}]})
    )
    monkeypatch.setattr(KeenableBackend, "search", fallback)
    for var in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    with socket.socket() as blocked_proxy:
        blocked_proxy.bind(("127.0.0.1", 0))
        proxy_url = f"http://127.0.0.1:{blocked_proxy.getsockname()[1]}"
        monkeypatch.setenv("HTTPS_PROXY", proxy_url)
        monkeypatch.setenv("https_proxy", proxy_url)
        monkeypatch.setenv("NO_PROXY", "")
        monkeypatch.setenv("no_proxy", "")
        response = json.loads(await run_search_chain("Python"))
    assert response["search_backend"]["attempted"] == ["parallel", "keenable"]
    assert response["search_backend"]["selected"] == "keenable"
    fallback.assert_awaited_once()
