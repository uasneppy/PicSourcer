import asyncio
import email.utils
import io
import math
import re
import threading
import time
from dataclasses import dataclass
from datetime import timezone

import aiohttp
from PIL import Image

import config
from config import (
    FLUFFLE_API_URL,
    FLUFFLE_USER_AGENT,
    FLUFFLE_INCLUDE_NSFW,
    FLUFFLE_LIMIT,
    FLUFFLE_PLATFORMS,
    FLUFFLE_TIMEOUT,
    FLUFFLE_MAX_DIMENSION,
    MATCH_ORDER,
    MAX_IMAGE_PIXELS,
    PLATFORM_PRIORITY,
    PLATFORM_DISPLAY_NAMES,
)
from logger import error_details, logger


def _normalize_platform(platform: str) -> str:
    """Reduce a platform name to lowercase-alphanumeric for robust matching.

    Fluffle returns camelCase machine names ("furAffinity"); this makes lookups
    tolerant of casing/spacing ("Fur Affinity", "furaffinity", ... all match).
    """
    return re.sub(r"[^a-z0-9]", "", (platform or "").lower())


# ==============================================================================
# Shared rate-limit policy (also imported by providers.py)
# ==============================================================================
# A search whose rate-limit slot (pacing or a server-requested cooldown) is further away than
# MAX_RATE_WAIT seconds fails fast with failure_reason="rate_limited": no request is sent and no
# slot is consumed, so the post goes to the retry queue instead of waiting in memory.
MAX_RATE_WAIT = 20.0
# Upper bound for any server-requested cooldown (Retry-After header) and for 429 backoff.
MAX_RETRY_AFTER = 300.0


def parse_retry_after(value, *, now=None):
    """Return the Retry-After delay in seconds (delta-seconds or HTTP-date), or None."""
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    if value.isascii() and value.isdecimal():
        return float(int(value))
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    delay = when.timestamp() - (time.time() if now is None else now)
    return max(0.0, delay) if math.isfinite(delay) else None


# ==============================================================================
# Fluffle client policy
# ==============================================================================
# Minimum seconds between two Fluffle requests. Fluffle processes one request per
# client at a time, so we serialise and pace calls to stay well within budget.
_MIN_SEARCH_INTERVAL = 2.0
_MAX_ATTEMPTS = 3
# First retry delay when Fluffle gives no Retry-After; doubles per attempt.
_RETRY_BACKOFF = 2.0
# Gateway/origin hiccups (502/504 from Cloudflare) are retried like 429/500/503.
_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
# Hard bound on one Fluffle search() (queueing, pacing, every attempt and backoff). On expiry the
# search returns failure_reason="timeout" so stage 1 can never stall a post past this bound.
FLUFFLE_DEADLINE = 75.0

# ==============================================================================
# Image decoding limits
# ==============================================================================
# Images whose header declares more pixels than this are rejected before any pixel data is
# decoded (failure_reason="image_too_large"). A 370 KB flat PNG can declare 9400x9400 pixels and
# needs > 1 GB to decode; the default 40 MP keeps one RGBA decode at about 160 MB.
# Single source of truth: config.MAX_IMAGE_PIXELS (env PICSOURCER_MAX_IMAGE_PIXELS), the same limit
# the download check (utils.check_image_size) applies. Kept under this name for compatibility.
MAX_DECODE_PIXELS = MAX_IMAGE_PIXELS
# Maximum number of images decoded at the same time (bounds peak memory across concurrent posts).
DECODE_CONCURRENCY = 2
# Thread-level bound so direct `asyncio.to_thread(searcher._prepare_image, ...)` callers are covered too.
_DECODE_SLOTS = threading.BoundedSemaphore(DECODE_CONCURRENCY)

# Rank lookup for match tiers, keyed lowercase, e.g. {"exact": 0, "tossup": 1, ...}
_MATCH_RANK = {name.lower(): i for i, name in enumerate(MATCH_ORDER)}


def fluffle_rank(match: str, platform: str, score: float | None):
    match_rank = _MATCH_RANK.get(match.lower(), len(MATCH_ORDER))
    platform_rank = PLATFORM_PRIORITY.get(_normalize_platform(platform), 99)
    similarity = score if isinstance(score, (int, float)) else 0.0
    return match_rank, platform_rank, -similarity


def fluffle_display_name(platform: str) -> str:
    return PLATFORM_DISPLAY_NAMES.get(_normalize_platform(platform)) or platform or "Source"


@dataclass(frozen=True)
class SearchResult:
    provider: str
    # Raw Fluffle result dicts from ImageSearcher.search(); providers.Candidate objects elsewhere.
    candidates: list
    source: dict | None = None
    failure_reason: str | None = None


class FluffleSearchError(Exception):
    pass


class _RetryableFluffleError(FluffleSearchError):
    def __init__(self, reason, retry_after=None):
        super().__init__(reason)
        self.retry_after = retry_after


def prepare_image(image_data: bytes) -> bytes:
    """Decode once, downscale, flatten alpha and re-encode as JPEG for provider uploads."""
    with Image.open(io.BytesIO(image_data)) as original:
        width, height = original.size
        limit = config.MAX_IMAGE_PIXELS
        if width * height > limit:
            # Rejected from the header alone: no pixel data has been decoded yet.
            raise Image.DecompressionBombError(
                f"Image declares {width * height} pixels, limit is {limit}"
            )
        if original.format == "JPEG":
            # DCT-domain downscale while decoding; never smaller than the target box.
            original.draft("RGB", (FLUFFLE_MAX_DIMENSION, FLUFFLE_MAX_DIMENSION))
        has_alpha = "A" in original.getbands() or "transparency" in original.info
        if "transparency" in original.info or original.mode not in ("RGB", "RGBA", "L", "LA"):
            image = original.convert("RGBA" if has_alpha else "RGB")
        else:
            image = original

        longest = max(image.size)
        if longest > FLUFFLE_MAX_DIMENSION:
            # Resize before flattening so the alpha/RGB copies are made at upload size.
            ratio = FLUFFLE_MAX_DIMENSION / longest
            size = (max(1, int(image.width * ratio)), max(1, int(image.height * ratio)))
            image = image.resize(size, Image.Resampling.LANCZOS, reducing_gap=3.0)

        if image.mode in ("RGBA", "LA"):
            rgba = image.convert("RGBA")
            image = Image.new("RGB", rgba.size, "white")
            image.paste(rgba, mask=rgba.getchannel("A"))
        else:
            image = image.convert("RGB")

        out = io.BytesIO()
        image.save(out, format="JPEG", quality=90, optimize=True)
        return out.getvalue()


class ImageSearcher:
    """Reverse-image searcher backed by the Fluffle API (https://fluffle.xyz).

    ``search()`` returns a ``SearchResult`` holding Fluffle's raw result dicts (turned into
    candidates by ``providers.fluffle_candidates``) or a ``failure_reason``; it never raises for
    network, HTTP or image problems. ``prepare()`` decodes an image in a worker thread.
    """

    def __init__(self):
        self._session: aiohttp.ClientSession | None = None
        # Guards only the pacing reservation; never held across a sleep or a request.
        self._slot_lock = asyncio.Lock()
        # Fluffle allows only one in-flight request per client; held for one request only.
        self._request_lock = asyncio.Lock()
        self._decode_slots = asyncio.Semaphore(DECODE_CONCURRENCY)
        self._next_request = 0.0
        logger.debug("ImageSearcher initialized (Fluffle backend)")

    async def start(self):
        """Create the shared HTTP session. Kept for bot lifecycle compatibility."""
        await self._get_session()
        logger.info("ImageSearcher ready (Fluffle backend)")

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            # Fluffle requires a descriptive, identifiable User-Agent on every call.
            self._session = aiohttp.ClientSession(
                headers={"User-Agent": FLUFFLE_USER_AGENT}, trust_env=True
            )
        return self._session

    async def prepare(self, image_data: bytes) -> bytes:
        """Prepare an upload in a worker thread, with at most DECODE_CONCURRENCY decodes at once."""
        async with self._decode_slots:
            return await asyncio.to_thread(self._prepare_image, image_data)

    async def search(self, image_data: bytes, *, prepared: bytes | None = None) -> SearchResult:
        """Return Fluffle candidates and distinguish failures from genuine misses."""
        if prepared is not None:
            payload = prepared
        else:
            try:
                payload = await self.prepare(image_data)
            except (Image.DecompressionBombError, MemoryError) as error:
                logger.debug("Fluffle image preparation rejected (%s)", error_details(error))
                return SearchResult("Fluffle", [], failure_reason="image_too_large")
            except (OSError, ValueError) as error:
                logger.debug("Fluffle image preparation failed (%s)", error_details(error))
                return SearchResult("Fluffle", [], failure_reason="invalid_image")

        try:
            async with asyncio.timeout(FLUFFLE_DEADLINE):
                results = await self._query_fluffle(payload)
        except FluffleSearchError as error:
            return SearchResult("Fluffle", [], failure_reason=str(error))
        except TimeoutError as error:
            logger.warning("Fluffle search exceeded deadline_seconds=%.0f (%s)",
                           FLUFFLE_DEADLINE, error_details(error))
            return SearchResult("Fluffle", [], failure_reason="timeout")
        except Exception as error:  # noqa: BLE001 - one unexpected bug must not drop the post
            logger.error("Fluffle search failed unexpectedly reason=internal_error (%s)",
                         error_details(error))
            return SearchResult("Fluffle", [], failure_reason="internal_error")

        logger.debug("Fluffle returned %s result(s)", len(results))
        return SearchResult("Fluffle", results)

    # ------------------------------------------------------------------ request

    def _defer(self, seconds: float):
        self._next_request = max(self._next_request, asyncio.get_running_loop().time() + seconds)

    async def _reserve(self) -> float:
        """Reserve the next request slot and return the wait, or fail fast with rate_limited."""
        loop = asyncio.get_running_loop()
        async with self._slot_lock:
            now = loop.time()
            start = max(now, self._next_request)
            wait = start - now
            if wait > MAX_RATE_WAIT:
                logger.debug("Fluffle request skipped reason=rate_limited rate_wait_seconds=%.3f "
                             "max_wait_seconds=%.1f", wait, MAX_RATE_WAIT)
                raise FluffleSearchError("rate_limited")
            self._next_request = start + _MIN_SEARCH_INTERVAL
        return wait

    async def _query_fluffle(self, image_data: bytes) -> list[dict]:
        """POST the image to Fluffle, retrying briefly on 429 / 5xx / network failures."""
        backoff = _RETRY_BACKOFF
        failure_reason = "network_error"
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            try:
                return await self._post_once(image_data, attempt)
            except _RetryableFluffleError as error:
                failure_reason, retry_after = str(error), error.retry_after
            logger.warning(
                "Fluffle search failed (%s), attempt %s/%s",
                failure_reason, attempt, _MAX_ATTEMPTS,
            )
            if attempt == _MAX_ATTEMPTS:
                break
            delay = backoff if retry_after is None else retry_after
            if delay > MAX_RATE_WAIT:
                # The server asked for a longer pause than a post may wait; the cooldown is
                # recorded, later searches fail fast, and this one reports the HTTP status.
                break
            await asyncio.sleep(delay)  # No lock is held while backing off.
            backoff *= 2
        raise FluffleSearchError(failure_reason)

    async def _post_once(self, image_data: bytes, attempt: int) -> list[dict]:
        wait = await self._reserve()
        loop = asyncio.get_running_loop()
        queued = loop.time()
        if wait:
            await asyncio.sleep(wait)
        async with self._request_lock:
            started = loop.time()
            logger.debug("Fluffle request queued attempt=%s rate_wait_seconds=%.3f queue_seconds=%.3f",
                         attempt, wait, started - queued)
            try:
                form = aiohttp.FormData()
                form.add_field("file", image_data, filename="image.jpg", content_type="image/jpeg")
                form.add_field("includeNsfw", "true" if FLUFFLE_INCLUDE_NSFW else "false")
                form.add_field("limit", str(FLUFFLE_LIMIT))
                # Repeated fields bind to Fluffle's string[] `platforms`. Omitting
                # them (empty list) searches every supported platform.
                for platform in FLUFFLE_PLATFORMS:
                    form.add_field("platforms", platform)

                session = await self._get_session()
                timeout = aiohttp.ClientTimeout(total=FLUFFLE_TIMEOUT)
                async with session.post(FLUFFLE_API_URL, data=form, timeout=timeout) as resp:
                    retry_after = parse_retry_after(resp.headers.get("Retry-After"))
                    if retry_after is not None:
                        retry_after = min(retry_after, MAX_RETRY_AFTER)
                    logger.debug("Fluffle HTTP response attempt=%s status=%s headers_seconds=%.3f "
                                 "content_length=%s retry_after_seconds=%s", attempt, resp.status,
                                 loop.time() - started, resp.content_length, retry_after)
                    if resp.status == 200:
                        return await self._read_results(resp)
                    failure_reason = f"http_{resp.status}"
                    if retry_after is not None and resp.status in (429, 503):
                        self._defer(retry_after)
                    if resp.status in _RETRY_STATUSES:
                        raise _RetryableFluffleError(failure_reason, retry_after)
                    raise FluffleSearchError(failure_reason)
            except asyncio.TimeoutError as error:
                logger.debug("Fluffle request timed out (%s)", error_details(error))
                raise _RetryableFluffleError("timeout") from error
            except aiohttp.ClientError as error:
                logger.debug("Fluffle network request failed (%s)", error_details(error))
                raise _RetryableFluffleError("network_error") from error
            finally:
                self._defer(_MIN_SEARCH_INTERVAL)

    @staticmethod
    async def _read_results(resp) -> list[dict]:
        try:
            response = await resp.json()
        except (aiohttp.ContentTypeError, ValueError) as error:
            logger.debug("Fluffle response decoding failed (%s)", error_details(error))
            raise FluffleSearchError("invalid_json") from error
        results = response.get("results") if isinstance(response, dict) else None
        if not isinstance(results, list):
            raise FluffleSearchError("missing_or_invalid_results_array")
        rows = [result for result in results if isinstance(result, dict)]
        if len(rows) != len(results):
            # One malformed row must not discard the rest of the response.
            logger.debug("Fluffle skipped malformed rows=%s", len(results) - len(rows))
        return rows

    # ---------------------------------------------------------- image prep/util

    def _prepare_image(self, image_data: bytes) -> bytes:
        """Downscale / re-encode so the upload respects Fluffle's size limits (blocking)."""
        with _DECODE_SLOTS:
            return prepare_image(image_data)

    async def cleanup(self):
        """Close the shared HTTP session."""
        if self._session and not self._session.closed:
            await self._session.close()
        logger.info("ImageSearcher cleaned up")
