"""Crawl + extract integration.

The ``extract`` action now delegates to ``hull_web.scraper.ScrapingAgent``
(5-strategy chain: ``basic_http`` → ``tls_spoof`` → ``api_direct`` →
``headless`` → ``patchright``, plus optional ``captcha``). Phase 1 spec
§4.2/§5.5: drop direct Crawl4AI usage from the extract path; consume
web-core primitives so escalation, robots.txt + selector-inference are
shared with sibling consumers.

The ``crawl``, ``sitemap``, ``list_media`` paths still rely on the legacy
Crawl4AI browser pool, one browser per namespace, for now (Phase 1 keeps
wet-local media; crawl + sitemap migration is out of scope for v1.x.y per spec §5.7
contribute-back roadmap). Crawl4AI is reached via ``hull_web``'s
transitive dependency, so we no longer require a direct
``crawl4ai`` entry in ``pyproject.toml``.
"""

from __future__ import annotations

import asyncio
import collections
import json
import os
import tempfile
import time
import weakref
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urljoin, urlparse

import httpx
from hull_web.scraper import ScrapingAgent
from hull_web.scraper.strategies import (
    BasicHTTPStrategy,
    HeadlessStrategy,
    TLSSpoofStrategy,
)
from loguru import logger

from wet.config import settings
from wet.runtime import DEFAULT_NAMESPACE, current_sub, sub_root
from wet.security import is_safe_url
from wet.security import safe_httpx_client as _safe_httpx_client
from wet.sources._smart_chunks import smart_chunks
from wet.sources.resilience import (
    CircuitOpenError,
    OutcomeReportingStrategy,
    RetryingHttpClient,
    extract_breaker,
    host_key,
    is_transient_curl_error,
    is_transient_headless_error,
    is_transient_status,
    observe_fetches,
    request_with_retry,
)

if TYPE_CHECKING:
    from crawl4ai import AsyncWebCrawler as _AsyncWebCrawlerType
    from crawl4ai import BrowserConfig as _BrowserConfigType
    from crawl4ai import CrawlerRunConfig as _CrawlerRunConfigType
    from hull_core.auth.users import PathScope

    AsyncWebCrawler = _AsyncWebCrawlerType
    BrowserConfig = _BrowserConfigType
    CrawlerRunConfig = _CrawlerRunConfigType
else:
    AsyncWebCrawler: Any = None
    BrowserConfig: Any = None
    CrawlerRunConfig: Any = None


def _ensure_crawl4ai() -> None:
    """Import heavy crawl4ai types lazily while keeping patchable globals."""
    global AsyncWebCrawler, BrowserConfig, CrawlerRunConfig
    if (
        AsyncWebCrawler is not None
        and BrowserConfig is not None
        and CrawlerRunConfig is not None
    ):
        return
    from crawl4ai import AsyncWebCrawler as real_awc
    from crawl4ai import BrowserConfig as real_bc
    from crawl4ai import CrawlerRunConfig as real_crc

    if AsyncWebCrawler is None:
        AsyncWebCrawler = real_awc
    if BrowserConfig is None:
        BrowserConfig = real_bc
    if CrawlerRunConfig is None:
        CrawlerRunConfig = real_crc


# Document extensions that markitdown handles better than Crawl4AI
_DOCUMENT_EXTENSIONS = {".pdf", ".docx", ".pptx", ".xlsx", ".doc", ".ppt", ".xls"}
_DOCUMENT_EXTENSIONS_TUPLE = tuple(_DOCUMENT_EXTENSIONS)

_MAX_CONVERT_FILES = 10

# Bounded HTTP fetch limits (GHSA-hv7x-73r7-c6pf hardening).
_REAL_ASYNC_CLIENT = httpx.AsyncClient
_MAX_FETCH_BYTES = 10 * 1024 * 1024
_FETCH_TIMEOUT_S = 60.0
_FETCH_CONCURRENCY = 4
_FETCH_SEMAPHORES: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Semaphore
] = weakref.WeakKeyDictionary()


def _get_fetch_semaphore() -> asyncio.Semaphore:
    """Return a per-event-loop semaphore capping concurrent outbound fetches."""
    loop = asyncio.get_running_loop()
    sem = _FETCH_SEMAPHORES.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(_FETCH_CONCURRENCY)
        _FETCH_SEMAPHORES[loop] = sem
    return sem


def _check_content_length(
    response: httpx.Response, *, max_bytes: int = _MAX_FETCH_BYTES
) -> None:
    """Reject responses whose declared Content-Length exceeds max_bytes."""
    raw_len = response.headers.get("content-length") if response.headers else None
    if raw_len is not None:
        try:
            length = int(raw_len)
        except ValueError:
            return
        if length > max_bytes:
            raise ValueError(
                f"Response Content-Length {raw_len} exceeds {max_bytes} byte limit"
            )


def _check_response_size(
    response: httpx.Response, *, max_bytes: int = _MAX_FETCH_BYTES
) -> None:
    """Reject responses whose declared Content-Length or body exceeds max_bytes."""
    _check_content_length(response, max_bytes=max_bytes)
    content = getattr(response, "content", None)
    if isinstance(content, (bytes, bytearray)) and len(content) > max_bytes:
        raise ValueError(
            f"Response body size {len(content)} exceeds {max_bytes} byte limit"
        )


async def _read_bounded_response(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    follow_redirects: bool | None = None,
    max_bytes: int = _MAX_FETCH_BYTES,
) -> httpx.Response:
    """Execute an HTTP request while enforcing wire and decoded byte caps."""
    if not isinstance(client, _REAL_ASYNC_CLIENT):
        if follow_redirects is None:
            resp = await client.get(url)
        else:
            resp = await client.get(url, follow_redirects=follow_redirects)
        if not (getattr(resp, "is_redirect", False) and follow_redirects is False):
            _check_response_size(resp, max_bytes=max_bytes)
        return resp

    stream_follow = (
        httpx.USE_CLIENT_DEFAULT if follow_redirects is None else follow_redirects
    )
    async with client.stream(method, url, follow_redirects=stream_follow) as resp:
        if resp.is_redirect and follow_redirects is False:
            return httpx.Response(
                status_code=resp.status_code,
                headers=resp.headers,
                request=resp.request,
            )
        _check_content_length(resp, max_bytes=max_bytes)
        buf = bytearray()
        async for chunk in resp.aiter_bytes():
            if resp.num_bytes_downloaded > max_bytes:
                raise ValueError(
                    f"Response wire size {resp.num_bytes_downloaded} exceeds {max_bytes} byte limit"
                )
            buf.extend(chunk)
            if len(buf) > max_bytes:
                raise ValueError(
                    f"Response body size {len(buf)} exceeds {max_bytes} byte limit"
                )
        return httpx.Response(
            status_code=resp.status_code,
            headers=resp.headers,
            content=bytes(buf),
            request=resp.request,
            extensions=resp.extensions,
        )


_LOCAL_CONVERT_EXTENSIONS = _DOCUMENT_EXTENSIONS | {
    ".csv",
    ".json",
    ".xml",
    ".html",
    ".htm",
    ".epub",
    ".txt",
    ".md",
    ".rst",
    ".log",
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".bmp",
    ".tiff",
}

# ---------------------------------------------------------------------------
# Browser pool (one browser per namespace)
# ---------------------------------------------------------------------------

# Per-process browser data directory to prevent Playwright lock deadlock
# when multiple MCP server instances run simultaneously.
_BROWSER_DATA_DIR = str(Path(tempfile.gettempdir()) / f"wet-browser-{os.getpid()}")

# Maximum number of concurrent browser operations.  Each operation uses a
# tab/page inside its namespace's browser, so we can safely allow several in
# parallel without starting extra browser processes.
_MAX_CONCURRENT_OPS = 6

# Live browsers at once, one per namespace. A Chromium process takes roughly
# 150-300 MB, so four fit a small host. The no-auth and token modes use a
# single namespace and never reach the limit. A new user at the limit closes
# the least recently used idle browser, or waits while every browser is in use.
_MAX_USER_BROWSERS = 4

# Bound on that wait when TOOL_TIMEOUT is 0 (no tool timeout), in seconds.
_BROWSER_WAIT_WITHOUT_TOOL_TIMEOUT = 60.0


class BrowsersBusyError(RuntimeError):
    """Every browser stayed in use for as long as a new user may wait."""


def _browser_wait_seconds() -> float:
    """How long a new user waits for a browser while all of them are in use.

    Half the tool timeout: a browser that frees up in time still leaves half
    the budget for the page loads, and the caller gets a clear error before
    the tool timeout ends the call. Without a tool timeout the wait is still
    bounded, by ``_BROWSER_WAIT_WITHOUT_TOOL_TIMEOUT``.
    """
    if settings.tool_timeout > 0:
        return settings.tool_timeout / 2
    return _BROWSER_WAIT_WITHOUT_TOOL_TIMEOUT


@dataclass
class _LiveBrowser:
    """A started browser, its profile dir and its open leases."""

    crawler: AsyncWebCrawler
    stealth: bool
    data_dir: str
    leases: int = 0


# Live browsers by namespace, least recently used first. Guarded by the pool
# condition, created lazily like the semaphore below.
_browsers: collections.OrderedDict[str, _LiveBrowser] = collections.OrderedDict()
_pool_cond: asyncio.Condition | None = None

# Semaphore to limit concurrent browser operations across all callers.
_browser_semaphore: asyncio.Semaphore | None = None


def _get_pool_cond() -> asyncio.Condition:
    """Return the condition guarding ``_browsers``, creating it lazily."""
    global _pool_cond
    if _pool_cond is None:
        _pool_cond = asyncio.Condition()
    return _pool_cond


def _browser_data_dir(namespace: str) -> str:
    """The Crawl4AI profile dir of ``namespace``.

    The ``default`` namespace of the single-user modes keeps the per-process
    temp dir; each user of a multi-user server gets a per-process dir under
    their own ``sub_root``.
    """
    if namespace == DEFAULT_NAMESPACE:
        return _BROWSER_DATA_DIR
    return str(sub_root(namespace) / f"browser-{os.getpid()}")


def _browser_config(
    stealth: bool = False, user_data_dir: str | None = None
) -> BrowserConfig:
    """Create BrowserConfig with an isolated data directory (per process by default)."""
    _ensure_crawl4ai()
    extra_args: list[str] = []

    # Docker/CI/Cloudflare-Containers environments need --no-sandbox (Chromium
    # cannot use the SUID sandbox inside unprivileged containers). CF Containers
    # do not create the ``/.dockerenv`` marker nor set ``container``, so fall
    # back to the HTTP-transport signal (any HTTP daemon deployment is a
    # container) to keep chromium launchable there.
    from wet.transport_check import _is_http_transport

    if (
        os.path.exists("/.dockerenv")
        or os.environ.get("container")
        or _is_http_transport()
    ):
        extra_args += ["--no-sandbox", "--disable-dev-shm-usage"]

    return BrowserConfig(
        headless=True,
        enable_stealth=stealth,
        verbose=False,
        user_data_dir=user_data_dir or _BROWSER_DATA_DIR,
        extra_args=extra_args,
    )


def _get_semaphore() -> asyncio.Semaphore:
    """Return the module-level semaphore, creating it lazily.

    The semaphore is created lazily because it must be bound to the
    running event loop at creation time.
    """
    global _browser_semaphore
    if _browser_semaphore is None:
        _browser_semaphore = asyncio.Semaphore(_MAX_CONCURRENT_OPS)
    return _browser_semaphore


def _crawler_run_config() -> CrawlerRunConfig:
    """Build the shared Crawl4AI run policy for legacy crawler actions."""
    _ensure_crawl4ai()
    return CrawlerRunConfig(
        verbose=False,
        check_robots_txt=settings.respect_robots_txt,
    )


def _cleanup_browser_data_dir(path: str | None = None) -> None:
    """Remove browser data directory to clear stale locks and state."""
    import shutil

    try:
        data_dir = Path(path or _BROWSER_DATA_DIR)
        if data_dir.exists():
            shutil.rmtree(data_dir, ignore_errors=True)
            logger.debug(f"Cleaned browser data dir: {data_dir}")
    except Exception as exc:
        logger.debug(f"Error cleaning browser data dir: {exc}")


async def _close_browser(namespace: str, *, keep_profile: bool = False) -> None:
    """Close the browser of ``namespace``; the caller holds the pool condition.

    A user's profile dir is removed with the browser unless *keep_profile*;
    the per-process dir of the single-user modes always stays.
    """
    live = _browsers.pop(namespace)
    # A slot is free now: wake callers waiting for one.
    _get_pool_cond().notify_all()
    try:
        await live.crawler.__aexit__(None, None, None)
    except Exception as exc:
        logger.debug(f"Error closing old crawler: {exc}")
    if not keep_profile and live.data_dir != _BROWSER_DATA_DIR:
        _cleanup_browser_data_dir(live.data_dir)


async def _get_crawler(stealth: bool = False) -> AsyncWebCrawler:
    """Lease the caller's AsyncWebCrawler, creating one if necessary.

    Each namespace has its own browser and profile dir (see
    ``_browser_data_dir``). End the lease with :func:`_release_crawler`.

    If the requested *stealth* mode differs from the namespace's browser the
    old browser is shut down and a new one is started.  This should rarely
    happen in practice since most calls use the same stealth setting.

    A namespace without a browser while ``_MAX_USER_BROWSERS`` are live
    first closes the least recently used idle one, or waits until one is idle;
    :class:`BrowsersBusyError` ends a wait longer than
    :func:`_browser_wait_seconds`.

    On failure (e.g. Playwright connection corrupted after browser recycle),
    retries once with a fresh browser data directory.
    """
    namespace = current_sub()
    cond = _get_pool_cond()
    loop = asyncio.get_running_loop()
    deadline: float | None = None

    async with cond:
        while True:
            live = _browsers.get(namespace)
            # Reuse the namespace's browser if stealth matches
            if live is not None and live.stealth == stealth:
                live.leases += 1
                _browsers.move_to_end(namespace)
                return live.crawler

            # Tear down the namespace's browser with a different stealth mode,
            # but never while a caller still holds a lease on it: closing it
            # would abort that caller's fetch. Wait until the last lease ends.
            if live is not None and live.leases:
                if deadline is None:
                    deadline = loop.time() + _browser_wait_seconds()
                try:
                    await asyncio.wait_for(cond.wait(), deadline - loop.time())
                except TimeoutError:
                    raise BrowsersBusyError(
                        f"the browser of this namespace is in use with a "
                        f"different stealth mode, and was not free within "
                        f"{_browser_wait_seconds():g}s. Try again in a moment."
                    ) from None
                continue
            if live is not None:
                logger.debug(f"Recycling browser (stealth {live.stealth} -> {stealth})")
                await _close_browser(namespace, keep_profile=True)
                break

            if len(_browsers) < _MAX_USER_BROWSERS:
                break
            idle = next(
                (ns for ns, other in _browsers.items() if not other.leases), None
            )
            if idle is None:
                if deadline is None:
                    deadline = loop.time() + _browser_wait_seconds()
                try:
                    await asyncio.wait_for(cond.wait(), deadline - loop.time())
                except TimeoutError:
                    raise BrowsersBusyError(
                        f"all {_MAX_USER_BROWSERS} browsers of this server are "
                        f"in use, and none was free within "
                        f"{_browser_wait_seconds():g}s. Try again in a moment."
                    ) from None
            else:
                logger.info("Closing the least recently used idle browser")
                await _close_browser(idle)

        # Start a fresh browser (retry once on failure)
        _ensure_crawl4ai()
        data_dir = _browser_data_dir(namespace)
        for attempt in range(2):
            logger.info(f"Starting shared browser (stealth={stealth})...")
            crawler = AsyncWebCrawler(
                verbose=False,
                config=_browser_config(stealth, data_dir),
            )
            try:
                await crawler.__aenter__()
                _browsers[namespace] = _LiveBrowser(crawler, stealth, data_dir, 1)
                logger.info("Shared browser started")
                return crawler
            except Exception:
                if attempt == 0:
                    logger.warning(
                        "Browser start failed, retrying with fresh data dir..."
                    )
                    _cleanup_browser_data_dir(data_dir)
                else:
                    logger.error("Failed to start shared browser after retry")
                    raise

        raise RuntimeError("Failed to start shared browser")


async def _release_crawler(crawler: AsyncWebCrawler) -> None:
    """End a lease taken with :func:`_get_crawler`.

    A browser that was closed meanwhile (a stealth recycle) has no lease left.
    """
    cond = _get_pool_cond()
    async with cond:
        for live in _browsers.values():
            if live.crawler is crawler:
                live.leases -= 1
                cond.notify_all()
                return


async def shutdown_crawler() -> None:
    """Shut down every browser (called during server shutdown)."""
    global _browser_semaphore

    async with _get_pool_cond():
        if _browsers:
            logger.info("Shutting down shared browsers...")
            for namespace in list(_browsers):
                await _close_browser(namespace)
            logger.info("Shared browsers shut down")
        _browser_semaphore = None
        _scraping_agents.clear()


# ---------------------------------------------------------------------------
# ScrapingAgent (web-core), one per namespace — used by extract()
# ---------------------------------------------------------------------------

# Live agents at once. The native headless leg opens and closes its browser
# on every scrape, so an agent mostly holds its learned strategy order and
# robots.txt cache. A dropped agent is rebuilt on the user's next extract with
# the same persisted identity seed.
_MAX_USER_AGENTS = 32

# Agents by namespace, least recently used first.
_scraping_agents: collections.OrderedDict[str, ScrapingAgent] = (
    collections.OrderedDict()
)
_agent_lock = asyncio.Lock()


def _resolve_identity() -> Any:
    """One seeded IdentityProfile for the chain; None when the extra is absent.

    ImportError is expected on slim installs (``n24q02m-hull[identity]`` not
    installed): warn once and keep legacy behavior instead of failing
    extraction. Any other error propagates - a broken identity layer is a bug.
    """
    try:
        from hull_web.fingerprint import build_identity

        from wet.identity import get_or_create_identity_seed
    except ImportError:
        return None
    try:
        return build_identity(seed=get_or_create_identity_seed())
    except ImportError:
        # The [identity] extra itself is absent at runtime (no invisible_core):
        # same designed fallback as above - legacy behavior, warn once per build.
        logger.debug(
            "n24q02m-hull[identity] not installed; strategies run without seeded identity"
        )
        return None


def _build_headless_strategies(stealth: bool, identity: Any = None) -> dict[str, Any]:
    """Resolve the BROWSER_BACKENDS chain into named headless strategies.

    Each headless backend (native chromium / self-host browserless / stealth
    invisible engine) enters the
    agent chain as its own strategy, so the agent's existing
    escalate-on-validation-failure machinery provides runtime fallback between
    them (e.g. a 5xx/timeout on native advances to browserless).
    Backends whose credentials are missing are skipped with a warning. If the
    chain resolves to nothing AND local browser is NOT disabled, fall back to
    native so local extraction keeps a JS-render escalation; if local IS
    disabled with no cloud creds, the headless leg is intentionally absent
    (extract degrades to basic_http/tls_spoof).
    """
    from hull_web.browsers import BrowserlessClient
    from hull_web.scraper.strategies import RemoteRenderStrategy

    out: dict[str, Any] = {}
    for backend in settings.browser_backend_chain():
        try:
            if backend == "native":
                out["headless"] = HeadlessStrategy(
                    timeout=settings.crawler_timeout, stealth=stealth, identity=identity
                )
            elif backend == "browserless":
                client = BrowserlessClient(
                    settings.browserless_url,
                    token=settings.browserless_token,
                    timeout=settings.crawler_timeout,
                )
                out["browserless"] = RemoteRenderStrategy(client)
            elif backend == "invisible":
                from hull_web.browsers.invisible import InvisibleProvider
                from hull_web.scraper.strategies import InvisibleStrategy

                from wet.identity import (
                    get_or_create_identity_seed,
                    identity_profile_dir,
                )

                out["invisible"] = InvisibleStrategy(
                    timeout=settings.crawler_timeout,
                    provider=InvisibleProvider(
                        seed=get_or_create_identity_seed(),
                        profile_dir=identity_profile_dir(),
                        binary_path=os.environ.get("STEALTHFOX_BINARY"),
                    ),
                )
            else:
                logger.warning(f"Unknown browser backend {backend!r}; skipping")
        except ValueError as exc:
            logger.warning(f"Skipping browser backend {backend!r}: {exc}")
    if not out and not settings.disable_local_browser:
        out["headless"] = HeadlessStrategy(
            timeout=settings.crawler_timeout, stealth=stealth, identity=identity
        )
    return out


def _build_scraping_agent(stealth: bool = True) -> ScrapingAgent:
    """Build a ScrapingAgent with the canonical wet strategy chain.

    Order matches spec §4.2 escalation: ``basic_http`` → ``tls_spoof`` → the
    headless provider chain (``native`` / ``browserless`` / ``invisible``,
    resolved from BROWSER_BACKENDS). ``api_direct``/``patchright`` are
    intentionally omitted (api_direct rarely beats basic_http on arbitrary
    URLs; patchright pulls in heavier optional deps); ``captcha`` is appended
    separately as a key-gated tier (see _build_scraping_agent callers).

    When ``n24q02m-hull[identity]`` is installed, one seeded IdentityProfile is
    built (env/settings/persisted seed) and passed to every HTTP/TLS/headless
    strategy so the whole chain presents one coherent person. Without the
    extra, strategies run with legacy per-strategy behavior (warn once).

    ``respect_robots`` follows ``RESPECT_ROBOTS_TXT``. The setting defaults to
    False to preserve wet's historical behaviour for existing deployments.

    Legs that fetch without the retry layer report how they ended, so a
    transient failure on any of them is not cached as a definitive answer:
    ``tls_spoof`` (its status, and curl_cffi timeout/connection errors) and
    the local browser legs ``headless`` and ``invisible`` (the target's
    status). ``browserless`` and ``captcha`` return a fixed status of their
    own, which would overwrite a real signal, so they report nothing.
    """
    identity = _resolve_identity()
    strategies: dict[str, Any] = {
        "basic_http": BasicHTTPStrategy(
            timeout=settings.crawler_timeout,
            identity=identity,
            # Idempotent retry on transient failures; the factory keeps the
            # SSRF-guarded client.
            http_client=RetryingHttpClient(_safe_httpx_client),
        ),
        "tls_spoof": OutcomeReportingStrategy(
            TLSSpoofStrategy(timeout=settings.crawler_timeout, identity=identity),
            is_transient_error=is_transient_curl_error,
        ),
    }
    strategies.update(_build_headless_strategies(stealth, identity=identity))
    for name in ("headless", "invisible"):
        if name in strategies:
            strategies[name] = OutcomeReportingStrategy(
                strategies[name], is_transient_error=is_transient_headless_error
            )
    # Optional, key-gated CAPTCHA tier: appended LAST so it is only reached after
    # the lighter strategies fail validation (e.g. on a Cloudflare Turnstile).
    # Lazy-imported so the heavier CapSolver/patchright path loads only when a key
    # is set. Solves the captcha layer only, not IP reputation.
    if settings.capsolver_api_key:
        from hull_web.scraper.strategies import CaptchaStrategy

        strategies["captcha"] = CaptchaStrategy(
            capsolver_api_key=settings.capsolver_api_key
        )
    return ScrapingAgent(
        strategies=strategies,
        respect_robots=settings.respect_robots_txt,
    )


async def _get_scraping_agent(stealth: bool = True) -> ScrapingAgent:
    """Return the caller's ScrapingAgent, building one on first use.

    Each namespace has its own agent: strategy cache, robots cache and the
    identity seed persisted under its ``sub_root``. Beyond
    ``_MAX_USER_AGENTS`` the least recently used agent is dropped.
    """
    namespace = current_sub()
    async with _agent_lock:
        agent = _scraping_agents.get(namespace)
        if agent is not None:
            _scraping_agents.move_to_end(namespace)
            return agent
        logger.info("Initialising web-core ScrapingAgent")
        agent = _scraping_agents[namespace] = _build_scraping_agent(stealth=stealth)
        while len(_scraping_agents) > _MAX_USER_AGENTS:
            _scraping_agents.popitem(last=False)
        return agent


# ---------------------------------------------------------------------------
# Document conversion (markitdown)
# ---------------------------------------------------------------------------


def _is_document_url(url: str) -> bool:
    """Check if URL points to a document file (PDF, DOCX, etc.)."""
    path = urlparse(url).path.lower()
    return path.endswith(_DOCUMENT_EXTENSIONS_TUPLE)


def _detect_document_content_type(content_type: str) -> bool:
    """Check if HTTP Content-Type indicates a document file."""
    doc_types = (
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/msword",
        "application/vnd.ms-powerpoint",
        "application/vnd.ms-excel",
    )
    return content_type.startswith(doc_types)


async def _extract_with_markitdown(url: str) -> dict:
    """Download document and convert to Markdown via markitdown."""
    try:
        from markitdown import MarkItDown
    except ImportError:
        return {
            "url": url,
            "error": "markitdown not installed. Install with: pip install 'markitdown[pdf,docx,pptx]'",
        }

    try:
        async with (
            _get_fetch_semaphore(),
            asyncio.timeout(_FETCH_TIMEOUT_S),
            _safe_httpx_client(
                timeout=_FETCH_TIMEOUT_S, follow_redirects=True
            ) as client,
        ):
            if isinstance(client, _REAL_ASYNC_CLIENT):

                class _BoundedRequestClient:
                    async def request(
                        self, method: str, target_url: str, **_kw: Any
                    ) -> httpx.Response:
                        return await _read_bounded_response(
                            client, method, target_url, follow_redirects=True
                        )

                resp = await request_with_retry(
                    cast(httpx.AsyncClient, _BoundedRequestClient()), "GET", url
                )
            else:
                resp = await request_with_retry(client, "GET", url)
            resp.raise_for_status()
            _check_response_size(resp)

        # Write to temp file (markitdown needs file path with extension)
        import io

        ext = Path(urlparse(url).path).suffix.lower() or ".pdf"
        md = MarkItDown()
        result = await asyncio.to_thread(
            md.convert_stream, io.BytesIO(resp.content), file_extension=ext
        )

        return {
            "url": url,
            "title": Path(urlparse(url).path).stem,
            "content": result.text_content,
            "converter": "markitdown",
        }
    except Exception as e:
        logger.error(f"markitdown failed for {url}: {e}")
        return {"url": url, "error": f"Document conversion failed: {e}"}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


# Origins without an llms.txt, by (namespace, origin): each user's probes are
# remembered for that user, like the rest of their browsing state.
_LLMS_TXT_NEG_CACHE: dict[tuple[str, str], float] = {}
_LLMS_TXT_NEG_TTL_SECONDS = 600.0
_LLMS_TXT_MIN_CHARS = 80


def _should_probe_llms_txt(url: str) -> bool:
    """Return True when ``url`` is an llms.txt path or a docs root eligible for fast-path."""
    parsed = urlparse(url)
    path = (parsed.path or "").rstrip("/").lower()
    if path.endswith(("/llms.txt", "/llms-full.txt")):
        return True
    host = (parsed.hostname or "").lower()
    if host.startswith(("docs.", "developer.", "developers.")):
        return True
    return path in ("/docs", "/doc", "/documentation", "/api", "/guide")


async def probe_llms_txt(url: str) -> str | None:
    """Probe ``/llms-full.txt`` then ``/llms.txt`` on docs origins with negative caching."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    origin = f"{parsed.scheme}://{parsed.netloc}"
    neg_key = (current_sub(), origin)
    now = time.monotonic()
    neg_until = _LLMS_TXT_NEG_CACHE.get(neg_key)
    if neg_until is not None and now < neg_until:
        return None

    candidates = (
        [url]
        if parsed.path.rstrip("/").lower().endswith(("/llms.txt", "/llms-full.txt"))
        else [f"{origin}/llms-full.txt", f"{origin}/llms.txt"]
    )
    try:
        async with (
            _get_fetch_semaphore(),
            asyncio.timeout(_FETCH_TIMEOUT_S),
            _safe_httpx_client(timeout=3.0, follow_redirects=True) as client,
        ):
            for candidate in candidates:
                if not is_safe_url(candidate):
                    continue
                resp = await _read_bounded_response(client, "GET", candidate)
                if resp.status_code != 200:
                    continue
                ctype = (resp.headers.get("content-type") or "").lower()
                if "text/html" in ctype:
                    continue
                body = (resp.text or "").strip()
                if (
                    len(body) >= _LLMS_TXT_MIN_CHARS
                    and "<html" not in body[:512].lower()
                ):
                    return body
    except Exception:
        pass

    _LLMS_TXT_NEG_CACHE[neg_key] = now + _LLMS_TXT_NEG_TTL_SECONDS
    return None


async def extract(
    urls: list[str],
    format: str = "markdown",
    stealth: bool = True,
    scan_full_page: bool = False,
    delay_before_return_html: float = 0.0,
    page_timeout: int = 60000,
) -> str:
    """Extract content from URLs via web-core ``ScrapingAgent``.

    The agent walks a 3-strategy chain (``basic_http`` → ``tls_spoof`` →
    ``headless``) with cache-recommended ordering and LLM selector
    inference fallback. Output is post-processed into smart-chunks dicts
    (``clean_text`` / ``markdown`` / ``structured_data`` / ``code_blocks``
    / ``metadata``) per spec §4.2.

    Args:
        urls: List of URLs to extract.
        format: Reserved for future use (smart-chunks always emit both
            markdown and clean_text). Accepted for backward compat.
        stealth: Forwarded to the headless strategy when the agent is
            built; ignored for already-instantiated agents.
        scan_full_page: Reserved (no-op under ScrapingAgent — escalation
            now relies on strategy chain rather than scroll injection).
        delay_before_return_html: Reserved (no-op).
        page_timeout: Reserved (no-op; per-strategy timeouts apply).

    Returns:
        JSON string of smart-chunks dicts (one per URL). Failed URLs
        produce ``{"url": ..., "error": "..."}`` entries. A failure caused
        by a transient error (connection error, timeout, HTTP
        429/502/503/504 or 520-524) also carries ``"transient": true``; a
        URL skipped because its host's circuit is open carries
        ``retry_after`` (seconds) instead.
    """
    del format, scan_full_page, delay_before_return_html, page_timeout  # reserved

    logger.info(f"Extracting content from {len(urls)} URLs via ScrapingAgent")

    agent = await _get_scraping_agent(stealth=stealth)
    sem = _get_semaphore()
    breaker = extract_breaker()

    async def fetch_url(url: str) -> dict[str, Any]:
        if _is_document_url(url):
            logger.info(f"Document URL detected, using markitdown: {url}")
            return await _extract_with_markitdown(url)

        if _should_probe_llms_txt(url):
            llms_body = await probe_llms_txt(url)
            if llms_body is not None:
                chunks = smart_chunks(
                    llms_body,
                    url=url,
                    strategy_used="llms_txt_fastpath",
                    latency_ms=0.0,
                )
                return {"url": url, **chunks}

        try:
            t0 = asyncio.get_event_loop().time()
            content = await agent.scrape(url)
            latency_ms = (asyncio.get_event_loop().time() - t0) * 1000.0
        except Exception as e:
            logger.error(f"Error extracting {url}: {e}")
            return {"url": url, "error": str(e)}

        strategy_used = ""
        try:
            cache_recs = await agent.strategy_cache.recommend(url)
            if cache_recs:
                strategy_used = cache_recs[0]
        except Exception:
            pass

        chunks = smart_chunks(
            content,
            url=url,
            strategy_used=strategy_used,
            latency_ms=latency_ms,
        )
        return {"url": url, **chunks}

    async def process_url(url: str) -> dict[str, Any]:
        async with sem:
            if not is_safe_url(url):
                logger.warning(f"Skipping unsafe URL: {url}")
                return {"url": url, "error": "Security Alert: Unsafe URL blocked"}

            # Per-host circuit breaker: a host that keeps failing transiently
            # is skipped without a request until its cooldown ends.
            host = host_key(url)
            try:
                probe = breaker.before_request(host)
            except CircuitOpenError as exc:
                logger.warning(f"Skipping {url}: {exc}")
                return {
                    "url": url,
                    "error": str(exc),
                    "retry_after": exc.retry_seconds,
                }

            # A half-open probe runs no longer than its slot is leased; one
            # that hits the deadline counts as a transient failure.
            limit = breaker.probe_timeout if probe is not None else None
            deadline = asyncio.timeout(limit)
            try:
                with observe_fetches() as outcome:
                    try:
                        async with deadline:
                            result = await fetch_url(url)
                    except TimeoutError:
                        if not deadline.expired():
                            raise
                        logger.warning(f"Recovery probe timed out for {url}")
                        result = {
                            "url": url,
                            "error": f"Timed out after {limit:g}s probing {host}",
                        }
                        outcome.transient, outcome.retry_after = True, None
                if "error" not in result or outcome.transient is False:
                    breaker.record_success(host, probe)
                elif outcome.transient:
                    breaker.record_failure(
                        host, retry_after=outcome.retry_after, token=probe
                    )
                    # Marks the failure as worth retrying, so callers and the
                    # tool cache can tell it from a definitive answer (a 404).
                    result["transient"] = True
                return result
            finally:
                # A no-op once the probe settled above.
                if probe is not None:
                    breaker.release(host, probe)

    tasks = [process_url(url) for url in urls]
    results = await asyncio.gather(*tasks)

    logger.info(f"Extracted {len(results)} pages")
    return json.dumps(results, ensure_ascii=False, indent=2)


def _crawl_page_failure(result: Any) -> dict[str, Any] | None:
    """Why a crawled page did not load, or None when it did.

    Crawl4AI marks any page that returned HTML as a success, so an HTTP
    error status counts as a failure too. The status is the last redirect
    hop's when Crawl4AI reports one. A failure with no HTTP status (a
    navigation error or timeout) or with a transient status is marked
    ``transient``.
    """
    status = getattr(result, "redirected_status_code", None)
    if not isinstance(status, int):
        status = getattr(result, "status_code", None)
    has_status = isinstance(status, int)
    if result.success and not (has_status and status >= 400):
        return None
    failure: dict[str, Any] = {
        "error": result.error_message
        or (f"HTTP {status}" if has_status else "Failed to load page")
    }
    if not has_status or is_transient_status(status):
        failure["transient"] = True
    return failure


async def crawl(
    urls: list[str],
    depth: int = 2,
    max_pages: int = 20,
    format: str = "markdown",
    stealth: bool = True,
) -> str:
    """Deep crawl from root URLs.

    Args:
        urls: List of root URLs
        depth: Crawl depth
        max_pages: Maximum pages to crawl
        format: Output format
        stealth: Enable stealth mode

    Returns:
        JSON string with crawled content: one entry per loaded page. A root
        URL that could not be loaded gets a ``{"url": ..., "error": ...}``
        entry instead, with ``"transient": true`` when the failure was
        transient (no HTTP answer, or HTTP 429/502/503/504 or 520-524).
        A linked page that failed transiently gets the same entry; one that
        failed definitively is left out. ``max_pages`` counts loaded pages
        only.
    """
    try:
        crawler = await _get_crawler(stealth)
    except BrowsersBusyError as exc:
        return f"Error: {exc}"
    try:
        return await _crawl_pages(crawler, urls, depth, max_pages, format)
    finally:
        await _release_crawler(crawler)


async def _crawl_pages(
    crawler: AsyncWebCrawler,
    urls: list[str],
    depth: int,
    max_pages: int,
    format: str,
) -> str:
    """Crawl ``urls`` with the leased *crawler*; see :func:`crawl`."""
    logger.info(f"Crawling {len(urls)} URLs with depth={depth}")

    all_results = []
    pages = 0
    visited: set[str] = set()
    roots = set(urls)

    sem = _get_semaphore()

    for root_url in urls:
        if not is_safe_url(root_url):
            logger.warning(f"Skipping unsafe URL: {root_url}")
            all_results.append(
                {"url": root_url, "error": "Security Alert: Unsafe URL blocked"}
            )
            continue

        # Use deque for O(1) pops (BFS)
        to_crawl: collections.deque[tuple[str, int]] = collections.deque(
            [(root_url, 0)]
        )

        while to_crawl and pages < max_pages:
            url, current_depth = to_crawl.popleft()

            if url in visited or current_depth > depth:
                continue

            # Validate every URL (not just root) to prevent SSRF
            # via malicious internal links on attacker-controlled pages
            if not is_safe_url(url):
                logger.warning(f"Skipping unsafe discovered URL: {url}")
                continue

            visited.add(url)

            async with sem:
                try:
                    result = await crawler.arun(  # ty: ignore[missing-argument]
                        url,  # type: ignore[invalid-argument-type]  # ty: ignore[invalid-argument-type]
                        config=_crawler_run_config(),
                    )

                    failure = _crawl_page_failure(result)
                    if failure is None:
                        content = (
                            result.markdown
                            if format == "markdown"
                            else result.cleaned_html
                        )
                        all_results.append(
                            {
                                "url": url,
                                "depth": current_depth,
                                "title": result.metadata.get("title", ""),
                                "content": content[:5000],  # Limit content size
                            }
                        )
                        pages += 1

                        # Add internal links for next depth
                        if current_depth < depth:
                            internal_links = result.links.get("internal", [])
                            for link_item in internal_links[:10]:
                                # Crawl4AI returns dicts with 'href' key
                                link_url = (
                                    link_item.get("href", "")
                                    if isinstance(link_item, dict)
                                    else link_item
                                )
                                if link_url and link_url not in visited:
                                    to_crawl.append((link_url, current_depth + 1))

                except Exception as e:
                    logger.error(f"Error crawling {url}: {e}")
                    # The browser gave no answer from the host: worth retrying.
                    failure = {"error": str(e), "transient": True}

            # A root that could not be loaded must not vanish from the result:
            # an empty list would be cached as a successful crawl. A linked page
            # that failed transiently is reported too, so the partial crawl is
            # not cached; one that failed definitively is left out.
            if failure is not None and (url in roots or failure.get("transient")):
                all_results.append({"url": url, **failure})

    logger.info(f"Crawled {pages} pages")
    return json.dumps(all_results, ensure_ascii=False, indent=2)


async def sitemap(
    urls: list[str],
    depth: int = 2,
    max_pages: int = 50,
) -> str:
    """Discover site structure.

    Args:
        urls: List of root URLs
        depth: Discovery depth
        max_pages: Maximum pages to discover

    Returns:
        JSON string with discovered URLs. A root URL that could not be
        fetched gets a ``{"url": ..., "error": ...}`` entry instead, marked
        ``"transient": true`` by the same rules as :func:`crawl`. A linked URL
        that failed transiently gets the same entry; one that failed
        definitively is listed as found (dropped when robots.txt is
        respected and it did not load).
    """
    try:
        crawler = await _get_crawler(stealth=False)
    except BrowsersBusyError as exc:
        return f"Error: {exc}"
    try:
        return await _map_pages(crawler, urls, depth, max_pages)
    finally:
        await _release_crawler(crawler)


async def _map_pages(
    crawler: AsyncWebCrawler, urls: list[str], depth: int, max_pages: int
) -> str:
    """Map ``urls`` with the leased *crawler*; see :func:`sitemap`."""
    logger.info(f"Mapping {len(urls)} URLs")

    all_urls: list[dict[str, object]] = []
    visited: set[str] = set()
    roots = set(urls)

    sem = _get_semaphore()

    for root_url in urls:
        if not is_safe_url(root_url):
            logger.warning(f"Skipping unsafe URL: {root_url}")
            all_urls.append(
                {"url": root_url, "error": "Security Alert: Unsafe URL blocked"}
            )
            continue

        # Use deque for O(1) pops (BFS)
        to_visit: collections.deque[tuple[str, int]] = collections.deque(
            [(root_url, 0)]
        )
        site_urls: list[dict[str, object]] = []

        while to_visit and len(site_urls) < max_pages:
            url, current_depth = to_visit.popleft()

            if url in visited or current_depth > depth:
                continue

            # Validate every URL (not just root) to prevent SSRF
            if not is_safe_url(url):
                logger.warning(f"Skipping unsafe discovered URL: {url}")
                continue

            visited.add(url)
            site_urls.append({"url": url, "depth": current_depth})

            async with sem:
                try:
                    result = await crawler.arun(  # ty: ignore[missing-argument]
                        url,  # type: ignore[invalid-argument-type]  # ty: ignore[invalid-argument-type]
                        config=_crawler_run_config(),
                    )

                    failure = _crawl_page_failure(result)
                    if failure is not None and (
                        url in roots or failure.get("transient")
                    ):
                        # Report why instead of listing the URL as discovered
                        # (or dropping it): either would cache the failure as
                        # a good map. A definitive linked failure is handled below.
                        site_urls[-1] = {"url": url, **failure}
                    elif settings.respect_robots_txt and not result.success:
                        site_urls.pop()
                    elif result.success and current_depth < depth:
                        for link in result.links.get("internal", [])[:20]:
                            # Extract URL from dict if necessary
                            link_url = (
                                link.get("href", "") if isinstance(link, dict) else link
                            )
                            if link_url and link_url not in visited:
                                to_visit.append((link_url, current_depth + 1))

                except Exception as e:
                    logger.debug(f"Error mapping {url}: {e}")
                    # The browser gave no answer from the host: worth retrying.
                    site_urls[-1] = {"url": url, "error": str(e), "transient": True}

        all_urls.extend(site_urls)

    logger.info(f"Mapped {len(all_urls)} URLs")
    return json.dumps(all_urls, ensure_ascii=False, indent=2)


# Crawl4AI ``result.media`` key per MIME major type, for a URL whose response
# *is* a media file.
_DIRECT_MEDIA_KEYS = {"image": "images", "video": "videos", "audio": "audios"}


async def _probe_direct_media(url: str) -> tuple[str, dict] | None:
    """Return ``(media key, item)`` when ``url`` serves a media file itself.

    A browser renders a bare image/video/audio response as a near-empty viewer
    page, which the crawler rejects (anti-bot "minimal text" or a failed
    load). One HEAD through the SSRF-guarded client tells that case apart
    from a real page failure. Any probe error means "not media".
    """
    try:
        async with (
            _get_fetch_semaphore(),
            asyncio.timeout(_FETCH_TIMEOUT_S),
            _safe_httpx_client(timeout=15, follow_redirects=True) as client,
        ):
            response = await client.head(url)
            response.raise_for_status()
    except Exception as e:
        logger.debug(f"Direct media probe failed for {url}: {e}")
        return None
    content_type = response.headers.get("content-type", "").split(";")[0].strip()
    major = content_type.split("/")[0].lower()
    key = _DIRECT_MEDIA_KEYS.get(major)
    if key is None:
        return None
    return key, {"src": str(response.url), "type": major, "content_type": content_type}


async def list_media(
    url: str,
    media_type: str = "all",
    max_items: int = 10,
) -> str:
    """List media from a page.

    Args:
        url: Page URL to scan
        media_type: Type of media (images, videos, audio, files, all)
        max_items: Maximum items to return

    Returns:
        JSON string with media list
    """
    logger.info(f"Listing media from: {url}")

    if not is_safe_url(url):
        return json.dumps({"error": "Security Alert: Unsafe URL blocked"})

    try:
        crawler = await _get_crawler(stealth=False)
    except BrowsersBusyError as exc:
        return f"Error: {exc}"
    try:
        return await _list_page_media(crawler, url, media_type, max_items)
    finally:
        await _release_crawler(crawler)


async def _list_page_media(
    crawler: AsyncWebCrawler, url: str, media_type: str, max_items: int
) -> str:
    """List the media of ``url`` with the leased *crawler*; see :func:`list_media`."""
    sem = _get_semaphore()

    async with sem:
        result = await crawler.arun(  # ty: ignore[missing-argument]
            url,  # type: ignore[invalid-argument-type]  # ty: ignore[invalid-argument-type]
            config=_crawler_run_config(),
        )

        if not result.success:
            error = {"error": result.error_message or "Failed to load page"}
            # A robots.txt-enforced failure must not be fetched again.
            if settings.respect_robots_txt:
                return json.dumps(error)
            direct = await _probe_direct_media(url)
            if direct is None:
                return json.dumps(error)
            key, item = direct
            media = {key: [item]}
        else:
            media = result.media or {}

        output: dict[str, list] = {}

        if media_type in ("images", "all"):
            output["images"] = media.get("images", [])[:max_items]
        if media_type in ("videos", "all"):
            output["videos"] = media.get("videos", [])[:max_items]
        if media_type in ("audio", "all"):
            # Crawl4AI uses 'audios' (plural)
            output["audio"] = media.get("audios", [])[:max_items]

        logger.info(f"Found media: {sum(len(v) for v in output.values())} items")
        return json.dumps(output, ensure_ascii=False, indent=2)


async def download_media(
    media_urls: list[str],
    output_dir: str,
    concurrency: int = 5,
) -> str:
    """Download media files.

    Args:
        media_urls: List of media URLs to download
        output_dir: Output directory
        concurrency: Max concurrent downloads

    Returns:
        JSON string with download results
    """
    logger.info(f"Downloading {len(media_urls)} media files")

    output_path = Path(output_dir).expanduser().resolve()
    output_path.mkdir(parents=True, exist_ok=True)

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        )
    }

    semaphore = asyncio.Semaphore(min(concurrency, _FETCH_CONCURRENCY))

    async def _download_one(url: str, client: httpx.AsyncClient) -> dict:
        async with semaphore:
            try:
                async with asyncio.timeout(_FETCH_TIMEOUT_S):
                    # Handle protocol-relative URLs
                    target_url = url
                    if target_url.startswith("//"):
                        target_url = f"https:{target_url}"

                    # Manually handle redirects to prevent SSRF bypass
                    redirect_count = 0
                    max_redirects = 5
                    response = None

                    while redirect_count < max_redirects:
                        if not is_safe_url(target_url):
                            return {
                                "url": url,
                                "error": "Security Alert: Unsafe URL blocked",
                            }

                        response = await _read_bounded_response(
                            client, "GET", target_url, follow_redirects=False
                        )

                        if response.is_redirect:
                            location = response.headers.get("Location")
                            if not location:
                                break
                            target_url = urljoin(target_url, location)
                            redirect_count += 1
                            continue
                        else:
                            break

                    if not response:
                        raise ValueError("No response received")

                    response.raise_for_status()
                    _check_response_size(response)

                # Extract filename and decode URL-encoded characters to
                # prevent path traversal via %2F..%2F sequences.
                import mimetypes
                from urllib.parse import unquote

                raw_name = target_url.split("/")[-1].split("?")[0] or "download"
                decoded_name = unquote(raw_name)
                # Strip any directory components to get a flat filename
                filename = Path(decoded_name).name or "download"

                # If filename has no extension, infer from Content-Type
                if "." not in filename:
                    content_type = response.headers.get("content-type", "")
                    # Strip parameters like charset
                    mime = content_type.split(";")[0].strip()
                    ext = mimetypes.guess_extension(mime) if mime else None
                    if ext:
                        filename = f"{filename}{ext}"
                filepath = (output_path / filename).resolve()

                # Security check: Ensure the resolved path is still
                # within the output directory
                if not filepath.is_relative_to(output_path):
                    raise ValueError(
                        f"Security Alert: Path traversal attempt detected "
                        f"for {filename}"
                    )

                # Write file in thread to avoid blocking event loop
                await asyncio.to_thread(filepath.write_bytes, response.content)

                return {
                    "url": url,
                    "path": str(filepath),
                    "size": len(response.content),
                }

            except Exception as e:
                logger.error(f"Error downloading {url}: {e}")
                return {
                    "url": url,
                    "error": str(e),
                }

    async with _safe_httpx_client(
        timeout=settings.crawler_timeout, headers=headers
    ) as client:
        tasks = [_download_one(url, client) for url in media_urls]
        results = await asyncio.gather(*tasks)

    logger.info(f"Downloaded {len([r for r in results if 'path' in r])} files")
    return json.dumps(results, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# Batch extraction with per-domain rate limiting
# ---------------------------------------------------------------------------


class DomainRateLimiter:
    """Per-domain concurrency + rate limiting for batch operations."""

    def __init__(
        self,
        max_per_domain: int = 2,
        requests_per_second: float = 1.0,
        global_max: int = 10,
    ):
        from collections import defaultdict

        from aiolimiter import AsyncLimiter

        self._domain_sems: dict[str, asyncio.Semaphore] = defaultdict(
            lambda: asyncio.Semaphore(max_per_domain)
        )
        self._domain_limiters: dict[str, AsyncLimiter] = defaultdict(
            lambda: AsyncLimiter(requests_per_second, 1)
        )
        self._global_sem = asyncio.Semaphore(global_max)

    @asynccontextmanager
    async def acquire(self, url: str):
        domain = urlparse(url).netloc
        async with self._global_sem:
            async with self._domain_sems[domain]:
                await self._domain_limiters[domain].acquire()
                yield


_MAX_BATCH_URLS = 50


async def batch_extract(
    urls: list[str],
    format: str = "markdown",
    stealth: bool = False,
) -> str:
    """Batch extract content from URLs with per-domain rate limiting.

    Uses DomainRateLimiter for polite crawling: max 2 concurrent per domain,
    1 req/s per domain, 10 global concurrent. Partial results on failure.

    Args:
        urls: List of URLs (max 50)
        format: Output format
        stealth: Enable stealth mode

    Returns:
        JSON with {results, errors, summary: {total, success, failed}}
    """
    if len(urls) > _MAX_BATCH_URLS:
        return f"Error: Maximum {_MAX_BATCH_URLS} URLs per batch (got {len(urls)})"

    limiter = DomainRateLimiter()
    results: list[dict] = []
    errors: list[dict] = []

    async def process_url(url: str) -> dict:
        async with limiter.acquire(url):
            try:
                raw = await extract(urls=[url], format=format, stealth=stealth)
                pages = json.loads(raw)
                if pages and isinstance(pages, list):
                    return pages[0]
                return {"url": url, "error": "Empty result"}
            except Exception as e:
                return {"url": url, "error": str(e)}

    # Process with as_completed for partial results
    tasks = {asyncio.create_task(process_url(url)): url for url in urls}

    for coro in asyncio.as_completed(tasks):
        result = await coro
        if isinstance(result, dict) and "error" in result:
            errors.append(result)
        else:
            results.append(result)

    return json.dumps(
        {
            "results": results,
            "errors": errors,
            "summary": {
                "total": len(urls),
                "success": len(results),
                "failed": len(errors),
            },
        },
        ensure_ascii=False,
        indent=2,
    )


# ---------------------------------------------------------------------------
# Local file conversion
# ---------------------------------------------------------------------------


async def convert_local_files(
    paths: list[str], *, scope: PathScope | None = None
) -> str:
    """Convert local files to Markdown via markitdown.

    Args:
        paths: List of absolute file paths (max 10).
        scope: The caller on a multi-user server: only files under its
            allowed_roots are read. None (no-auth, token, in-process) keeps
            the working dir + temp dir default.

    Returns:
        JSON array of {path, content, title} or {path, error}.
    """
    if len(paths) > _MAX_CONVERT_FILES:
        return f"Error: Maximum {_MAX_CONVERT_FILES} files per call (got {len(paths)})"

    from wet.config import settings as _settings
    from wet.security import is_safe_local_path

    if _settings.convert_allowed_dirs:
        allowed_dirs = [
            Path(d.strip())
            for d in _settings.convert_allowed_dirs.split(",")
            if d.strip()
        ]
    elif scope is not None:
        # On a multi-user server the working dir and temp dir are the host's,
        # shared by every user: the caller's allowed_roots replace them.
        allowed_dirs = None
    else:
        # Default to the server's working directory (the workspace the host
        # launched it in) and the platform temp directory. The whole home
        # directory is NOT allowed by default: that exposed every readable
        # file of the user (GHSA-j8mg-h25r-v84m). Widen it explicitly with
        # CONVERT_ALLOWED_DIRS. ``tempfile.gettempdir()`` returns the
        # OS-level temp dir (``/tmp`` on Linux, ``$TMPDIR`` /
        # ``/var/folders/...`` on macOS, ``C:\Users\<u>\AppData\Local\Temp``
        # on Windows) — hardcoding ``/tmp`` breaks on non-Linux hosts.
        allowed_dirs = [
            Path.cwd().resolve(),
            Path(tempfile.gettempdir()).resolve(),
        ]

    results = []
    for path_str in paths:
        safe_path = is_safe_local_path(
            path_str,
            allowed_dirs=allowed_dirs,
            max_size=_settings.convert_max_file_size,
            scope=scope,
        )
        if safe_path is None:
            results.append({"path": path_str, "error": f"Path rejected: {path_str}"})
            continue

        try:
            content = await asyncio.to_thread(_convert_file, safe_path)
            results.append(
                {
                    "path": str(safe_path),
                    "content": content,
                    "title": safe_path.name,
                }
            )
        except Exception as e:
            results.append({"path": path_str, "error": str(e)})

    return json.dumps(results, ensure_ascii=False, indent=2)


def _convert_file(path: Path) -> str:
    """Synchronous file conversion via markitdown."""
    from markitdown import MarkItDown

    md = MarkItDown()
    result = md.convert(str(path))
    return result.text_content
