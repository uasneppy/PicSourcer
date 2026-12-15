"""Provider limiter, Retry-After, deadline and run() error-handling tests with a fake aiohttp session."""
import asyncio
import logging
import time
from email.utils import format_datetime
from datetime import datetime, timedelta, timezone

import aiohttp
import pytest

import providers
from image_search import parse_retry_after
from providers import ProviderError, Providers


class FakeResponse:
    def __init__(self, status=200, payload=None, headers=None):
        self.status = status
        self.payload = payload
        self.headers = headers or {}
        self.content_type = "application/json"
        self.content_length = None

    async def json(self, content_type=None):
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    closed = False

    def __init__(self, *responses, delay=0.0):
        self.responses = list(responses)
        self.requests = 0
        self.delay = delay

    def request(self, method, url, **kwargs):
        self.requests += 1
        return self._respond()

    def _respond(self):
        session = self

        class _Context:
            async def __aenter__(self):
                if session.delay:
                    await asyncio.sleep(session.delay)
                return session.responses.pop(0)

            async def __aexit__(self, *exc):
                return False

        return _Context()

    async def close(self):
        self.closed = True


def make(*responses, delay=0.0):
    instance = Providers()
    instance.session = FakeSession(*responses, delay=delay)
    return instance


class Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


@pytest.fixture
def captured():
    handler = Capture()
    logging.getLogger("SourceBot").addHandler(handler)
    yield handler.records
    logging.getLogger("SourceBot").removeHandler(handler)


# ------------------------------------------------------------------ CR-03 fail fast


async def test_far_slot_fails_fast_without_request_or_consuming_slot():
    instance = make(FakeResponse(payload={}))
    loop = asyncio.get_running_loop()
    instance.next_request["e621 IQDB"] = loop.time() + Providers.max_wait("e621 IQDB") + 30
    before = instance.next_request["e621 IQDB"]
    started = time.monotonic()
    with pytest.raises(ProviderError, match="rate_limited"):
        await instance.json("e621 IQDB", "POST", "https://example.invalid/")
    assert time.monotonic() - started < 1
    assert instance.session.requests == 0
    assert instance.next_request["e621 IQDB"] == before


async def test_run_reports_rate_limited():
    instance = make()
    instance.next_request["e621 IQDB"] = asyncio.get_running_loop().time() + 1000
    result = await instance.run("e621 IQDB", b"x", b"y")
    assert result.failure_reason == "rate_limited" and result.candidates == []


async def test_iqdb_waits_for_one_queued_slot_but_others_fail_fast(monkeypatch):
    # WR-03: a single queued IQDB post waits for its slot instead of failing fast with rate_limited.
    monkeypatch.setattr(providers, "MAX_RATE_WAIT", 0.1)
    monkeypatch.setattr(providers, "PROVIDER_MAX_WAIT", {"e621 IQDB": 0.6})
    instance = make()
    loop = asyncio.get_running_loop()
    instance.next_request["e621 IQDB"] = loop.time() + 0.3
    instance.next_request["FuzzySearch"] = loop.time() + 0.3
    assert 0.2 < await instance.reserve("e621 IQDB") <= 0.3
    with pytest.raises(ProviderError, match="rate_limited"):
        await instance.reserve("FuzzySearch")
    # The wait stays bounded: a deeper IQDB queue still fails fast.
    with pytest.raises(ProviderError, match="rate_limited"):
        await instance.reserve("e621 IQDB")
    assert not instance.locks["e621 IQDB"].locked()


def test_iqdb_tolerated_wait_covers_one_interval_and_request():
    interval = Providers.intervals["e621 IQDB"]
    # The next slot is set `interval` after the previous request ENDS (it can last REQUEST_TIMEOUT).
    assert Providers.max_wait("e621 IQDB") >= interval + providers.REQUEST_TIMEOUT
    assert Providers.max_wait("e621 IQDB") < 2 * interval + providers.REQUEST_TIMEOUT
    assert Providers.deadline("e621 IQDB") >= Providers.max_wait("e621 IQDB") + providers.REQUEST_TIMEOUT
    # Other providers keep the short fail-fast bound and the plain deadline.
    assert Providers.max_wait("SauceNAO") == providers.MAX_RATE_WAIT
    assert Providers.deadline("Google") == providers.PROVIDER_DEADLINE


async def test_lock_is_not_held_while_waiting_for_slot(monkeypatch):
    instance = make(FakeResponse(payload=[]), FakeResponse(payload=[]))
    loop = asyncio.get_running_loop()
    instance.next_request["FuzzySearch"] = loop.time() + 0.3
    first = asyncio.create_task(instance.json("FuzzySearch", "POST", "https://example.invalid/"))
    await asyncio.sleep(0.05)
    assert not instance.locks["FuzzySearch"].locked()
    # A second caller reserves its own later slot immediately instead of queueing on the lock.
    second = asyncio.create_task(instance.json("FuzzySearch", "POST", "https://example.invalid/"))
    await asyncio.sleep(0.05)
    assert instance.next_request["FuzzySearch"] >= loop.time() + 0.2 + instance.intervals["FuzzySearch"]
    assert await first == [] and await second == []


async def test_reservations_space_request_starts(monkeypatch):
    monkeypatch.setitem(Providers.intervals, "FuzzySearch", 0.2)
    instance = make(*(FakeResponse(payload=[]) for _ in range(3)))
    starts = []
    original = instance.session.request

    def request(*args, **kwargs):
        starts.append(asyncio.get_running_loop().time())
        return original(*args, **kwargs)

    instance.session.request = request
    await asyncio.gather(*(instance.json("FuzzySearch", "POST", "https://example.invalid/") for _ in range(3)))
    gaps = [later - earlier for earlier, later in zip(starts, starts[1:])]
    assert all(gap >= 0.19 for gap in gaps)


# ------------------------------------------------------------------ CR-03 / WR-04 Retry-After and 429


async def test_429_retry_after_is_capped_and_makes_followers_fail_fast():
    instance = make(FakeResponse(429, headers={"Retry-After": "86400"}), FakeResponse(payload={}))
    loop = asyncio.get_running_loop()
    with pytest.raises(ProviderError, match="http_429"):
        await instance.json("SauceNAO", "POST", "https://example.invalid/")
    remaining = instance.next_request["SauceNAO"] - loop.time()
    assert providers.MAX_RETRY_AFTER - 5 < remaining <= providers.MAX_RETRY_AFTER
    with pytest.raises(ProviderError, match="rate_limited"):
        await instance.json("SauceNAO", "POST", "https://example.invalid/")
    assert instance.session.requests == 1


async def test_429_without_retry_after_backs_off_exponentially():
    instance = make(FakeResponse(429), FakeResponse(429))
    loop = asyncio.get_running_loop()
    with pytest.raises(ProviderError, match="http_429"):
        await instance.json("Google", "POST", "https://example.invalid/")
    first = instance.next_request["Google"] - loop.time()
    assert first == pytest.approx(providers.RATE_LIMIT_BACKOFF, abs=1)
    instance.next_request["Google"] = 0.0  # Pretend the cooldown passed.
    with pytest.raises(ProviderError, match="http_429"):
        await instance.json("Google", "POST", "https://example.invalid/")
    assert instance.next_request["Google"] - loop.time() == pytest.approx(2 * providers.RATE_LIMIT_BACKOFF, abs=1)
    assert instance.consecutive_429["Google"] == 2


async def test_success_resets_429_counter():
    instance = make(FakeResponse(payload={"ok": 1}))
    instance.consecutive_429["Google"] = 3
    assert await instance.json("Google", "POST", "https://example.invalid/") == {"ok": 1}
    assert instance.consecutive_429["Google"] == 0


async def test_503_retry_after_sets_cooldown_and_keeps_http_status():
    instance = make(FakeResponse(503, headers={"Retry-After": "120"}))
    with pytest.raises(ProviderError, match="http_503"):
        await instance.json("FuzzySearch", "POST", "https://example.invalid/")
    assert instance.next_request["FuzzySearch"] - asyncio.get_running_loop().time() > 100


async def test_non_200_keeps_http_status_reason(monkeypatch):
    # A FAKE key: the test must never depend on (or send) a real key from the environment.
    monkeypatch.setenv("GOOGLE_VISION_API_KEY", "test-not-a-real-key")
    instance = make(FakeResponse(502))
    result = await instance.run("Google", b"x", b"y")
    assert result.failure_reason == "http_502"


def test_parse_retry_after_forms():
    now = time.time()
    assert parse_retry_after("120") == 120
    assert parse_retry_after(" 7 ") == 7
    assert parse_retry_after(None) is None
    assert parse_retry_after("soon") is None
    assert parse_retry_after("-5") is None
    later = format_datetime(datetime.fromtimestamp(now, timezone.utc) + timedelta(seconds=90), usegmt=True)
    assert parse_retry_after(later, now=now) == pytest.approx(90, abs=1)
    past = format_datetime(datetime.fromtimestamp(now, timezone.utc) - timedelta(hours=1), usegmt=True)
    assert parse_retry_after(past, now=now) == 0


async def test_saucenao_quota_headers_pause_provider(monkeypatch):
    monkeypatch.setenv("SAUCENAO_API_KEY", "test")
    instance = make(FakeResponse(payload={"header": {"status": 0, "long_remaining": 0, "short_remaining": 3},
                                          "results": []}))
    assert await instance.sauce(b"x", b"y") == []
    remaining = instance.next_request["SauceNAO"] - asyncio.get_running_loop().time()
    assert remaining > providers.SAUCENAO_LONG_LIMIT_COOLDOWN - 5
    result = await instance.run("SauceNAO", b"x", b"y")
    assert result.failure_reason == "rate_limited"

    instance = make(FakeResponse(payload={"header": {"status": 0, "long_remaining": 50, "short_remaining": 0},
                                          "results": []}))
    await instance.sauce(b"x", b"y")
    remaining = instance.next_request["SauceNAO"] - asyncio.get_running_loop().time()
    assert providers.SAUCENAO_SHORT_WINDOW - 2 < remaining <= providers.SAUCENAO_SHORT_WINDOW


def test_saucenao_interval_keeps_four_per_thirty_seconds():
    assert 30 / Providers.intervals["SauceNAO"] < 4


# ------------------------------------------------------------------ CR-03 deadline


async def test_run_deadline_bounds_a_stalled_provider(monkeypatch):
    monkeypatch.setattr(providers, "PROVIDER_DEADLINE", 0.2)
    monkeypatch.setenv("GOOGLE_VISION_API_KEY", "test")
    instance = make(FakeResponse(payload={}), delay=5)
    started = time.monotonic()
    result = await instance.run("Google", b"x", b"y")
    assert result.failure_reason == "timeout"
    assert time.monotonic() - started < 1.5


async def test_e621_post_deadline(monkeypatch):
    monkeypatch.setattr(providers, "PROVIDER_DEADLINE", 0.2)
    instance = make(FakeResponse(payload={}), delay=5)
    with pytest.raises(TimeoutError):
        await instance.e621_post(5)


# ------------------------------------------------------------------ WR-07 run() error handling


async def test_unexpected_exception_is_internal_error_and_logged_without_text(monkeypatch, captured):
    instance = Providers()

    async def broken(original, image):
        raise RuntimeError("Session is closed SECRET-TOKEN")

    monkeypatch.setattr(instance, "google", broken)
    result = await instance.run("Google", b"x", b"y")
    assert result.failure_reason == "internal_error"
    errors = [record for record in captured if record.levelno == logging.ERROR]
    assert errors and "RuntimeError" in errors[-1].getMessage()
    assert "SECRET-TOKEN" not in errors[-1].getMessage()


async def test_memory_error_does_not_escape_run(monkeypatch):
    instance = Providers()

    async def broken(original, image):
        raise MemoryError()

    monkeypatch.setattr(instance, "iqdb", broken)
    assert (await instance.run("e621 IQDB", b"x", b"y")).failure_reason == "internal_error"


async def test_parser_bug_is_invalid_response_logged_at_warning(monkeypatch, captured):
    instance = Providers()

    async def broken(original, image):
        raise OverflowError("cannot convert float infinity to integer")

    monkeypatch.setattr(instance, "fuzzy", broken)
    assert (await instance.run("FuzzySearch", b"x", b"y")).failure_reason == "invalid_response"
    assert any(record.levelno == logging.WARNING and "OverflowError" in record.getMessage()
               for record in captured)


async def test_unknown_provider_is_internal_error():
    assert (await Providers().run("Nope", b"x", b"y")).failure_reason == "internal_error"


async def test_network_and_timeout_reasons_are_unchanged(monkeypatch):
    instance = Providers()

    async def network(original, image):
        raise aiohttp.ClientConnectionError()

    async def timeout(original, image):
        raise asyncio.TimeoutError()

    monkeypatch.setattr(instance, "google", network)
    monkeypatch.setattr(instance, "sauce", timeout)
    assert (await instance.run("Google", b"x", b"y")).failure_reason == "network_error"
    assert (await instance.run("SauceNAO", b"x", b"y")).failure_reason == "timeout"


async def test_invalid_json_reason_is_unchanged():
    instance = make(FakeResponse(payload=ValueError("bad json")))
    with pytest.raises(ProviderError, match="invalid_json"):
        await instance.json("Google", "POST", "https://example.invalid/")


def test_iqdb_without_metadata_logs_startup_warning(monkeypatch, captured):
    monkeypatch.setenv("PICSOURCER_PROVIDERS", "e621 IQDB")
    Providers()
    assert any(record.levelno == logging.WARNING and "e621 metadata" in record.getMessage()
               for record in captured)
