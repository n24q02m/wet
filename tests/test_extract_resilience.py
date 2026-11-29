"""Idempotent retry and per-host circuit breaker for extract fetches.

Every test is deterministic: HTTP goes through ``httpx.MockTransport``, and
the clock, sleep and jitter source are injected so no test waits on a real
timer or touches the network.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from hull_web.scraper import ScrapingAgent
from hull_web.scraper.strategies import BasicHTTPStrategy

from wet.config import settings
from wet.sources import resilience
from wet.sources.resilience import (
    CircuitOpenError,
    FetchOutcome,
    HostCircuitBreaker,
    RetryingHttpClient,
    RetryPolicy,
    host_key,
    observe_fetches,
    request_with_retry,
)


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeSleep:
    """Record requested delays and advance the fake clock instead of waiting."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)
        self.clock.advance(delay)


def _client(responder) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(responder))


def _sequence(*steps):
    """Build a MockTransport handler that replays ``steps`` in order.

    Each step is a status code, an ``(status, headers)`` tuple, or an
    exception class raised as a transport error.
    """
    calls: list[httpx.Request] = []
    queue = list(steps)

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        step = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(step, type) and issubclass(step, Exception):
            raise step("boom", request=request)
        if isinstance(step, tuple):
            status, headers = step
            return httpx.Response(status, headers=headers, text="body")
        return httpx.Response(step, text="body")

    return handler, calls


POLICY = RetryPolicy(attempts=3, base_delay=0.5, max_delay=10.0, budget=30.0)


# ---------------------------------------------------------------------------
# RetryPolicy
# ---------------------------------------------------------------------------


def test_backoff_is_exponential_with_bounded_jitter():
    assert POLICY.backoff(0, 0.0) == pytest.approx(0.25)
    assert POLICY.backoff(0, 1.0) == pytest.approx(0.5)
    assert POLICY.backoff(1, 1.0) == pytest.approx(1.0)
    assert POLICY.backoff(2, 0.5) == pytest.approx(1.5)


def test_backoff_is_capped_by_max_delay():
    policy = RetryPolicy(attempts=10, base_delay=1.0, max_delay=3.0, budget=60.0)
    assert policy.backoff(8, 1.0) == pytest.approx(3.0)
    assert policy.backoff(8, 0.0) == pytest.approx(1.5)


def test_policy_from_settings_uses_configured_values(monkeypatch):
    monkeypatch.setattr(settings, "extract_retry_attempts", 5)
    monkeypatch.setattr(settings, "extract_retry_base_delay", 0.1)
    monkeypatch.setattr(settings, "extract_retry_max_delay", 2.0)
    monkeypatch.setattr(settings, "extract_retry_budget", 9.0)
    assert RetryPolicy.from_settings() == RetryPolicy(
        attempts=5, base_delay=0.1, max_delay=2.0, budget=9.0
    )


def test_policy_from_settings_clamps_invalid_values(monkeypatch):
    monkeypatch.setattr(settings, "extract_retry_attempts", 0)
    monkeypatch.setattr(settings, "extract_retry_base_delay", -1.0)
    monkeypatch.setattr(settings, "extract_retry_max_delay", -1.0)
    monkeypatch.setattr(settings, "extract_retry_budget", -1.0)
    policy = RetryPolicy.from_settings()
    assert policy.attempts == 1
    assert policy.base_delay == 0.0
    assert policy.max_delay == 0.0
    assert policy.budget == 0.0


def test_settings_defaults_are_bounded():
    from wet.config import Settings

    fresh = Settings()
    assert fresh.extract_retry_attempts == 3
    assert fresh.extract_retry_base_delay == 0.5
    assert fresh.extract_retry_max_delay == 10.0
    assert fresh.extract_retry_budget == 30.0
    assert fresh.extract_breaker_threshold == 3
    assert fresh.extract_breaker_cooldown == 60.0


# ---------------------------------------------------------------------------
# request_with_retry
# ---------------------------------------------------------------------------


async def _call(handler, method="GET", policy=POLICY, rand=lambda: 1.0, **kwargs):
    clock = FakeClock()
    sleep = FakeSleep(clock)
    async with _client(handler) as client:
        response = await request_with_retry(
            client,
            method,
            "https://a.example/page",
            policy=policy,
            sleep=sleep,
            rand=rand,
            clock=clock,
            **kwargs,
        )
    return response, sleep.delays


@pytest.mark.parametrize("status", [429, 502, 503, 504])
async def test_get_retries_transient_status_then_succeeds(status):
    handler, calls = _sequence(status, status, 200)
    response, delays = await _call(handler)
    assert response.status_code == 200
    assert len(calls) == 3
    assert delays == [pytest.approx(0.5), pytest.approx(1.0)]


async def test_jitter_scales_the_backoff_delay():
    handler, calls = _sequence(503, 200)
    _, delays = await _call(handler, rand=lambda: 0.0)
    assert len(calls) == 2
    assert delays == [pytest.approx(0.25)]


async def test_retry_exhaustion_returns_last_transient_response():
    handler, calls = _sequence(502)
    response, delays = await _call(handler)
    assert response.status_code == 502
    assert len(calls) == POLICY.attempts
    assert len(delays) == POLICY.attempts - 1


@pytest.mark.parametrize(
    "exc", [httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError]
)
async def test_transport_errors_are_retried_then_raised(exc):
    handler, calls = _sequence(exc)
    with pytest.raises(exc):
        await _call(handler)
    assert len(calls) == POLICY.attempts


async def test_transport_error_then_success():
    handler, calls = _sequence(httpx.ConnectTimeout, 200)
    response, delays = await _call(handler)
    assert response.status_code == 200
    assert len(calls) == 2
    assert delays == [pytest.approx(0.5)]


@pytest.mark.parametrize("status", [200, 301, 400, 403, 404, 500])
async def test_non_transient_status_is_not_retried(status):
    handler, calls = _sequence(status, 200)
    with observe_fetches() as outcome:
        response, delays = await _call(handler)
    assert response.status_code == status
    assert len(calls) == 1
    assert delays == []
    assert outcome.transient is False


@pytest.mark.parametrize("status", [520, 521, 522, 523, 524])
async def test_cloudflare_origin_down_is_transient_but_not_retried(status):
    handler, calls = _sequence(status, 200)
    with observe_fetches() as outcome:
        response, delays = await _call(handler)
    assert response.status_code == status
    assert len(calls) == 1
    assert delays == []
    assert outcome.transient is True
    assert outcome.retry_after is None


async def test_ssrf_block_style_request_error_is_not_retried():
    def handler(request):
        raise httpx.RequestError("SSRF blocked", request=request)

    with pytest.raises(httpx.RequestError):
        await _call(handler)


async def test_retry_after_seconds_header_is_honoured():
    handler, calls = _sequence((429, {"Retry-After": "2"}), 200)
    response, delays = await _call(handler)
    assert response.status_code == 200
    assert len(calls) == 2
    assert delays == [pytest.approx(2.0)]


async def test_retry_after_http_date_is_honoured():
    handler, calls = _sequence(
        (503, {"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}), 200
    )
    # A past HTTP-date means "retry now" (zero delay).
    response, delays = await _call(handler)
    assert response.status_code == 200
    assert delays == [pytest.approx(0.0)]


async def test_retry_after_beyond_max_delay_gives_up_without_waiting():
    handler, calls = _sequence((429, {"Retry-After": "120"}), 200)
    with observe_fetches() as outcome:
        response, delays = await _call(handler)
    assert response.status_code == 429
    assert len(calls) == 1
    assert delays == []
    assert outcome.transient is True
    assert outcome.retry_after == pytest.approx(120.0)


async def test_budget_stops_retrying_before_exceeding_total_wait():
    policy = RetryPolicy(attempts=10, base_delay=1.0, max_delay=8.0, budget=3.5)
    handler, calls = _sequence(503)
    response, delays = await _call(handler, policy=policy)
    # 1.0 + 2.0 fits in 3.5s; the next 4.0s delay would exceed it.
    assert response.status_code == 503
    assert delays == [pytest.approx(1.0), pytest.approx(2.0)]
    assert len(calls) == 3


async def test_budget_exhaustion_reraises_transport_error():
    policy = RetryPolicy(attempts=10, base_delay=1.0, max_delay=8.0, budget=0.5)
    handler, calls = _sequence(httpx.ConnectError)
    with pytest.raises(httpx.ConnectError):
        await _call(handler, policy=policy)
    assert len(calls) == 1


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
async def test_non_idempotent_method_is_not_retried_on_status(method):
    handler, calls = _sequence(503, 200)
    response, delays = await _call(handler, method=method)
    assert response.status_code == 503
    assert len(calls) == 1
    assert delays == []


async def test_non_idempotent_method_is_not_retried_on_transport_error():
    handler, calls = _sequence(httpx.ConnectError, 200)
    with pytest.raises(httpx.ConnectError):
        await _call(handler, method="post")
    assert len(calls) == 1


async def test_head_is_idempotent_and_retried():
    handler, calls = _sequence(503, 200)
    response, _ = await _call(handler, method="head")
    assert response.status_code == 200
    assert [c.method for c in calls] == ["HEAD", "HEAD"]


async def test_request_kwargs_are_forwarded():
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200)

    await _call(handler, headers={"X-Probe": "1"})
    assert seen[0].headers["X-Probe"] == "1"


async def test_default_policy_comes_from_settings(monkeypatch):
    monkeypatch.setattr(settings, "extract_retry_attempts", 2)
    monkeypatch.setattr(settings, "extract_retry_base_delay", 0.0)
    handler, calls = _sequence(503)
    clock = FakeClock()
    async with _client(handler) as client:
        response = await request_with_retry(
            client, "GET", "https://a.example/", sleep=FakeSleep(clock), clock=clock
        )
    assert response.status_code == 503
    assert len(calls) == 2


async def test_outcome_tracks_last_fetch_classification():
    with observe_fetches() as outcome:
        handler, _ = _sequence(503)
        await _call(handler)
        assert outcome.transient is True
        handler, _ = _sequence(404)
        await _call(handler)
        assert outcome.transient is False
    assert isinstance(outcome, FetchOutcome)


async def test_outcome_outside_observation_is_ignored():
    handler, calls = _sequence(503, 200)
    response, _ = await _call(handler)
    assert response.status_code == 200


async def test_retrying_http_client_wraps_factory_and_retries():
    handler, calls = _sequence(503, 200)
    made: list[dict] = []

    def factory(**kwargs):
        made.append(kwargs)
        return _client(handler)

    clock = FakeClock()
    adapter = RetryingHttpClient(
        factory, policy=POLICY, sleep=FakeSleep(clock), rand=lambda: 0.0, clock=clock
    )
    response = await adapter.get(
        "https://a.example/", headers={"User-Agent": "t"}, timeout=5
    )
    assert response.status_code == 200
    assert len(calls) == 2
    assert made == [{}]
    assert calls[0].headers["User-Agent"] == "t"


# ---------------------------------------------------------------------------
# host_key
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://Example.COM/a/b", "example.com"),
        ("http://example.com:8080/x", "example.com:8080"),
        ("https://sub.example.com", "sub.example.com"),
        ("not a url", ""),
        # Userinfo never leaks into the key.
        ("https://user:pw@Example.com:8443/x", "example.com:8443"),
        ("https://example.com@evil.example/x", "evil.example"),
        # IPv6 literals are bracketed, so the port cannot merge into the address.
        ("http://[::1]:8080/x", "[::1]:8080"),
        ("http://[::1:8080]/x", "[::1:8080]"),
        ("http://[0:0::1]/x", "[::1]"),
        ("https://[::1]:443/x", "[::1]"),
        ("http://[::1/x", ""),
        # Trailing dot, IDN and punycode spellings share one key.
        ("https://example.com./x", "example.com"),
        ("https://bücher.example/x", "xn--bcher-kva.example"),
        ("https://BÜCHER.example./x", "xn--bcher-kva.example"),
        ("https://xn--bcher-kva.example/x", "xn--bcher-kva.example"),
        ("https://faß.de/x", "xn--fa-hia.de"),
        ("https://bad。example/x", "bad.example"),
        ("https://my_host.example/x", "my_host.example"),
    ],
)
def test_host_key_normalises(url, expected):
    assert host_key(url) == expected


# ---------------------------------------------------------------------------
# HostCircuitBreaker
# ---------------------------------------------------------------------------


def _breaker(threshold=3, cooldown=60.0, **kwargs):
    clock = FakeClock()
    return HostCircuitBreaker(
        threshold=threshold, cooldown=cooldown, clock=clock, **kwargs
    ), clock


def test_breaker_opens_after_threshold_consecutive_failures():
    breaker, clock = _breaker()
    for _ in range(2):
        assert breaker.before_request("down.example") is None
        breaker.record_failure("down.example")
    assert breaker.before_request("down.example") is None
    breaker.record_failure("down.example")

    with pytest.raises(CircuitOpenError) as info:
        breaker.before_request("down.example")
    err = info.value
    assert err.host == "down.example"
    assert err.retry_after == pytest.approx(60.0)
    assert "down.example" in str(err)
    assert "retry after 60s" in str(err)


def test_open_breaker_fails_fast_until_cooldown_elapses():
    breaker, clock = _breaker(threshold=1, cooldown=30.0)
    breaker.record_failure("down.example")
    clock.advance(20.0)
    with pytest.raises(CircuitOpenError) as info:
        breaker.before_request("down.example")
    assert info.value.retry_after == pytest.approx(10.0)
    assert "retry after 10s" in str(info.value)


def test_success_resets_consecutive_failure_count():
    breaker, _ = _breaker()
    breaker.record_failure("flaky.example")
    breaker.record_failure("flaky.example")
    breaker.record_success("flaky.example")
    breaker.record_failure("flaky.example")
    breaker.record_failure("flaky.example")
    assert breaker.before_request("flaky.example") is None


def test_half_open_allows_single_probe_and_success_closes():
    breaker, clock = _breaker(threshold=1, cooldown=30.0)
    breaker.record_failure("down.example")
    clock.advance(30.0)

    probe = breaker.before_request("down.example")
    assert probe is not None  # the probe
    with pytest.raises(CircuitOpenError) as info:
        breaker.before_request("down.example")  # concurrent caller
    assert info.value.probing is True
    assert "down.example" in str(info.value)

    breaker.record_success("down.example", probe)
    assert breaker.before_request("down.example") is None
    assert breaker.before_request("down.example") is None


def test_half_open_probe_failure_reopens_for_full_cooldown():
    breaker, clock = _breaker(threshold=3, cooldown=30.0)
    for _ in range(3):
        breaker.record_failure("down.example")
    clock.advance(31.0)
    probe = breaker.before_request("down.example")
    assert probe is not None

    breaker.record_failure("down.example", token=probe)
    with pytest.raises(CircuitOpenError) as info:
        breaker.before_request("down.example")
    assert info.value.probing is False
    assert info.value.retry_after == pytest.approx(30.0)


def test_released_probe_lets_the_next_caller_probe():
    breaker, clock = _breaker(threshold=1, cooldown=30.0)
    breaker.record_failure("down.example")
    clock.advance(30.0)
    probe = breaker.before_request("down.example")
    assert probe is not None
    breaker.release("down.example", probe)
    assert breaker.before_request("down.example") not in (None, probe)


def test_probe_outliving_the_cooldown_keeps_its_slot():
    breaker, clock = _breaker(threshold=1, cooldown=30.0)
    breaker.record_failure("down.example")
    clock.advance(30.0)
    probe = breaker.before_request("down.example")
    assert probe is not None

    clock.advance(90.0)  # three cooldowns later the probe is still running
    with pytest.raises(CircuitOpenError) as info:
        breaker.before_request("down.example")
    assert info.value.probing is True
    assert info.value.retry_after == pytest.approx(resilience.PROBE_TIMEOUT - 90.0)

    breaker.record_success("down.example", probe)
    assert breaker.before_request("down.example") is None


def test_abandoned_probe_lease_expires_after_the_probe_timeout():
    breaker, clock = _breaker(threshold=1, cooldown=30.0, probe_timeout=120.0)
    breaker.record_failure("down.example")
    clock.advance(30.0)
    assert breaker.before_request("down.example") is not None
    clock.advance(119.0)
    with pytest.raises(CircuitOpenError):
        breaker.before_request("down.example")
    clock.advance(1.0)
    assert breaker.before_request("down.example") is not None


def test_stale_probe_token_cannot_settle_or_release_a_newer_probe():
    breaker, clock = _breaker(threshold=1, cooldown=30.0, probe_timeout=60.0)
    breaker.record_failure("down.example")
    clock.advance(30.0)
    stale = breaker.before_request("down.example")
    clock.advance(60.0)  # the first lease ran out; a second probe takes over
    current = breaker.before_request("down.example")
    assert current is not None and current != stale

    breaker.release("down.example", stale)
    breaker.record_success("down.example", stale)
    breaker.record_failure("down.example", token=stale)
    with pytest.raises(CircuitOpenError) as info:
        breaker.before_request("down.example")
    assert info.value.probing is True

    breaker.record_failure("down.example", token=current)
    with pytest.raises(CircuitOpenError) as info:
        breaker.before_request("down.example")
    assert info.value.probing is False
    assert info.value.retry_after == pytest.approx(30.0)


def test_results_without_the_probe_token_are_ignored_while_open():
    breaker, clock = _breaker(threshold=1, cooldown=30.0)
    breaker.record_failure("down.example")
    clock.advance(10.0)
    # Requests admitted before the circuit opened end after it did.
    breaker.record_failure("down.example")
    breaker.record_success("down.example")
    with pytest.raises(CircuitOpenError) as info:
        breaker.before_request("down.example")
    assert info.value.retry_after == pytest.approx(20.0)

    clock.advance(20.0)
    probe = breaker.before_request("down.example")
    breaker.record_success("down.example")
    breaker.record_failure("down.example")
    with pytest.raises(CircuitOpenError) as info:
        breaker.before_request("down.example")
    assert info.value.probing is True
    breaker.record_success("down.example", probe)
    assert breaker.before_request("down.example") is None


def test_probe_token_from_an_earlier_cycle_is_ignored_once_closed():
    breaker, clock = _breaker(threshold=2, cooldown=30.0)
    breaker.record_failure("down.example")
    breaker.record_failure("down.example")
    clock.advance(30.0)
    probe = breaker.before_request("down.example")
    breaker.record_success("down.example", probe)

    breaker.record_failure("down.example")
    breaker.record_failure("down.example", token=probe)  # not counted
    assert breaker.before_request("down.example") is None
    breaker.record_success("down.example", probe)  # does not reset the count
    breaker.record_failure("down.example")
    with pytest.raises(CircuitOpenError):
        breaker.before_request("down.example")


def test_zero_cooldown_makes_every_request_after_the_threshold_a_probe():
    breaker, _ = _breaker(threshold=1, cooldown=0.0)
    breaker.record_failure("down.example")
    probe = breaker.before_request("down.example")
    assert probe is not None
    with pytest.raises(CircuitOpenError) as info:
        breaker.before_request("down.example")  # still one probe at a time
    assert info.value.probing is True

    breaker.record_failure("down.example", token=probe)
    second = breaker.before_request("down.example")
    assert second is not None and second != probe


async def test_concurrent_callers_get_exactly_one_probe():
    breaker, clock = _breaker(threshold=1, cooldown=30.0)
    breaker.record_failure("down.example")
    clock.advance(30.0)

    async def caller():
        await asyncio.sleep(0)
        try:
            return breaker.before_request("down.example")
        except CircuitOpenError as exc:
            return exc

    results = await asyncio.gather(*(caller() for _ in range(20)))
    probes = [r for r in results if isinstance(r, int)]
    refused = [r for r in results if isinstance(r, CircuitOpenError)]
    assert len(probes) == 1
    assert len(refused) == 19
    assert all(exc.probing for exc in refused)


def test_release_without_probe_is_harmless():
    breaker, _ = _breaker()
    breaker.release("never.example", 1)
    breaker.record_failure("once.example")
    breaker.release("once.example", 1)
    assert breaker.before_request("once.example") is None


def test_breaker_state_does_not_leak_across_hosts():
    breaker, _ = _breaker(threshold=1)
    breaker.record_failure("down.example")
    with pytest.raises(CircuitOpenError):
        breaker.before_request("down.example")
    assert breaker.before_request("up.example") is None
    assert breaker.before_request("down.example:8443") is None


def test_retry_after_hint_extends_cooldown_with_a_cap():
    breaker, _ = _breaker(threshold=1, cooldown=30.0)
    breaker.record_failure("slow.example", retry_after=90.0)
    with pytest.raises(CircuitOpenError) as info:
        breaker.before_request("slow.example")
    assert info.value.retry_after == pytest.approx(90.0)

    breaker.record_failure("hostile.example", retry_after=10_000_000.0)
    with pytest.raises(CircuitOpenError) as info:
        breaker.before_request("hostile.example")
    assert info.value.retry_after == pytest.approx(resilience.MAX_COOLDOWN)


def test_short_retry_after_hint_never_shortens_cooldown():
    breaker, _ = _breaker(threshold=1, cooldown=30.0)
    breaker.record_failure("down.example", retry_after=1.0)
    with pytest.raises(CircuitOpenError) as info:
        breaker.before_request("down.example")
    assert info.value.retry_after == pytest.approx(30.0)


def test_threshold_zero_disables_the_breaker():
    breaker, _ = _breaker(threshold=0)
    for _ in range(10):
        breaker.record_failure("down.example")
    assert breaker.before_request("down.example") is None


def test_breaker_bounds_tracked_hosts():
    clock = FakeClock()
    breaker = HostCircuitBreaker(threshold=1, cooldown=30.0, clock=clock, max_hosts=2)
    breaker.record_failure("a.example")
    breaker.record_failure("b.example")
    breaker.record_failure("c.example")  # evicts the oldest host
    assert breaker.before_request("a.example") is None
    with pytest.raises(CircuitOpenError):
        breaker.before_request("c.example")


def test_empty_host_is_never_gated():
    breaker, _ = _breaker(threshold=1)
    breaker.record_failure("")
    assert breaker.before_request("") is None


def test_extract_breaker_singleton_reads_settings(monkeypatch):
    monkeypatch.setattr(settings, "extract_breaker_threshold", 7)
    monkeypatch.setattr(settings, "extract_breaker_cooldown", 12.0)
    resilience.reset_extract_breaker()
    breaker = resilience.extract_breaker()
    assert breaker is resilience.extract_breaker()
    assert breaker.threshold == 7
    assert breaker.cooldown == 12.0
    assert breaker.probe_timeout == resilience.PROBE_TIMEOUT
    resilience.reset_extract_breaker()
    assert resilience.extract_breaker() is not breaker


# ---------------------------------------------------------------------------
# crawler.extract integration (real ScrapingAgent, mocked transport)
# ---------------------------------------------------------------------------


@pytest.fixture
def fast_retry(monkeypatch):
    """Zero backoff so integration tests never sleep for real."""
    monkeypatch.setattr(settings, "extract_retry_attempts", 2)
    monkeypatch.setattr(settings, "extract_retry_base_delay", 0.0)
    monkeypatch.setattr(settings, "extract_retry_max_delay", 0.0)


@pytest.fixture
def breaker_clock(monkeypatch):
    clock = FakeClock()
    breaker = HostCircuitBreaker(threshold=2, cooldown=30.0, clock=clock)
    monkeypatch.setattr(resilience, "_extract_breaker", breaker)
    return clock


def _http_only_agent(handler) -> ScrapingAgent:
    adapter = RetryingHttpClient(lambda **_: _client(handler))
    return ScrapingAgent(
        strategies={"basic_http": BasicHTTPStrategy(timeout=5, http_client=adapter)},
        respect_robots=False,
    )


@pytest.fixture
def allow_hosts(monkeypatch):
    monkeypatch.setattr("wet.sources.crawler.is_safe_url", lambda url: True)
    monkeypatch.setattr(
        "hull_web.scraper.strategies.basic_http.is_safe_url", lambda url: True
    )


async def _extract(agent, urls):
    from wet.sources import crawler

    with patch.object(crawler, "_get_scraping_agent", AsyncMock(return_value=agent)):
        return json.loads(await crawler.extract(urls))


HTML = (
    "<html><head><title>Ok</title></head><body>"
    + ("<p>word</p>" * 50)
    + "</body></html>"
)


async def test_extract_opens_breaker_and_then_fails_fast(
    fast_retry, breaker_clock, allow_hosts
):
    calls: list[str] = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(503, text="down")

    agent = _http_only_agent(handler)
    for i in range(2):
        [entry] = await _extract(agent, [f"https://down.example/{i}"])
        assert "error" in entry
    hits_before = len(calls)
    assert hits_before == 4  # 2 extracts x 2 attempts

    [entry] = await _extract(agent, ["https://down.example/2"])
    assert len(calls) == hits_before  # fast fail, no request sent
    assert "down.example" in entry["error"]
    assert "retry after 30s" in entry["error"]
    assert entry["retry_after"] == 30


async def test_extract_breaker_is_per_host(fast_retry, breaker_clock, allow_hosts):
    def handler(request):
        if request.url.host == "down.example":
            return httpx.Response(503, text="down")
        return httpx.Response(200, text=HTML, headers={"content-type": "text/html"})

    agent = _http_only_agent(handler)
    for i in range(2):
        await _extract(agent, [f"https://down.example/{i}"])

    entries = await _extract(agent, ["https://down.example/x", "https://up.example/x"])
    by_url = {e["url"]: e for e in entries}
    assert "retry after" in by_url["https://down.example/x"]["error"]
    assert "error" not in by_url["https://up.example/x"]


async def test_extract_definitive_http_errors_do_not_open_breaker(
    fast_retry, breaker_clock, allow_hosts
):
    calls: list[str] = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(404, text="missing")

    agent = _http_only_agent(handler)
    for i in range(4):
        [entry] = await _extract(agent, [f"https://up.example/{i}"])
        assert "error" in entry
        assert "retry after" not in entry["error"]
    assert len(calls) == 4


async def test_extract_half_open_probe_success_closes_breaker(
    fast_retry, breaker_clock, allow_hosts
):
    healthy = {"value": False}

    def handler(request):
        if healthy["value"]:
            return httpx.Response(200, text=HTML, headers={"content-type": "text/html"})
        return httpx.Response(503, text="down")

    agent = _http_only_agent(handler)
    for i in range(2):
        await _extract(agent, [f"https://down.example/{i}"])

    breaker_clock.advance(30.0)
    healthy["value"] = True
    [probe] = await _extract(agent, ["https://down.example/probe"])
    assert "error" not in probe
    [after] = await _extract(agent, ["https://down.example/after"])
    assert "error" not in after


async def test_extract_half_open_probe_failure_reopens(
    fast_retry, breaker_clock, allow_hosts
):
    calls: list[str] = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(503, text="down")

    agent = _http_only_agent(handler)
    for i in range(2):
        await _extract(agent, [f"https://down.example/{i}"])
    breaker_clock.advance(30.0)

    [probe] = await _extract(agent, ["https://down.example/probe"])
    assert "retry after" not in probe["error"]  # the probe really ran
    hits = len(calls)
    [entry] = await _extract(agent, ["https://down.example/next"])
    assert "retry after 30s" in entry["error"]
    assert len(calls) == hits


async def test_extract_releases_probe_when_cancelled(breaker_clock, allow_hosts):
    import asyncio

    from wet.sources import crawler

    breaker = resilience.extract_breaker()
    breaker.record_failure("slow.example")
    breaker.record_failure("slow.example")
    breaker_clock.advance(30.0)

    started = asyncio.Event()

    async def hang(url):
        started.set()
        await asyncio.sleep(3600)

    agent = MagicMock()
    agent.scrape = hang
    with patch.object(crawler, "_get_scraping_agent", AsyncMock(return_value=agent)):
        task = asyncio.create_task(crawler.extract(["https://slow.example/a"]))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    # The cancelled probe released its slot: the next caller may probe.
    assert breaker.before_request("slow.example") is not None


async def test_extract_probe_past_its_deadline_counts_as_a_failure(
    breaker_clock, allow_hosts, monkeypatch
):
    from wet.sources import crawler

    breaker = HostCircuitBreaker(
        threshold=1, cooldown=30.0, clock=breaker_clock, probe_timeout=0.05
    )
    monkeypatch.setattr(resilience, "_extract_breaker", breaker)
    breaker.record_failure("slow.example")
    breaker_clock.advance(30.0)

    async def hang(url):
        await asyncio.sleep(3600)

    agent = MagicMock()
    agent.scrape = hang
    with patch.object(crawler, "_get_scraping_agent", AsyncMock(return_value=agent)):
        [entry] = json.loads(await crawler.extract(["https://slow.example/a"]))
    assert "timed out" in entry["error"].lower()
    assert "retry_after" not in entry
    with pytest.raises(CircuitOpenError) as info:
        breaker.before_request("slow.example")
    assert info.value.probing is False
    assert info.value.retry_after == pytest.approx(30.0)


async def test_concurrent_extracts_send_exactly_one_probe(
    fast_retry, breaker_clock, allow_hosts, monkeypatch
):
    from wet.sources import crawler

    monkeypatch.setattr(crawler, "_browser_semaphore", None)
    entered = asyncio.Event()
    gate = asyncio.Event()
    calls: list[str] = []

    async def handler(request):
        calls.append(str(request.url))
        entered.set()
        await gate.wait()
        return httpx.Response(200, text=HTML, headers={"content-type": "text/html"})

    agent = _http_only_agent(handler)
    breaker = resilience.extract_breaker()
    breaker.record_failure("down.example")
    breaker.record_failure("down.example")
    breaker_clock.advance(30.0)

    def wave(tag):
        return asyncio.gather(
            *(crawler.extract([f"https://down.example/{tag}{i}"]) for i in range(5))
        )

    with patch.object(crawler, "_get_scraping_agent", AsyncMock(return_value=agent)):
        first = asyncio.ensure_future(wave("a"))
        await entered.wait()
        breaker_clock.advance(90.0)  # the probe outlives the 30s cooldown
        second = await wave("b")
        assert len(calls) == 1
        gate.set()
        entries = [json.loads(raw)[0] for raw in [*await first, *second]]
        [after] = json.loads(await crawler.extract(["https://down.example/after"]))

    assert len(calls) == 2  # the probe, then the request after it closed
    assert sum("error" not in entry for entry in entries) == 1
    refused = [entry for entry in entries if "error" in entry]
    assert len(refused) == 9
    assert all("probe is already in flight" in e["error"] for e in refused)
    assert "error" not in after


async def test_extract_cloudflare_origin_down_opens_breaker(
    fast_retry, breaker_clock, allow_hosts
):
    calls: list[str] = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(522, text="origin down")

    agent = _http_only_agent(handler)
    for i in range(2):
        [entry] = await _extract(agent, [f"https://down.example/{i}"])
        assert "error" in entry
    assert len(calls) == 2  # 522 is not retried

    [entry] = await _extract(agent, ["https://down.example/2"])
    assert len(calls) == 2
    assert "retry after 30s" in entry["error"]


async def test_markitdown_download_retries_transient_status(fast_retry, allow_hosts):
    from wet.sources import crawler

    handler, calls = _sequence(503, 200)
    with (
        patch.object(crawler, "_safe_httpx_client", lambda **_: _client(handler)),
        patch("markitdown.MarkItDown") as md_cls,
    ):
        md_cls.return_value.convert_stream.return_value = MagicMock(
            text_content="converted"
        )
        result = await crawler._extract_with_markitdown("https://docs.example/a.pdf")
    assert result["content"] == "converted"
    assert len(calls) == 2


def test_scraping_agent_basic_http_uses_retrying_client(monkeypatch):
    from wet.sources.crawler import _build_scraping_agent

    monkeypatch.setattr(settings, "browser_backends", "")
    monkeypatch.setattr(settings, "capsolver_api_key", "")
    agent = _build_scraping_agent(stealth=True)
    basic = agent.strategies["basic_http"]
    assert isinstance(basic._http_client, RetryingHttpClient)


# ---------------------------------------------------------------------------
# structured extraction surfaces per-URL failures
# ---------------------------------------------------------------------------


async def test_structured_extract_reports_url_errors_when_nothing_extracted():
    from wet.sources import structured

    payload = json.dumps(
        [
            {
                "url": "https://down.example/a",
                "error": "Circuit open for down.example; retry after 30s.",
                "retry_after": 30,
            }
        ]
    )
    with (
        patch.object(structured, "raw_extract", AsyncMock(return_value=payload)),
        patch.object(structured, "has_llm_provider", return_value=True),
    ):
        out = json.loads(
            await structured.extract_structured(
                ["https://down.example/a"],
                {"type": "object", "properties": {"title": {"type": "string"}}},
                prompt="extract",
            )
        )
    assert out["error"] == "No content extracted from the provided URLs."
    assert out["url_errors"] == [
        {
            "url": "https://down.example/a",
            "error": "Circuit open for down.example; retry after 30s.",
        }
    ]


# ---------------------------------------------------------------------------
# tool-level cache never stores open-circuit or transient answers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload,is_error",
    [
        (json.dumps([{"url": "https://a.example/", "markdown": "ok"}]), False),
        (
            json.dumps(
                [
                    {"url": "https://a.example/", "markdown": "ok"},
                    {"url": "https://b.example/", "error": "x", "retry_after": 5},
                ]
            ),
            True,
        ),
        (
            json.dumps(
                [
                    {"url": "https://a.example/", "markdown": "ok"},
                    {"url": "https://b.example/", "error": "x", "transient": True},
                ]
            ),
            True,
        ),
        (json.dumps([{"url": "https://a.example/", "error": "HTTP 404"}]), False),
        (json.dumps(["not a dict"]), False),
    ],
)
def test_payload_with_open_circuit_entry_is_not_cacheable(payload, is_error):
    from wet.server import _payload_is_error

    assert _payload_is_error(payload) is is_error


@pytest.fixture
def tool_cache(monkeypatch):
    """The server's real per-sub web cache, under the isolated test HOME."""
    from wet import server

    cache = server._PerSubCache()
    monkeypatch.setattr(server, "_web_cache", cache)
    monkeypatch.setattr(server.settings, "tool_timeout", 0)
    yield cache
    cache.close()


async def _extract_tool(agent, url):
    """One ``extract(action="extract")`` tool call, cache lookup included."""
    from structured import payload as tool_payload

    from wet import server
    from wet.sources import crawler

    with patch.object(crawler, "_get_scraping_agent", AsyncMock(return_value=agent)):
        result = await server.extract(action="extract", urls=[url])
    [entry] = tool_payload(result)["results"]
    return entry


async def test_extract_tool_does_not_cache_transient_failure(
    fast_retry, breaker_clock, allow_hosts, tool_cache
):
    calls: list[str] = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(503, text="down")

    agent = _http_only_agent(handler)
    url = "https://flaky.example/status/503?a=1"
    first = await _extract_tool(agent, url)
    second = await _extract_tool(agent, url)

    assert len(calls) == 4  # the repeat reached the host again: 2 calls x 2 attempts
    assert first["transient"] is True
    assert second["transient"] is True
    assert "retry_after" not in first


async def test_extract_tool_still_caches_definitive_failure(
    fast_retry, breaker_clock, allow_hosts, tool_cache
):
    calls: list[str] = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(404, text="missing")

    agent = _http_only_agent(handler)
    url = "https://up.example/gone"
    first = await _extract_tool(agent, url)
    second = await _extract_tool(agent, url)

    assert len(calls) == 1  # the repeat was served from the cache
    assert "error" in first
    assert "transient" not in first
    assert second == first


async def test_extract_tool_cache_key_keeps_the_url_order(
    fast_retry, breaker_clock, allow_hosts, tool_cache
):
    from structured import payload as tool_payload

    from wet import server
    from wet.sources import crawler

    calls: list[str] = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, text=HTML, headers={"content-type": "text/html"})

    agent = _http_only_agent(handler)
    a, b = "https://one.example/page", "https://two.example/page"

    async def extract_tool(urls):
        with patch.object(
            crawler, "_get_scraping_agent", AsyncMock(return_value=agent)
        ):
            result = await server.extract(action="extract", urls=urls)
        return [entry["url"] for entry in tool_payload(result)["results"]]

    orders = [await extract_tool(urls) for urls in ([a, b], [b, a], [a, b], [b, a])]

    # Results follow the request order, so each order has its own cache entry.
    assert orders == [[a, b], [b, a], [a, b], [b, a]]
    assert len(calls) == 4  # each order fetched both URLs once, then hit its entry


def _store_row_keyed_on_sorted_urls(cache, kind, old_params, rows):
    """Write ``rows`` the way earlier releases did, under ``urls`` sorted.

    The cache is closed afterwards, so the next tool call reads the row back
    from its SQLite file, as a server started after an upgrade would.
    """
    from wet import server

    assert old_params["urls"] == sorted(old_params["urls"])
    cache.set(kind, old_params, json.dumps(rows), None, server.current_sub())
    cache.close()


async def test_extract_tool_ignores_a_row_cached_under_the_sorted_url_key(
    fast_retry, breaker_clock, allow_hosts, tool_cache
):
    from structured import payload as tool_payload

    from wet import server
    from wet.sources import crawler

    calls: list[str] = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, text=HTML, headers={"content-type": "text/html"})

    agent = _http_only_agent(handler)
    a, b = "https://one.example/page", "https://two.example/page"
    # An earlier release cached extract(urls=[b, a]) under sorted urls [a, b].
    _store_row_keyed_on_sorted_urls(
        tool_cache,
        "extract",
        {"urls": [a, b], "format": "markdown", "stealth": False},
        [{"url": b, "content": "stale"}, {"url": a, "content": "stale"}],
    )

    with patch.object(crawler, "_get_scraping_agent", AsyncMock(return_value=agent)):
        result = await server.extract(action="extract", urls=[a, b])
    entries = tool_payload(result)["results"]

    assert [entry["url"] for entry in entries] == [a, b]
    assert all(entry.get("content") != "stale" for entry in entries)
    assert len(calls) == 2  # both URLs were fetched, the old row was not served


# ---------------------------------------------------------------------------
# crawl: a root that could not be fetched is an error entry, never an empty
# success, so the tool cache can tell a transient failure from an answer
# ---------------------------------------------------------------------------


class _FakeCrawler:
    """Stands in for the shared Crawl4AI browser: one canned result per URL."""

    def __init__(self, pages):
        self.pages = pages
        self.calls: list[str] = []

    async def arun(self, url, config=None):
        self.calls.append(url)
        page = self.pages[url]
        if isinstance(page, Exception):
            raise page
        return page


def _crawled(status=200, *, success=True, error=None, links=(), final_status=None):
    """A Crawl4AI-shaped result.

    ``status`` is the first hop's status and ``final_status`` the last
    redirect hop's, as Crawl4AI reports them. Crawl4AI sets ``success`` for
    any page that returned HTML, error pages included.
    """
    return SimpleNamespace(
        success=success,
        status_code=status,
        redirected_status_code=status if final_status is None else final_status,
        error_message=error,
        markdown=f"page body {status}",
        cleaned_html="<p>page</p>",
        metadata={"title": "Page"},
        links={"internal": [{"href": link} for link in links], "external": []},
    )


async def _crawl_tool(browser, url, *, depth=1):
    """One ``extract(action="crawl")`` tool call, cache lookup included."""
    from structured import payload as tool_payload

    from wet import server
    from wet.sources import crawler

    with patch.object(crawler, "_get_crawler", AsyncMock(return_value=browser)):
        result = await server.extract(action="crawl", urls=[url], depth=depth)
    return tool_payload(result)["results"]


async def _crawl(browser, urls, **kwargs):
    from wet.sources import crawler

    with patch.object(crawler, "_get_crawler", AsyncMock(return_value=browser)):
        return json.loads(await crawler.crawl(urls, **kwargs))


_TRANSIENT_ROOTS = {
    "blocked-503": _crawled(
        503, success=False, error="Blocked by anti-bot protection: HTTP 503"
    ),
    "rate-limited": _crawled(
        429, success=False, error="Blocked by anti-bot protection: HTTP 429"
    ),
    "bad-gateway-page": _crawled(502),
    "origin-down-page": _crawled(522),
    "redirect-to-unavailable": _crawled(301, final_status=503),
    "navigation-failed": _crawled(
        None,
        success=False,
        error="Failed on navigating ACS-GOTO: net::ERR_CONNECTION_RESET",
    ),
    "browser-error": RuntimeError("Browser has been closed"),
}


@pytest.mark.parametrize("case", sorted(_TRANSIENT_ROOTS))
async def test_crawl_tool_does_not_cache_transient_root_failure(
    allow_hosts, tool_cache, case
):
    root = f"https://crawl.example/{case}"
    browser = _FakeCrawler({root: _TRANSIENT_ROOTS[case]})
    first = await _crawl_tool(browser, root)
    second = await _crawl_tool(browser, root)

    assert browser.calls == [root, root]  # the repeat crawled the root again
    [entry] = first
    assert entry["url"] == root
    assert entry["error"]
    assert entry["transient"] is True
    assert "content" not in entry
    assert "retry_after" not in entry
    assert second == first


_DEFINITIVE_ROOTS = {
    "not-found-page": (_crawled(404), "HTTP 404"),
    "server-error-page": (_crawled(500), "HTTP 500"),
    "robots-denied": (
        _crawled(403, success=False, error="Access denied by robots.txt"),
        "Access denied by robots.txt",
    ),
}


@pytest.mark.parametrize("case", sorted(_DEFINITIVE_ROOTS))
async def test_crawl_tool_caches_definitive_root_failure(allow_hosts, tool_cache, case):
    page, error = _DEFINITIVE_ROOTS[case]
    root = f"https://crawl.example/{case}"
    browser = _FakeCrawler({root: page})
    first = await _crawl_tool(browser, root)
    second = await _crawl_tool(browser, root)

    assert browser.calls == [root]  # the repeat was served from the cache
    assert first == [{"url": root, "error": error}]
    assert second == first


async def test_crawl_tool_caches_unsafe_root_as_definitive_error(
    tool_cache, monkeypatch
):
    monkeypatch.setattr("wet.sources.crawler.is_safe_url", lambda url: False)
    root = "https://internal.example/admin"
    browser = _FakeCrawler({})
    first = await _crawl_tool(browser, root)
    second = await _crawl_tool(browser, root)

    assert browser.calls == []
    assert first == [{"url": root, "error": "Security Alert: Unsafe URL blocked"}]
    assert second == first


async def test_crawl_tool_caches_root_whose_links_all_failed(allow_hosts, tool_cache):
    root = "https://crawl.example/docs"
    child = "https://crawl.example/docs/gone"
    browser = _FakeCrawler({root: _crawled(200, links=[child]), child: _crawled(404)})
    first = await _crawl_tool(browser, root)
    second = await _crawl_tool(browser, root)

    assert browser.calls == [root, child]  # the repeat was served from the cache
    [page] = first
    assert page["url"] == root
    assert page["content"] == "page body 200"
    assert "error" not in page
    assert second == first


async def test_crawl_failed_root_does_not_use_the_page_budget(allow_hosts):
    down, up = "https://down.example/", "https://up.example/"
    browser = _FakeCrawler(
        {
            down: _crawled(None, success=False, error="Timeout 60000ms exceeded"),
            up: _crawled(200),
        }
    )
    out = await _crawl(browser, [down, up], depth=0, max_pages=1)

    assert [entry["url"] for entry in out] == [down, up]
    assert out[0] == {
        "url": down,
        "error": "Timeout 60000ms exceeded",
        "transient": True,
    }
    assert out[1]["content"] == "page body 200"


async def test_crawl_root_reached_first_as_a_link_still_reports_its_failure(
    allow_hosts,
):
    first_root, second_root = "https://site.example/a", "https://site.example/b"
    browser = _FakeCrawler(
        {
            first_root: _crawled(200, links=[second_root]),
            second_root: _crawled(503, success=False, error="Blocked: HTTP 503"),
        }
    )
    out = await _crawl(browser, [first_root, second_root], depth=1)

    assert browser.calls == [first_root, second_root]
    assert [entry["url"] for entry in out] == [first_root, second_root]
    assert out[1]["transient"] is True


@pytest.mark.parametrize("case", sorted(_TRANSIENT_ROOTS))
async def test_crawl_tool_does_not_cache_a_crawl_whose_link_failed_transiently(
    allow_hosts, tool_cache, case
):
    root = "https://crawl.example/docs"
    child = f"https://crawl.example/docs/{case}"
    browser = _FakeCrawler(
        {root: _crawled(200, links=[child]), child: _TRANSIENT_ROOTS[case]}
    )
    first = await _crawl_tool(browser, root)
    second = await _crawl_tool(browser, root)

    assert browser.calls == [root, child, root, child]  # the repeat crawled again
    page, failure = first
    assert page["url"] == root
    assert page["content"] == "page body 200"
    assert failure["url"] == child
    assert failure["error"]
    assert failure["transient"] is True
    assert "content" not in failure
    assert second == first


async def test_crawl_tool_caches_the_loaded_pages_when_a_link_failed_definitively(
    allow_hosts, tool_cache
):
    root = "https://crawl.example/docs"
    gone, up = "https://crawl.example/docs/gone", "https://crawl.example/docs/up"
    browser = _FakeCrawler(
        {
            root: _crawled(200, links=[gone, up]),
            gone: _crawled(404),
            up: _crawled(200),
        }
    )
    first = await _crawl_tool(browser, root)
    second = await _crawl_tool(browser, root)

    assert browser.calls == [root, gone, up]  # the repeat was served from the cache
    assert [entry["url"] for entry in first] == [root, up]
    assert all("error" not in entry for entry in first)
    assert second == first


async def test_crawl_tool_cache_key_includes_format_and_stealth(
    allow_hosts, tool_cache
):
    from structured import payload as tool_payload

    from wet import server
    from wet.sources import crawler

    root = "https://crawl.example/docs"
    browser = _FakeCrawler({root: _crawled(200)})
    get_crawler = AsyncMock(return_value=browser)

    async def crawl_tool(**kwargs):
        with patch.object(crawler, "_get_crawler", get_crawler):
            result = await server.extract(action="crawl", urls=[root], **kwargs)
        [page] = tool_payload(result)["results"]
        return page

    markdown = await crawl_tool()
    html = await crawl_tool(format="html")
    stealthy = await crawl_tool(stealth=True)
    again = await crawl_tool()

    assert browser.calls == [root, root, root]  # only the last call was cached
    assert markdown["content"] == "page body 200"
    assert html["content"] == "<p>page</p>"
    assert [call.args for call in get_crawler.await_args_list] == [
        (False,),
        (False,),
        (True,),
    ]
    assert stealthy == markdown
    assert again == markdown


async def test_crawl_tool_cache_key_keeps_the_url_order(allow_hosts, tool_cache):
    from structured import payload as tool_payload

    from wet import server
    from wet.sources import crawler

    a, b = "https://site.example/a", "https://site.example/b"
    browser = _FakeCrawler({a: _crawled(200, links=[b]), b: _crawled(200, links=[a])})

    async def crawl_tool(urls):
        with patch.object(crawler, "_get_crawler", AsyncMock(return_value=browser)):
            result = await server.extract(action="crawl", urls=urls, depth=1)
        return [(e["url"], e["depth"]) for e in tool_payload(result)["results"]]

    crawls = [await crawl_tool(urls) for urls in ([a, b], [b, a], [a, b], [b, a])]

    # The first root claims the pages both roots link to, so the order changes
    # the answer and each order has its own cache entry.
    assert crawls == [[(a, 0), (b, 1)], [(b, 0), (a, 1)]] * 2
    assert browser.calls == [a, b, b, a]  # the last two calls hit their entries


async def test_crawl_tool_ignores_a_row_cached_under_the_sorted_url_key(
    allow_hosts, tool_cache
):
    from structured import payload as tool_payload

    from wet import server
    from wet.sources import crawler

    a, b = "https://site.example/a", "https://site.example/b"
    browser = _FakeCrawler({a: _crawled(200, links=[b]), b: _crawled(200, links=[a])})
    # An earlier release cached crawl(urls=[b, a]) under sorted urls [a, b],
    # with no format or stealth in the key. This test is a guard: the crawl key
    # now also carries format and stealth, which already keeps it from matching
    # such a row; url_order keeps crawl consistent with extract and map.
    _store_row_keyed_on_sorted_urls(
        tool_cache,
        "crawl",
        {"urls": [a, b], "depth": 1, "max_pages": 20},
        [
            {"url": b, "depth": 0, "content": "stale"},
            {"url": a, "depth": 1, "content": "stale"},
        ],
    )

    with patch.object(crawler, "_get_crawler", AsyncMock(return_value=browser)):
        result = await server.extract(action="crawl", urls=[a, b], depth=1)
    pages = tool_payload(result)["results"]

    assert [(page["url"], page["depth"]) for page in pages] == [(a, 0), (b, 1)]
    assert browser.calls == [a, b]  # crawled again, the old row was not served


# ---------------------------------------------------------------------------
# map: a root that could not be fetched is an error entry, not a discovered
# URL, so the tool cache can tell a transient failure from an answer
# ---------------------------------------------------------------------------


async def _map_tool(browser, url, *, depth=1, **kwargs):
    """One ``extract(action="map")`` tool call, cache lookup included."""
    from structured import payload as tool_payload

    from wet import server
    from wet.sources import crawler

    with patch.object(crawler, "_get_crawler", AsyncMock(return_value=browser)):
        result = await server.extract(action="map", urls=[url], depth=depth, **kwargs)
    return tool_payload(result)["results"]


async def _map(browser, urls, **kwargs):
    from wet.sources import crawler

    with patch.object(crawler, "_get_crawler", AsyncMock(return_value=browser)):
        return json.loads(await crawler.sitemap(urls, **kwargs))


@pytest.mark.parametrize("case", sorted(_TRANSIENT_ROOTS))
async def test_map_tool_does_not_cache_transient_root_failure(
    allow_hosts, tool_cache, case
):
    root = f"https://map.example/{case}"
    browser = _FakeCrawler({root: _TRANSIENT_ROOTS[case]})
    first = await _map_tool(browser, root)
    second = await _map_tool(browser, root)

    assert browser.calls == [root, root]  # the repeat mapped the root again
    [entry] = first
    assert entry["url"] == root
    assert entry["error"]
    assert entry["transient"] is True
    assert "depth" not in entry
    assert "retry_after" not in entry
    assert second == first


@pytest.mark.parametrize("respect_robots", [False, True])
@pytest.mark.parametrize("case", sorted(_DEFINITIVE_ROOTS))
async def test_map_tool_caches_definitive_root_failure(
    allow_hosts, tool_cache, monkeypatch, case, respect_robots
):
    from wet.sources import crawler

    monkeypatch.setattr(crawler.settings, "respect_robots_txt", respect_robots)
    page, error = _DEFINITIVE_ROOTS[case]
    root = f"https://map.example/{case}"
    browser = _FakeCrawler({root: page})
    first = await _map_tool(browser, root)
    second = await _map_tool(browser, root)

    assert browser.calls == [root]  # the repeat was served from the cache
    assert first == [{"url": root, "error": error}]
    assert second == first


async def test_map_tool_caches_unsafe_root_as_definitive_error(tool_cache, monkeypatch):
    monkeypatch.setattr("wet.sources.crawler.is_safe_url", lambda url: False)
    root = "https://internal.example/admin"
    browser = _FakeCrawler({})
    first = await _map_tool(browser, root)
    second = await _map_tool(browser, root)

    assert browser.calls == []
    assert first == [{"url": root, "error": "Security Alert: Unsafe URL blocked"}]
    assert second == first


async def test_map_tool_caches_a_root_that_loaded(allow_hosts, tool_cache):
    root = "https://map.example/docs"
    child = "https://map.example/docs/page"
    browser = _FakeCrawler({root: _crawled(200, links=[child]), child: _crawled(200)})
    first = await _map_tool(browser, root)
    second = await _map_tool(browser, root)

    assert browser.calls == [root, child]  # the repeat was served from the cache
    assert first == [{"url": root, "depth": 0}, {"url": child, "depth": 1}]
    assert second == first


async def test_map_tool_cache_key_leaves_out_format_and_stealth_it_ignores(
    allow_hosts, tool_cache
):
    from wet.sources import crawler

    root = "https://map.example/docs"
    browser = _FakeCrawler({root: _crawled(200)})
    get_crawler = AsyncMock(return_value=browser)
    with patch.object(crawler, "_get_crawler", get_crawler):
        first = json.loads(await crawler.sitemap([root], depth=1))
    plain = await _map_tool(browser, root)
    styled = await _map_tool(browser, root, format="html", stealth=True)

    # map always runs the shared browser without stealth and returns bare URLs,
    # so format and stealth cannot change its answer.
    get_crawler.assert_awaited_once_with(stealth=False)
    assert browser.calls == [root, root]  # the styled call was served from the cache
    assert plain == first
    assert styled == plain


@pytest.mark.parametrize("case", sorted(_TRANSIENT_ROOTS))
async def test_map_tool_does_not_cache_a_map_whose_link_failed_transiently(
    allow_hosts, tool_cache, case
):
    root = "https://map.example/docs"
    child = f"https://map.example/docs/{case}"
    browser = _FakeCrawler(
        {root: _crawled(200, links=[child]), child: _TRANSIENT_ROOTS[case]}
    )
    first = await _map_tool(browser, root)
    second = await _map_tool(browser, root)

    assert browser.calls == [root, child, root, child]  # the repeat mapped again
    found, failure = first
    assert found == {"url": root, "depth": 0}
    assert failure["url"] == child
    assert failure["error"]
    assert failure["transient"] is True
    assert "depth" not in failure
    assert second == first


@pytest.mark.parametrize(
    ("respect_robots", "listed"), [(False, ["gone", "denied"]), (True, ["gone"])]
)
async def test_map_tool_caches_a_map_whose_link_failed_definitively(
    allow_hosts, tool_cache, monkeypatch, respect_robots, listed
):
    from wet.sources import crawler

    monkeypatch.setattr(crawler.settings, "respect_robots_txt", respect_robots)
    root = "https://map.example/docs"
    links = {
        "gone": "https://map.example/docs/gone",
        "denied": "https://map.example/private",
    }
    browser = _FakeCrawler(
        {
            root: _crawled(200, links=list(links.values())),
            links["gone"]: _crawled(404),
            links["denied"]: _crawled(
                403, success=False, error="Access denied by robots.txt"
            ),
        }
    )
    first = await _map_tool(browser, root)
    second = await _map_tool(browser, root)

    # Unchanged for a linked URL that failed definitively: it stays listed as
    # found, unless RESPECT_ROBOTS_TXT drops a URL that did not load.
    assert browser.calls == [root, *links.values()]  # the repeat hit the cache
    assert first == [
        {"url": root, "depth": 0},
        *({"url": links[name], "depth": 1} for name in listed),
    ]
    assert second == first


async def test_map_reports_linked_urls_that_failed_transiently_without_their_links(
    allow_hosts, monkeypatch
):
    from wet.sources import crawler

    monkeypatch.setattr(crawler.settings, "respect_robots_txt", True)
    root = "https://map.example/docs"
    denied, broken = "https://map.example/private", "https://map.example/broken"
    down, behind = "https://map.example/down", "https://map.example/behind"
    browser = _FakeCrawler(
        {
            root: _crawled(200, links=[denied, broken, down]),
            denied: _crawled(403, success=False, error="Access denied by robots.txt"),
            broken: RuntimeError("Browser has been closed"),
            down: _crawled(502, links=[behind]),
        }
    )
    out = await _map(browser, [root], depth=2)

    # A robots-denied linked URL is still dropped. One whose fetch raised or
    # answered a transient error page is reported, and the links on that
    # error page are not followed.
    assert browser.calls == [root, denied, broken, down]
    assert out == [
        {"url": root, "depth": 0},
        {"url": broken, "error": "Browser has been closed", "transient": True},
        {"url": down, "error": "HTTP 502", "transient": True},
    ]


async def test_map_tool_cache_key_keeps_the_url_order(allow_hosts, tool_cache):
    from structured import payload as tool_payload

    from wet import server
    from wet.sources import crawler

    a, b = "https://site.example/a", "https://site.example/b"
    browser = _FakeCrawler({a: _crawled(200, links=[b]), b: _crawled(200, links=[a])})

    async def map_tool(urls):
        with patch.object(crawler, "_get_crawler", AsyncMock(return_value=browser)):
            result = await server.extract(action="map", urls=urls, depth=1)
        return tool_payload(result)["results"]

    maps = [await map_tool(urls) for urls in ([a, b], [b, a], [a, b], [b, a])]

    # The first root claims the URLs both roots link to, so the order changes
    # the answer and each order has its own cache entry.
    assert (
        maps
        == [
            [{"url": a, "depth": 0}, {"url": b, "depth": 1}],
            [{"url": b, "depth": 0}, {"url": a, "depth": 1}],
        ]
        * 2
    )
    assert browser.calls == [a, b, b, a]  # the last two calls hit their entries


async def test_map_tool_ignores_a_row_cached_under_the_sorted_url_key(
    allow_hosts, tool_cache
):
    from structured import payload as tool_payload

    from wet import server
    from wet.sources import crawler

    a, b = "https://site.example/a", "https://site.example/b"
    browser = _FakeCrawler({a: _crawled(200, links=[b]), b: _crawled(200, links=[a])})
    # An earlier release cached map(urls=[b, a]) under sorted urls [a, b].
    _store_row_keyed_on_sorted_urls(
        tool_cache,
        "map",
        {"urls": [a, b], "depth": 1, "max_pages": 20},
        [{"url": b, "depth": 0}, {"url": a, "depth": 1}],
    )

    with patch.object(crawler, "_get_crawler", AsyncMock(return_value=browser)):
        result = await server.extract(action="map", urls=[a, b], depth=1)

    assert tool_payload(result)["results"] == [
        {"url": a, "depth": 0},
        {"url": b, "depth": 1},
    ]
    assert browser.calls == [a, b]  # mapped again, the old row was not served


async def test_map_root_reached_first_as_a_link_still_reports_its_failure(
    allow_hosts,
):
    first_root, second_root = "https://site.example/a", "https://site.example/b"
    browser = _FakeCrawler(
        {
            first_root: _crawled(200, links=[second_root]),
            second_root: _crawled(503, success=False, error="Blocked: HTTP 503"),
        }
    )
    out = await _map(browser, [first_root, second_root], depth=1)

    assert browser.calls == [first_root, second_root]
    assert out == [
        {"url": first_root, "depth": 0},
        {"url": second_root, "error": "Blocked: HTTP 503", "transient": True},
    ]


# ---------------------------------------------------------------------------
# extract: the tls_spoof and local browser legs report how they failed
# ---------------------------------------------------------------------------


class _FakeCurlSession:
    """Stands in for ``curl_cffi.requests.AsyncSession``: one canned step."""

    def __init__(self, step, calls):
        self.step = step
        self.calls = calls

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return None

    async def get(self, url, **kwargs):
        self.calls.append(url)
        if isinstance(self.step, Exception):
            raise self.step
        return SimpleNamespace(
            status_code=self.step, headers={}, text="tls body", url=url
        )


class _FakeBrowserCrawler:
    """Stands in for ``crawl4ai.AsyncWebCrawler`` inside the headless leg."""

    def __init__(self, status, calls):
        self.status = status
        self.calls = calls

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return None

    async def arun(self, url, config=None):
        self.calls.append(url)
        return SimpleNamespace(markdown="", html="", status_code=self.status)


@pytest.fixture
def chain_agent(monkeypatch, fast_retry, allow_hosts):
    """Build the real wet strategy chain with every leg's transport faked.

    ``basic`` is a ``_sequence`` step for the httpx leg, ``tls`` a status or
    a curl_cffi exception for the tls_spoof leg and ``headless`` the status
    Crawl4AI reports to the native headless leg.
    """
    from wet.sources import crawler

    monkeypatch.delenv("BROWSER_BACKENDS", raising=False)
    monkeypatch.setattr(crawler, "_resolve_identity", lambda: None)
    monkeypatch.setattr(settings, "browser_backends", "native")
    monkeypatch.setattr(settings, "capsolver_api_key", "")
    monkeypatch.setattr(settings, "disable_local_browser", False)
    for leg in ("tls_spoof", "headless"):
        monkeypatch.setattr(
            f"hull_web.scraper.strategies.{leg}.is_safe_url", lambda url: True
        )

    def build(basic, tls, headless):
        handler, basic_calls = _sequence(basic)
        calls = {"basic_http": basic_calls, "tls_spoof": [], "headless": []}
        monkeypatch.setattr(crawler, "_safe_httpx_client", lambda **_: _client(handler))
        monkeypatch.setattr(
            "curl_cffi.requests.AsyncSession",
            lambda **_: _FakeCurlSession(tls, calls["tls_spoof"]),
        )
        monkeypatch.setattr(
            "crawl4ai.AsyncWebCrawler",
            lambda **_: _FakeBrowserCrawler(headless, calls["headless"]),
        )
        return crawler._build_scraping_agent(stealth=False), calls

    return build


def _curl_error(name, message):
    from curl_cffi.requests import exceptions

    return getattr(exceptions, name)(message)


@pytest.mark.parametrize(
    "basic,tls,headless,transient",
    [
        pytest.param(403, 503, None, True, id="tls-503"),
        pytest.param(403, 429, None, True, id="tls-429"),
        pytest.param(403, 522, None, True, id="tls-origin-down"),
        pytest.param(403, "Timeout", None, True, id="tls-timeout"),
        pytest.param(403, "ConnectionError", None, True, id="tls-connection-error"),
        pytest.param(403, "DNSError", None, True, id="tls-dns-error"),
        pytest.param(403, 403, 503, True, id="headless-503"),
        pytest.param(403, 403, 429, True, id="headless-429"),
        pytest.param(503, 503, 301, True, id="headless-redirect-says-nothing"),
        pytest.param(503, 404, None, False, id="tls-404-after-basic-503"),
        pytest.param(503, 503, 404, False, id="headless-404-after-503s"),
        pytest.param(403, "SSLError", None, False, id="tls-ssl-error-says-nothing"),
        pytest.param(503, "SSLError", None, True, id="basic-503-kept-past-ssl-error"),
    ],
)
async def test_extract_tool_classifies_failures_of_every_local_leg(
    chain_agent, tool_cache, basic, tls, headless, transient
):
    if isinstance(tls, str):
        tls = _curl_error(tls, f"curl: {tls}")
    agent, calls = chain_agent(basic, tls, headless)
    url = "https://chain.example/page"
    first = await _extract_tool(agent, url)
    second = await _extract_tool(agent, url)

    assert "error" in first
    assert bool(first.get("transient")) is transient
    assert "retry_after" not in first
    # A transient failure is fetched again; a definitive one is cached.
    assert len(calls["tls_spoof"]) == (2 if transient else 1)
    assert len(calls["headless"]) == (2 if transient else 1)
    if not transient:
        assert second == first


async def test_tls_spoof_report_keeps_the_retry_after_hint_of_basic_http(
    chain_agent, breaker_clock
):
    agent, _ = chain_agent((429, {"Retry-After": "120"}), 429, None)
    url = "https://busy.example/page"
    for _ in range(2):  # threshold 2 opens the circuit
        [result] = await _extract(agent, [url])
        assert result["transient"] is True
    [blocked] = await _extract(agent, [url])

    assert blocked["retry_after"] == 120


def test_scraping_agent_wraps_only_the_legs_that_expose_a_failure_cause(
    monkeypatch,
):
    from wet.sources import crawler
    from wet.sources.resilience import OutcomeReportingStrategy

    legs = {
        name: SimpleNamespace(name=name)
        for name in ("headless", "browserless", "invisible")
    }
    monkeypatch.setattr(crawler, "_resolve_identity", lambda: None)
    monkeypatch.setattr(
        crawler,
        "_build_headless_strategies",
        lambda stealth, identity=None: dict(legs),
    )
    monkeypatch.setattr(settings, "capsolver_api_key", "CAP-placeholder")
    agent = crawler._build_scraping_agent(stealth=True)

    assert list(agent.strategies) == [
        "basic_http",
        "tls_spoof",
        "headless",
        "browserless",
        "invisible",
        "captcha",
    ]
    wrapped = {
        name
        for name, strategy in agent.strategies.items()
        if isinstance(strategy, OutcomeReportingStrategy)
    }
    assert wrapped == {"tls_spoof", "headless", "invisible"}
    assert agent.strategies["headless"].wrapped is legs["headless"]
    assert agent.strategies["invisible"].wrapped is legs["invisible"]
    # A fixed status 200 would overwrite a real signal, so these stay as is.
    assert agent.strategies["browserless"] is legs["browserless"]
    assert isinstance(agent.strategies["basic_http"], BasicHTTPStrategy)


async def test_outcome_reporting_strategy_passes_results_and_attributes_through():
    from wet.sources.resilience import OutcomeReportingStrategy

    result = SimpleNamespace(status_code=200, content="ok")
    inner = SimpleNamespace(name="leg", fetch=AsyncMock(return_value=result))
    strategy = OutcomeReportingStrategy(inner)

    assert strategy.name == "leg"
    with observe_fetches() as outcome:
        assert await strategy.fetch("https://a.example/", {"x": "y"}) is result
    inner.fetch.assert_awaited_with("https://a.example/", {"x": "y"})
    assert outcome.transient is False
    # Outside an observed operation nothing is reported and nothing breaks.
    assert await strategy.fetch("https://a.example/") is result


@pytest.mark.parametrize("status", [None, 0, 302, "200"])
async def test_outcome_reporting_strategy_ignores_a_status_that_is_not_final(
    status,
):
    from wet.sources.resilience import OutcomeReportingStrategy

    result = SimpleNamespace(status_code=status, content="")
    strategy = OutcomeReportingStrategy(
        SimpleNamespace(name="leg", fetch=AsyncMock(return_value=result))
    )
    with observe_fetches() as outcome:
        await strategy.fetch("https://a.example/")
    assert outcome.transient is None


async def test_outcome_reporting_strategy_reraises_errors_it_cannot_classify():
    from wet.sources.resilience import (
        OutcomeReportingStrategy,
        is_transient_curl_error,
    )

    inner = SimpleNamespace(
        name="leg", fetch=AsyncMock(side_effect=ValueError("SSRF blocked"))
    )
    plain = OutcomeReportingStrategy(inner)
    classified = OutcomeReportingStrategy(
        inner, is_transient_error=is_transient_curl_error
    )
    for strategy in (plain, classified):
        with observe_fetches() as outcome, pytest.raises(ValueError):
            await strategy.fetch("https://a.example/")
        assert outcome.transient is None


@pytest.mark.parametrize(
    "name,transient",
    [
        ("Timeout", True),
        ("ReadTimeout", True),
        ("ConnectTimeout", True),
        ("ConnectionError", True),
        ("DNSError", True),
        ("IncompleteRead", True),
        ("SSLError", False),
        ("CertificateVerifyError", False),
        ("ProxyError", False),
        ("ImpersonateError", False),
        ("RequestException", False),
    ],
)
def test_is_transient_curl_error_mirrors_the_httpx_classification(name, transient):
    from wet.sources.resilience import is_transient_curl_error

    assert is_transient_curl_error(_curl_error(name, "boom")) is transient
    assert is_transient_curl_error(httpx.ConnectError("boom")) is False
