"""Keyless Parallel web search over Streamable HTTP MCP."""

from __future__ import annotations

import asyncio
import json
import re
from contextlib import suppress
from urllib.parse import urlsplit

import httpx

from wet import __version__
from wet.sources.search_backends import _search_keyless, _SearchHTTPError

_CLIENT = "n24q02m-wet"
_PROTOCOL = "2025-03-26"
_TIMEOUT = 25
_MAX_BYTES = 2 * 1024 * 1024
_SITE = re.compile(r"(?<!\S)(-?)site:([^\s]+)", re.IGNORECASE)
_QUESTION_WORDS = frozenset(
    "what which how when where who why do does is are the a an".split()
)


def _domain(value: str) -> str:
    domain = value.strip().rstrip(".").encode("idna").decode("ascii").lower()
    if not all(
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label)
        for label in domain.split(".")
    ):
        raise ValueError("Expected a bare domain")
    return domain


def _matches(host: str, domains: set[str]) -> bool:
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def _arguments(query, include, exclude, sites, language, time_range, categories):
    objective = f"Find web results for this request: {query}"
    if include:
        objective += f"\nOnly use these domains: {', '.join(sorted(include))}."
    if exclude:
        objective += f"\nExclude these domains: {', '.join(sorted(exclude))}."
    if language:
        objective += f"\nPrefer results in this language: {language}."
    if time_range in {"day", "week", "month", "year"}:
        objective += f"\nPrefer results from the past {time_range}."
    if categories and categories != "general":
        objective += f"\nSearch category: {categories}."

    words = _SITE.sub("", query).replace('"', "").split()
    keywords = [
        word for word in words if word.strip("?,.!").lower() not in _QUESTION_WORDS
    ]
    words = keywords or words
    if len(words) == 1:
        words = ["resources", "about", *words]
    elif len(words) == 2:
        words = [*words, "resources"]
    elif not words:
        words = ["pages", "from", "this", "domain"]
    scopes = sorted(sites or include)
    if not scopes or len(scopes) > 3:
        scopes = [""]
    budget = 5 if scopes[0] else 6
    starts = list(range(0, len(words), budget))
    if len(starts) > 3:
        starts = [starts[0], starts[1], starts[-1]]
    queries = []
    for start in starts:
        focus = " ".join(words[min(start, max(0, len(words) - 3)) : start + budget])
        for scope in scopes:
            candidate = f"{focus} site:{scope}" if scope else focus
            if candidate not in queries:
                queries.append(candidate)
    return {"objective": objective, "search_queries": queries[:3]}


def _rpc_result(message, request_id):
    if (
        not isinstance(message, dict)
        or type(message.get("id")) is not int
        or message["id"] != request_id
    ):
        return None
    if message.get("error") is not None or not isinstance(message.get("result"), dict):
        raise ValueError("Parallel MCP returned an RPC error")
    return message["result"]


async def _read_result(response: httpx.Response, request_id: int) -> dict:
    media_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
    if media_type not in {"application/json", "text/event-stream"}:
        raise ValueError("Unexpected Parallel MCP response type")
    buffer = bytearray()
    data = []
    size = 0
    skip_lf = False
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > _MAX_BYTES:
            raise ValueError("Parallel MCP response too large")
        if media_type == "application/json":
            buffer.extend(chunk)
            continue
        start = 0
        for delimiter in re.finditer(rb"[\r\n]", chunk):
            end = delimiter.start()
            buffer.extend(chunk[start:end])
            start = end + 1
            if skip_lf and not buffer and delimiter[0] == b"\n":
                skip_lf = False
                continue
            skip_lf = delimiter[0] == b"\r"
            if buffer.startswith(b"data:"):
                data.append(bytes(buffer[5:]).removeprefix(b" "))
            elif not buffer and data:
                result = _rpc_result(json.loads(b"\n".join(data)), request_id)
                if result is not None:
                    return result
                data.clear()
            buffer.clear()
        buffer.extend(chunk[start:])
    if media_type == "application/json":
        result = _rpc_result(json.loads(buffer), request_id)
        if result is not None:
            return result
    raise ValueError("Parallel MCP response ended without the requested result")


class ParallelBackend:
    name = "parallel"
    _URL = "https://mcp.parallel.ai/mcp"

    async def _call_search(self, arguments: dict) -> dict:
        headers = {
            "Accept": "application/json, text/event-stream",
            "User-Agent": f"{_CLIENT}/{__version__}",
        }
        async with httpx.AsyncClient(headers=headers) as client:
            session_id = None
            session_headers = {}

            async def post(method, request_id=None, params=None):
                nonlocal session_id
                payload = {"jsonrpc": "2.0", "method": method}
                if request_id is not None:
                    payload["id"] = request_id
                if params is not None:
                    payload["params"] = params
                async with client.stream(
                    "POST", self._URL, json=payload, headers=session_headers
                ) as response:
                    if method == "initialize":
                        session_id = response.headers.get("Mcp-Session-Id")
                    if response.is_error or response.is_redirect:
                        raise _SearchHTTPError("Parallel", response.status_code)
                    return (
                        await _read_result(response, request_id)
                        if request_id is not None
                        else None
                    )

            try:
                async with asyncio.timeout(_TIMEOUT):
                    init = await post(
                        "initialize",
                        1,
                        {
                            "protocolVersion": _PROTOCOL,
                            "capabilities": {},
                            "clientInfo": {"name": _CLIENT, "version": __version__},
                        },
                    )
                    if not init or init.get("protocolVersion") != _PROTOCOL:
                        raise ValueError("Unsupported Parallel MCP protocol version")
                    session_headers["MCP-Protocol-Version"] = _PROTOCOL
                    if session_id:
                        session_headers["Mcp-Session-Id"] = session_id
                    await post("notifications/initialized")
                    result = await post(
                        "tools/call", 2, {"name": "web_search", "arguments": arguments}
                    )
            finally:
                if session_id:
                    with suppress(httpx.HTTPError, TimeoutError):
                        async with (
                            asyncio.timeout(2),
                            client.stream(
                                "DELETE",
                                self._URL,
                                headers={
                                    "Mcp-Session-Id": session_id,
                                    "MCP-Protocol-Version": _PROTOCOL,
                                },
                            ),
                        ):
                            pass
        if result is None or result.get("isError"):
            raise ValueError("Parallel web_search failed")
        data = result.get("structuredContent")
        if data is None:
            data = next(
                json.loads(block["text"])
                for block in result.get("content", [])
                if block.get("type") == "text"
            )
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            raise ValueError("Missing Parallel web_search results")
        return data

    async def search(
        self,
        query: str,
        max_results: int = 10,
        time_range=None,
        language=None,
        include_domains=None,
        exclude_domains=None,
        categories="general",
        region=None,
    ) -> str:
        async def attempt() -> str:
            include = {_domain(domain) for domain in include_domains or []}
            exclude = {_domain(domain) for domain in exclude_domains or []}
            sites = set()
            for sign, value in _SITE.findall(query):
                domain = _domain(urlsplit("//" + value).hostname or "")
                (exclude if sign else sites).add(domain)
            arguments = _arguments(
                query, include, exclude, sites, language, time_range, categories
            )
            data = await self._call_search(arguments)
            rows = []
            for item in data["results"]:
                if not isinstance(item, dict) or not isinstance(item.get("url"), str):
                    continue
                url = item["url"]
                try:
                    parsed = urlsplit(url)
                    host = _domain(parsed.hostname or "")
                except ValueError:
                    continue
                if (
                    parsed.scheme not in {"http", "https"}
                    or (include and not _matches(host, include))
                    or (sites and not _matches(host, sites))
                    or _matches(host, exclude)
                ):
                    continue
                excerpts = item.get("excerpts")
                rows.append(
                    {
                        "url": url,
                        "title": item.get("title") or "",
                        "snippet": " ".join(
                            part for part in excerpts if isinstance(part, str)
                        )[:500]
                        if isinstance(excerpts, list)
                        else "",
                        "source": self.name,
                    }
                )
                if len(rows) >= max(1, max_results):
                    break
            return json.dumps(
                {"results": rows, "total": len(rows), "query": query},
                ensure_ascii=False,
            )

        return await _search_keyless(attempt, "Parallel")
