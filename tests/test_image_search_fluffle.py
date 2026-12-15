"""Fluffle client tests: retry policy, Retry-After, lock scope, deadline, dead code, decode limits (no network)."""
import asyncio
import io
import struct
import threading
import time
import zlib

import pytest
from PIL import Image

import image_search
from image_search import ImageSearcher, SearchResult, prepare_image


class FakeResponse:
    def __init__(self, status=200, payload=None, headers=None):
        self.status = status
        self.payload = payload
        self.headers = headers or {}
        self.content_length = None

    async def json(self):
        return self.payload


class FakeSession:
    closed = False

    def __init__(self, *responses, delay=0.0):
        self.responses = list(responses)
        self.requests = 0
        self.delay = delay
        self.active = 0
        self.peak = 0

    def post(self, url, **kwargs):
        self.requests += 1
        session = self

        class _Context:
            async def __aenter__(self):
                session.active += 1
                session.peak = max(session.peak, session.active)
                if session.delay:
                    await asyncio.sleep(session.delay)
                return session.responses.pop(0)

            async def __aexit__(self, *exc):
                session.active -= 1
                return False

        return _Context()

    async def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def fast_policy(monkeypatch):
    monkeypatch.setattr(image_search, "_MIN_SEARCH_INTERVAL", 0.0)
    monkeypatch.setattr(image_search, "_RETRY_BACKOFF", 0.01)


def searcher(*responses, **kwargs):
    instance = ImageSearcher()
    instance._session = FakeSession(*responses, **kwargs)
    return instance


OK = {"results": [{"location": "https://e621.net/posts/1", "platform": "e621", "match": "exact",
                   "score": 0.99, "credits": [{"name": 5}]}]}


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
async def test_retryable_statuses_are_retried(status):
    instance = searcher(FakeResponse(status), FakeResponse(200, OK))
    result = await instance.search(b"", prepared=b"jpeg")
    assert result.failure_reason is None and len(result.candidates) == 1
    assert instance._session.requests == 2


async def test_non_retryable_status_fails_immediately():
    instance = searcher(FakeResponse(400))
    result = await instance.search(b"", prepared=b"jpeg")
    assert result.failure_reason == "http_400" and instance._session.requests == 1


async def test_exhausted_retries_report_last_status():
    instance = searcher(FakeResponse(502), FakeResponse(504), FakeResponse(502))
    result = await instance.search(b"", prepared=b"jpeg")
    assert result.failure_reason == "http_502" and instance._session.requests == 3


async def test_short_retry_after_is_honoured():
    instance = searcher(FakeResponse(429, headers={"Retry-After": "1"}), FakeResponse(200, OK))
    started = time.monotonic()
    result = await instance.search(b"", prepared=b"jpeg")
    assert result.failure_reason is None
    assert time.monotonic() - started >= 0.9


async def test_long_retry_after_stops_and_later_searches_fail_fast():
    instance = searcher(FakeResponse(429, headers={"Retry-After": "3600"}), FakeResponse(200, OK))
    started = time.monotonic()
    first = await instance.search(b"", prepared=b"jpeg")
    assert first.failure_reason == "http_429" and time.monotonic() - started < 1
    remaining = instance._next_request - asyncio.get_running_loop().time()
    assert image_search.MAX_RETRY_AFTER - 5 < remaining <= image_search.MAX_RETRY_AFTER
    second = await instance.search(b"", prepared=b"jpeg")
    assert second.failure_reason == "rate_limited"
    assert instance._session.requests == 1


async def test_locks_are_released_during_backoff(monkeypatch):
    monkeypatch.setattr(image_search, "_RETRY_BACKOFF", 0.3)
    instance = searcher(FakeResponse(503), FakeResponse(200, OK))
    task = asyncio.create_task(instance.search(b"", prepared=b"jpeg"))
    await asyncio.sleep(0.1)
    assert instance._session.requests == 1
    assert not instance._request_lock.locked() and not instance._slot_lock.locked()
    assert (await task).failure_reason is None


async def test_one_request_in_flight_at_a_time():
    instance = searcher(*(FakeResponse(200, OK) for _ in range(4)), delay=0.05)
    results = await asyncio.gather(*(instance.search(b"", prepared=b"jpeg") for _ in range(4)))
    assert all(result.failure_reason is None for result in results)
    assert instance._session.requests == 4 and instance._session.peak == 1


async def test_deadline_bounds_the_whole_search(monkeypatch):
    monkeypatch.setattr(image_search, "FLUFFLE_DEADLINE", 0.2)
    instance = searcher(FakeResponse(200, OK), delay=5)
    started = time.monotonic()
    result = await instance.search(b"", prepared=b"jpeg")
    assert result.failure_reason == "timeout" and time.monotonic() - started < 1.5


async def test_unexpected_exception_is_internal_error():
    instance = ImageSearcher()

    async def broken():
        raise RuntimeError("Session is closed")

    instance._get_session = broken
    assert (await instance.search(b"", prepared=b"jpeg")).failure_reason == "internal_error"


async def test_one_malformed_row_does_not_discard_response():
    instance = searcher(FakeResponse(200, {"results": ["junk", *OK["results"]]}))
    result = await instance.search(b"", prepared=b"jpeg")
    assert result.failure_reason is None and len(result.candidates) == 1


async def test_dead_selection_code_is_gone_and_credit_quirks_are_not_failures():
    # A non-string credit name used to make _extract_credits flag a valid response as failed.
    instance = searcher(FakeResponse(200, OK))
    result = await instance.search(b"", prepared=b"jpeg")
    assert result == SearchResult("Fluffle", OK["results"])
    for name in ("search_image", "_select_best_result", "_extract_credits"):
        assert not hasattr(ImageSearcher, name)
    assert not hasattr(image_search, "BLUESKY_GENERIC_ATTRIBUTION")


# ------------------------------------------------------------------ WR-06 image decoding


def png_header_only(width, height):
    """A PNG whose IHDR declares width x height but whose pixel data is garbage."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", b"not-zlib") + chunk(b"IEND", b"")


def encode(image, fmt, **kwargs):
    out = io.BytesIO()
    image.save(out, format=fmt, **kwargs)
    return out.getvalue()


def test_pixel_cap_rejects_from_header_before_decoding():
    side = int(image_search.MAX_DECODE_PIXELS ** 0.5) + 10
    data = png_header_only(side, side)
    # Garbage pixel data would raise OSError if decoded; DecompressionBombError proves header rejection.
    with pytest.raises(Image.DecompressionBombError):
        prepare_image(data)


def test_decode_limit_is_the_configured_pixel_limit(monkeypatch):
    # WR-05: one limit (config.MAX_IMAGE_PIXELS) for the download check and the decode.
    import config
    assert image_search.MAX_DECODE_PIXELS == config.MAX_IMAGE_PIXELS
    data = encode(Image.new("L", (300, 200)), "PNG")
    monkeypatch.setattr(config, "MAX_IMAGE_PIXELS", 50_000)
    with pytest.raises(Image.DecompressionBombError):
        prepare_image(data)
    monkeypatch.setattr(config, "MAX_IMAGE_PIXELS", 100_000)
    assert prepare_image(data)


async def test_search_reports_image_too_large():
    side = int(image_search.MAX_DECODE_PIXELS ** 0.5) + 10
    result = await ImageSearcher().search(png_header_only(side, side))
    assert result.failure_reason == "image_too_large"


async def test_search_reports_invalid_image():
    assert (await ImageSearcher().search(b"not an image")).failure_reason == "invalid_image"


def test_jpeg_is_downscaled_to_max_dimension():
    data = encode(Image.new("RGB", (4400, 3000), (10, 120, 200)), "JPEG", quality=70)
    with Image.open(io.BytesIO(prepare_image(data))) as out:
        assert out.format == "JPEG" and out.mode == "RGB"
        assert max(out.size) == image_search.FLUFFLE_MAX_DIMENSION
        assert abs(out.size[0] / out.size[1] - 4400 / 3000) < 0.01


def test_alpha_is_flattened_on_white():
    image = Image.new("RGBA", (3000, 100), (255, 0, 0, 0))
    with Image.open(io.BytesIO(prepare_image(encode(image, "PNG")))) as out:
        assert out.mode == "RGB" and max(out.size) == image_search.FLUFFLE_MAX_DIMENSION
        assert all(channel > 245 for channel in out.getpixel((10, 10)))


def test_palette_transparency_is_flattened():
    image = Image.new("P", (50, 50), 0)
    image.putpalette([0, 0, 0] * 256)
    data = encode(image, "PNG", transparency=0)
    with Image.open(io.BytesIO(prepare_image(data))) as out:
        assert out.size == (50, 50) and all(channel > 245 for channel in out.getpixel((5, 5)))


def test_small_rgb_and_grayscale_pass_through_sizes():
    for mode in ("RGB", "L", "CMYK", "1"):
        fmt = "JPEG" if mode in ("RGB", "L", "CMYK") else "PNG"
        with Image.open(io.BytesIO(prepare_image(encode(Image.new(mode, (64, 32)), fmt)))) as out:
            assert out.size == (64, 32) and out.mode == "RGB"


async def test_decode_concurrency_is_bounded(monkeypatch):
    active, peak = 0, 0
    lock = threading.Lock()

    def slow(data):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.05)
        with lock:
            active -= 1
        return b"jpeg"

    monkeypatch.setattr(image_search, "prepare_image", slow)
    instance = ImageSearcher()
    # Mix the async entry point with direct worker-thread calls (attribution.py's current path).
    await asyncio.gather(*(instance.prepare(b"x") for _ in range(6)),
                         *(asyncio.to_thread(instance._prepare_image, b"x") for _ in range(4)))
    assert 1 <= peak <= image_search.DECODE_CONCURRENCY


async def test_memory_error_while_preparing_is_image_too_large(monkeypatch):
    def boom(data):
        raise MemoryError()

    monkeypatch.setattr(image_search, "prepare_image", boom)
    assert (await ImageSearcher().search(b"x")).failure_reason == "image_too_large"
