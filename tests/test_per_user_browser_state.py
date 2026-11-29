"""Each user of a multi-user server browses with their own state.

Every namespace gets its own ScrapingAgent (strategy cache, robots cache and
identity seed), its own Crawl4AI browser profile under ``sub_root(<ns>)`` and
its own llms.txt negative cache. The single ``default`` namespace of the
no-auth, token and stdio modes keeps one agent and the per-process profile
directory it always had. Live per-user browsers and agents are bounded: the
least recently used idle one is closed first.
"""

import asyncio
import json
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import wet.sources.crawler as crawler
from wet.runtime import DEFAULT_NAMESPACE, sub_root


@contextmanager
def _as(namespace: str):
    """Run the block as the multi-user server's user ``namespace``."""
    from hull_core.auth.context import (
        AuthContext,
        reset_current_user,
        set_current_user,
    )

    token = set_current_user(
        AuthContext(uid=namespace, namespace=namespace, mode="multi")
    )
    try:
        yield
    finally:
        reset_current_user(token)


@pytest.fixture
def built_identities(monkeypatch) -> list[tuple[str, int]]:
    """``(namespace, seed)`` of every identity a scraping agent is built with.

    The real build resolves locale and timezone from the egress IP; the stand-in
    records the seed and returns no profile, so the chain stays offline.
    """
    import hull_web.fingerprint as fingerprint

    from wet.runtime import current_sub

    built: list[tuple[str, int]] = []

    def record(*, seed: int, **_kwargs):
        built.append((current_sub(), seed))

    monkeypatch.setattr(fingerprint, "build_identity", record)
    return built


class _Browser:
    """Stand-in for a Crawl4AI browser: records its profile dir and closing."""

    def __init__(self, config, pages: dict):
        self.config = config
        self.closed = False
        self.pages = pages

    async def arun(self, *_args, **_kwargs):
        from wet.runtime import current_sub

        page = self.pages.get(current_sub())
        if page is not None:
            return await page()
        return SimpleNamespace(success=False, error_message="stub page")

    async def __aenter__(self):
        Path(self.config.user_data_dir).mkdir(parents=True, exist_ok=True)
        return self

    async def __aexit__(self, *exc_info):
        self.closed = True


class _Browsers:
    """Every browser opened, by the namespace that opened it."""

    def __init__(self):
        self.opened: dict[str, list[_Browser]] = {}
        # namespace -> page loader used for that user's page loads
        self.pages: dict[str, object] = {}

    def launch(self, verbose: bool = False, config=None) -> _Browser:
        from wet.runtime import current_sub

        namespace = current_sub()
        browser = _Browser(config, self.pages)
        self.opened.setdefault(namespace, []).append(browser)
        return browser

    def only(self, namespace: str) -> _Browser:
        assert namespace in self.opened, f"{namespace} opened no browser"
        (browser,) = self.opened[namespace]
        return browser


@pytest.fixture
def browsers(monkeypatch, tmp_path) -> _Browsers:
    opened = _Browsers()
    monkeypatch.setattr(crawler, "AsyncWebCrawler", opened.launch)
    monkeypatch.setattr(crawler, "_BROWSER_DATA_DIR", str(tmp_path / "wet-browser"))
    # Page URLs below never reach the network: every page load is a stub.
    monkeypatch.setattr(crawler, "is_safe_url", lambda url: True)
    return opened


class _SlowPage:
    """A page load that stays open until the test lets it finish."""

    def __init__(self):
        self.open = asyncio.Event()
        self.done = asyncio.Event()

    async def __call__(self, *_args, **_kwargs):
        self.open.set()
        await self.done.wait()
        return SimpleNamespace(success=False, error_message="stub page")


async def _crawl_as(namespace: str) -> None:
    with _as(namespace):
        await crawler.crawl([f"https://{namespace}.example/"], depth=0)


# ---------------------------------------------------------------------------
# Scraping agent and identity
# ---------------------------------------------------------------------------


async def test_each_user_gets_their_own_scraping_agent(built_identities):
    with _as("alice"):
        alice = await crawler._get_scraping_agent()
    with _as("bob"):
        bob = await crawler._get_scraping_agent()

    assert bob is not alice
    assert bob.strategy_cache is not alice.strategy_cache
    assert bob.robots_cache is not alice.robots_cache
    with _as("alice"):
        assert await crawler._get_scraping_agent() is alice


async def test_each_user_browses_with_their_own_identity_seed(built_identities):
    for namespace in ("alice", "bob"):
        with _as(namespace):
            await crawler._get_scraping_agent()

    seeds = dict(built_identities)
    assert sorted(seeds) == ["alice", "bob"], built_identities
    for namespace in ("alice", "bob"):
        stored = json.loads((sub_root(namespace) / "identity.json").read_text())
        assert seeds[namespace] == stored["identity_seed"]
    assert seeds["alice"] != seeds["bob"]


async def test_single_user_modes_keep_one_agent(built_identities):
    first = await crawler._get_scraping_agent()
    assert await crawler._get_scraping_agent() is first
    assert [ns for ns, _ in built_identities] == [DEFAULT_NAMESPACE]


async def test_live_agents_are_bounded(built_identities, monkeypatch):
    monkeypatch.setattr(crawler, "_MAX_USER_AGENTS", 2, raising=False)
    agents = {}
    for namespace in ("u1", "u2", "u3"):
        with _as(namespace):
            agents[namespace] = await crawler._get_scraping_agent()

    # u1 was the least recently used: its agent is gone, a new one is built
    # with the same persisted seed, so the user keeps the same identity.
    with _as("u1"):
        rebuilt = await crawler._get_scraping_agent()
    assert rebuilt is not agents["u1"]
    u1_seeds = [seed for ns, seed in built_identities if ns == "u1"]
    assert len(u1_seeds) == 2 and u1_seeds[0] == u1_seeds[1]
    with _as("u3"):
        assert await crawler._get_scraping_agent() is agents["u3"]


def test_pinned_seed_gives_each_user_a_distinct_stable_seed(monkeypatch):
    from wet.identity import get_or_create_identity_seed

    monkeypatch.setenv("WET_IDENTITY_SEED", "4242")
    assert get_or_create_identity_seed() == 4242
    with _as("alice"):
        alice = get_or_create_identity_seed()
        assert get_or_create_identity_seed() == alice
    with _as("bob"):
        bob = get_or_create_identity_seed()
    assert len({4242, alice, bob}) == 3
    assert all(0 < seed < 2**31 for seed in (alice, bob))


def test_pinned_profile_dir_gives_each_user_a_subdirectory(monkeypatch, tmp_path):
    from wet.config import settings
    from wet.identity import identity_profile_dir

    monkeypatch.setattr(settings, "identity_profile_dir", str(tmp_path))
    assert identity_profile_dir() == str(tmp_path)
    with _as("alice"):
        assert Path(identity_profile_dir()) == tmp_path / "alice"


# ---------------------------------------------------------------------------
# Crawl4AI browser profile
# ---------------------------------------------------------------------------


async def test_each_user_gets_their_own_browser_profile(browsers):
    await _crawl_as("alice")
    await _crawl_as("bob")

    assert sorted(browsers.opened) == ["alice", "bob"], browsers.opened
    for namespace in ("alice", "bob"):
        profile = Path(browsers.only(namespace).config.user_data_dir)
        assert profile.parent == sub_root(namespace), profile


async def test_single_user_modes_keep_the_per_process_profile(browsers):
    await crawler.crawl(["https://single.example/"], depth=0)
    await crawler.crawl(["https://single.example/"], depth=0)

    browser = browsers.only(DEFAULT_NAMESPACE)
    assert browser.config.user_data_dir == crawler._BROWSER_DATA_DIR
    assert not browser.closed


async def test_least_recently_used_idle_browser_is_closed(browsers, monkeypatch):
    monkeypatch.setattr(crawler, "_MAX_USER_BROWSERS", 2, raising=False)
    for namespace in ("u1", "u2", "u3"):
        await _crawl_as(namespace)

    assert sorted(browsers.opened) == ["u1", "u2", "u3"], browsers.opened
    u1 = browsers.only("u1")
    assert u1.closed
    assert not Path(u1.config.user_data_dir).exists()
    assert not browsers.only("u2").closed
    assert not browsers.only("u3").closed


async def test_a_browser_in_use_is_not_closed(browsers, monkeypatch):
    monkeypatch.setattr(crawler, "_MAX_USER_BROWSERS", 2, raising=False)
    page = browsers.pages["u1"] = _SlowPage()
    first = asyncio.create_task(_crawl_as("u1"))
    try:
        await page.open.wait()

        await _crawl_as("u2")
        await _crawl_as("u3")
        assert sorted(browsers.opened) == ["u1", "u2", "u3"], browsers.opened
        assert not browsers.only("u1").closed
        assert browsers.only("u2").closed
    finally:
        page.done.set()
        await first


async def test_a_new_user_waits_while_every_browser_is_in_use(browsers, monkeypatch):
    monkeypatch.setattr(crawler, "_MAX_USER_BROWSERS", 1, raising=False)
    page = browsers.pages["u1"] = _SlowPage()
    first = asyncio.create_task(_crawl_as("u1"))
    await page.open.wait()

    second = asyncio.create_task(_crawl_as("u2"))
    try:
        await asyncio.sleep(0.05)
        assert not second.done()
        assert "u2" not in browsers.opened
    finally:
        page.done.set()
        await asyncio.gather(first, second)
    assert browsers.only("u1").closed
    assert not browsers.only("u2").closed


_BROWSER_CALLS = {
    "crawl": lambda url: crawler.crawl([url], depth=0),
    "map": lambda url: crawler.sitemap([url], depth=0),
    "media list": lambda url: crawler.list_media(url),
}


@pytest.mark.parametrize("call", sorted(_BROWSER_CALLS))
async def test_a_new_user_gets_an_error_when_no_browser_frees_up(
    browsers, monkeypatch, call
):
    from wet.config import settings

    monkeypatch.setattr(crawler, "_MAX_USER_BROWSERS", 1, raising=False)
    # The wait for a browser is half the tool timeout.
    monkeypatch.setattr(settings, "tool_timeout", 1)
    page = browsers.pages["u1"] = _SlowPage()
    first = asyncio.create_task(_crawl_as("u1"))
    try:
        await page.open.wait()
        with _as("u2"):
            out = await asyncio.wait_for(
                _BROWSER_CALLS[call]("https://u2.example/"), timeout=5
            )
        assert out.startswith("Error:"), out
        assert "in use" in out, out
        assert "u2" not in browsers.opened
        assert not browsers.only("u1").closed
    finally:
        page.done.set()
        await first
    # The browser that was in use is idle again, so the next user gets one.
    await _crawl_as("u3")
    assert browsers.only("u1").closed
    assert not browsers.only("u3").closed


async def test_the_wait_for_a_browser_is_bounded_without_a_tool_timeout(
    browsers, monkeypatch
):
    from wet.config import settings

    monkeypatch.setattr(crawler, "_MAX_USER_BROWSERS", 1, raising=False)
    monkeypatch.setattr(settings, "tool_timeout", 0)
    monkeypatch.setattr(
        crawler, "_BROWSER_WAIT_WITHOUT_TOOL_TIMEOUT", 0.2, raising=False
    )
    page = browsers.pages["u1"] = _SlowPage()
    first = asyncio.create_task(_crawl_as("u1"))
    try:
        await page.open.wait()
        with _as("u2"):
            out = await asyncio.wait_for(
                crawler.crawl(["https://u2.example/"], depth=0), timeout=5
            )
        assert out.startswith("Error:"), out
    finally:
        page.done.set()
        await first


async def test_shutdown_closes_every_user_browser(browsers):
    await _crawl_as("alice")
    await _crawl_as("bob")

    await crawler.shutdown_crawler()

    assert sorted(browsers.opened) == ["alice", "bob"], browsers.opened
    for namespace in ("alice", "bob"):
        browser = browsers.only(namespace)
        assert browser.closed
        assert not Path(browser.config.user_data_dir).exists()


# ---------------------------------------------------------------------------
# llms.txt negative cache
# ---------------------------------------------------------------------------


async def test_llms_txt_misses_are_remembered_per_user(monkeypatch):
    from wet.runtime import current_sub

    probes: list[str] = []
    missing = MagicMock(status_code=404, headers={"content-type": "text/plain"})

    async def get(url):
        probes.append(current_sub())
        return missing

    client = MagicMock(get=get)
    opened = MagicMock()
    opened.__aenter__ = AsyncMock(return_value=client)
    opened.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(crawler, "_safe_httpx_client", lambda **_kw: opened)
    monkeypatch.setattr(crawler, "is_safe_url", lambda url: True)
    monkeypatch.setattr(crawler, "_LLMS_TXT_NEG_CACHE", {})

    for namespace in ("alice", "alice", "bob"):
        with _as(namespace):
            assert await crawler.probe_llms_txt("https://docs.example.com/") is None

    # One round of probes per user; alice's second call is a cache hit.
    assert probes == ["alice", "alice", "bob", "bob"]
