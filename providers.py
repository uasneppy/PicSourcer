"""Opt-in reverse-image search providers and their provider-specific evidence."""

import asyncio
import base64
import hashlib
import math
import os
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

import aiohttp

from config import FLUFFLE_USER_AGENT, META_ARTIST_TAGS
from image_search import MAX_RATE_WAIT, MAX_RETRY_AFTER, SearchResult, parse_retry_after
from logger import error_details, logger

# ==============================================================================
# Rate limiting and deadlines
# ==============================================================================
# MAX_RATE_WAIT (20 s) and MAX_RETRY_AFTER (300 s) come from image_search.py and are shared with the
# Fluffle client: a call whose rate-limit slot is more than MAX_RATE_WAIT away fails fast with
# failure_reason="rate_limited" (no request sent, no slot consumed).
# First cooldown after an HTTP 429 without Retry-After; doubles per consecutive 429 (capped).
RATE_LIMIT_BACKOFF = 30.0
# HTTP timeout for one provider request.
REQUEST_TIMEOUT = 35
# Hard bound on one provider call (rate wait + request + parsing). MAX_RATE_WAIT + REQUEST_TIMEOUT
# stay below it, so it is a backstop; on expiry the call fails with failure_reason="timeout".
# A provider with a longer tolerated wait (PROVIDER_MAX_WAIT) gets the extra wait added on top.
PROVIDER_DEADLINE = 60.0
# Providers whose slot is worth waiting for longer than MAX_RATE_WAIT. e621 IQDB allows one search
# per 60 s; failing fast after 20 s made every second post in a burst fail with rate_limited. One
# queued post now waits for its slot (interval + the previous request's duration); a deeper queue
# still fails fast. The wait is bounded and no lock is held while waiting.
PROVIDER_MAX_WAIT = {"e621 IQDB": 100.0}
# SauceNAO quotas: pause after the response reports the 30 s window or the daily quota as used up.
SAUCENAO_SHORT_WINDOW = 30.0
SAUCENAO_LONG_LIMIT_COOLDOWN = 3600.0
# Similarity floor used when SauceNAO's header carries no minimum_similarity.
SAUCENAO_DEFAULT_MIN_SIMILARITY = 50.0

_E621_POST_URL = re.compile(r"https?://(?:www\.)?(?:e621|e926)\.net/(?:posts|post/show)/(\d+)(?:[/?#].*)?",
                            re.IGNORECASE)
_FA_POST_URL = re.compile(r"https?://(?:www\.)?furaffinity\.net/(?:view|full)/(\d+)(?:[/?#].*)?",
                          re.IGNORECASE)


@dataclass(frozen=True)
class Candidate:
    provider: str
    url: str
    platform: str
    match: str
    artists: tuple[str, ...] = ()
    evidence: str = "unknown"
    original_urls: tuple[str, ...] = ()
    score: float | None = None


def safe_url(url):
    try:
        parsed = urlsplit(url)
        return bool(parsed.scheme == "https" and parsed.hostname and not parsed.username
                    and not parsed.password and not re.search(r"[\s()<>\\]", url))
    except (TypeError, ValueError, AttributeError):
        return False


def canonical_post_url(url):
    """Return ``(url, platform)``; e621/e926 and FA post links become one canonical form."""
    if isinstance(url, str):
        if (match := _E621_POST_URL.fullmatch(url.strip())) and int(match[1]) > 0:
            return f"https://e621.net/posts/{int(match[1])}", "e621"
        if (match := _FA_POST_URL.fullmatch(url.strip())) and int(match[1]) > 0:
            return f"https://www.furaffinity.net/view/{int(match[1])}/", "FurAffinity"
    return url, None


def _tag_key(name):
    return re.sub(r"[\s_]+", "_", name.strip().casefold())


def artist_names(names):
    if not isinstance(names, (tuple, list)):
        return ()
    # Read META_ARTIST_TAGS on every call and compare case/space-insensitively.
    meta = {_tag_key(tag) for tag in META_ARTIST_TAGS if isinstance(tag, str)}
    cleaned = (re.sub(r"_\(artist\)$", "", name.strip()) for name in names if isinstance(name, str))
    return tuple(dict.fromkeys(name for name in cleaned if name and _tag_key(name) not in meta))


def _post_id(value):
    """Return a positive integer post id, or None for anything else (bool, inf, 12.5, "x")."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str) and value.strip().isascii() and value.strip().isdecimal():
        value = int(value.strip())
    elif isinstance(value, float) and value.is_integer():
        value = int(value)
    return value if isinstance(value, int) and value > 0 else None


def _finite_float(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _count(value):
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def fluffle_candidates(result):
    candidates = []
    for item in result.candidates:
        if not isinstance(item, dict) or not safe_url(item.get("location")):
            continue
        credits = item.get("credits")
        if credits is not None and not isinstance(credits, list):
            continue
        platform = item.get("platform") or "Source"
        if not isinstance(platform, str):
            continue
        artists = artist_names([credit.get("name") for credit in credits or []
                                if isinstance(credit, dict)])
        candidates.append(Candidate("Fluffle", item["location"], platform,
                                    str(item.get("match", "")).lower(), artists,
                                    "artist_tags" if platform == "e621" else "uploader",
                                    score=item.get("score")))
    return candidates


class ProviderError(Exception):
    pass


class Providers:
    # Minimum seconds between request starts. SauceNAO's free short limit is 4 searches / 30 s,
    # and 8 s spacing keeps any 30 s window at 4 or fewer.
    intervals = {"FuzzySearch": 2, "SauceNAO": 8, "e621 IQDB": 60, "Google": 1, "e621 metadata": 1}

    def __init__(self):
        self.enabled = {
            name.strip().casefold() for name in os.getenv("PICSOURCER_PROVIDERS", "").split(",")
            if name.strip()
        }
        self.next_request = {}
        self.consecutive_429 = {}
        # Guard only the slot reservation; never held across a sleep or a request.
        self.locks = {name: asyncio.Lock() for name in self.intervals}
        self.session = None
        if "e621 iqdb" in self.enabled and "e621 metadata" not in self.enabled:
            logger.warning("e621 IQDB is enabled without e621 metadata: IQDB matches carry no artist "
                           "names and can never be credited automatically")

    async def close(self):
        if self.session:
            await self.session.close()

    def defer(self, provider, seconds):
        """Push the provider's next allowed request start to at least ``seconds`` from now."""
        now = asyncio.get_running_loop().time()
        self.next_request[provider] = max(self.next_request.get(provider, 0.0), now + seconds)

    @staticmethod
    def max_wait(provider):
        """Longest wait for a rate-limit slot before failing fast with rate_limited."""
        return max(MAX_RATE_WAIT, PROVIDER_MAX_WAIT.get(provider, MAX_RATE_WAIT))

    @classmethod
    def deadline(cls, provider):
        """Hard bound on one call to provider: PROVIDER_DEADLINE plus any extra tolerated wait."""
        return PROVIDER_DEADLINE + cls.max_wait(provider) - MAX_RATE_WAIT

    async def reserve(self, provider):
        """Reserve the next request slot and return the wait, or raise rate_limited (fail fast)."""
        loop = asyncio.get_running_loop()
        limit = self.max_wait(provider)
        async with self.locks[provider]:
            now = loop.time()
            start = max(now, self.next_request.get(provider, 0.0))
            wait = start - now
            if wait > limit:
                logger.info("%s request skipped reason=rate_limited rate_wait_seconds=%.3f "
                            "max_wait_seconds=%.1f", provider, wait, limit)
                raise ProviderError("rate_limited")
            self.next_request[provider] = start + self.intervals[provider]
        return wait

    def rate_limited(self, provider, retry_seconds):
        count = self.consecutive_429.get(provider, 0) + 1
        self.consecutive_429[provider] = count
        if retry_seconds is None:
            delay = min(MAX_RETRY_AFTER, max(RATE_LIMIT_BACKOFF, self.intervals[provider]) * 2 ** (count - 1))
        else:
            delay = min(retry_seconds, MAX_RETRY_AFTER)
        self.defer(provider, delay)
        logger.warning("%s rate limited (HTTP 429, retry_after_seconds=%s cooldown_seconds=%.0f "
                       "consecutive=%s)", provider, retry_seconds, delay, count)

    async def json(self, provider, method, url, **kwargs):
        loop = asyncio.get_running_loop()
        queued = loop.time()
        wait = await self.reserve(provider)
        logger.debug("%s request queued method=%s rate_wait_seconds=%.3f", provider, method, wait)
        if wait > 0:
            await asyncio.sleep(wait)
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession(
                trust_env=True, timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
                headers={"User-Agent": FLUFFLE_USER_AGENT},
            )
        started = loop.time()
        try:
            async with self.session.request(method, url, allow_redirects=False, **kwargs) as response:
                retry_seconds = parse_retry_after(response.headers.get("Retry-After"))
                logger.debug(
                    "%s HTTP response status=%s headers_seconds=%.3f "
                    "json_content_type=%s content_length=%s retry_after_seconds=%s",
                    provider, response.status, loop.time() - started,
                    response.content_type == "application/json", response.content_length, retry_seconds,
                )
                if response.status != 200:
                    if response.status == 429:
                        self.rate_limited(provider, retry_seconds)
                    elif response.status == 503 and retry_seconds is not None:
                        self.defer(provider, min(retry_seconds, MAX_RETRY_AFTER))
                    raise ProviderError(f"http_{response.status}")
                self.consecutive_429[provider] = 0
                try:
                    return await response.json(content_type=None)
                except (ValueError, LookupError) as error:
                    logger.debug("%s response decoding failed (%s)", provider, error_details(error))
                    raise ProviderError("invalid_json") from error
        finally:
            logger.debug("%s request finished request_seconds=%.3f total_wait_and_request_seconds=%.3f",
                         provider, loop.time() - started, loop.time() - queued)
            # Keep at least one interval between the end of this request and the next start.
            self.defer(provider, self.intervals[provider])

    @staticmethod
    def upload(field, image, **fields):
        form = aiohttp.FormData()
        form.add_field(field, image, filename="image.jpg", content_type="image/jpeg")
        for key, value in fields.items():
            form.add_field(key, value)
        return form

    @staticmethod
    def key(name):
        value = os.getenv(name)
        if not value:
            raise ProviderError(f"missing_{name.lower()}")
        return value

    @staticmethod
    def finish_rows(provider, total, skipped):
        if skipped:
            logger.debug("%s skipped malformed rows=%s of=%s", provider, skipped, total)
        if total and skipped == total:
            raise ProviderError("invalid_response")

    async def fuzzy(self, original, image):
        data = await self.json("FuzzySearch", "POST", "https://api-next.fuzzysearch.net/image",
                               headers={"X-Api-Key": self.key("FUZZYSEARCH_API_KEY")},
                               data=self.upload("image", image))
        digest = hashlib.sha256(original).hexdigest()
        results = []
        matches = data.get("matches") if isinstance(data, dict) else data
        if not isinstance(matches, list):
            logger.debug("FuzzySearch expected a result array, received type=%s",
                         type(data).__name__)
            raise ProviderError("missing_or_invalid_matches_array")
        logger.debug("FuzzySearch response matches=%s", len(matches))
        skipped = 0
        for row in matches:
            if not isinstance(row, dict) or not isinstance(row.get("site"), str):
                skipped += 1
                continue
            site = row["site"]
            url = row.get("url")
            if site in {"e621", "FurAffinity"}:
                site_id = _post_id(row.get("site_id"))
                if site_id is None:
                    skipped += 1
                    continue
                if site == "e621":
                    url = f"https://e621.net/posts/{site_id}"
                else:
                    url = f"https://www.furaffinity.net/view/{site_id}/"
            elif site == "Twitter":
                continue  # The indexed URL can be a media URL rather than a publication.
            url, _ = canonical_post_url(url)
            if not safe_url(url):
                continue
            site_info = row.get("site_info")
            sources = site_info.get("sources") if isinstance(site_info, dict) else None
            if not isinstance(sources, list):
                sources = []
            original_urls = tuple(dict.fromkeys(
                link for link in (canonical_post_url(source)[0] for source in sources) if safe_url(link)
            ))
            distance = row.get("distance")
            if (isinstance(distance, bool) or not isinstance(distance, (int, float))
                    or not math.isfinite(distance)):
                distance = None
            sha256 = row.get("sha256")
            results.append(Candidate(
                "FuzzySearch", url, site,
                "exact" if isinstance(sha256, str) and sha256.casefold() == digest else
                ("hash_match" if distance == 0 else "similar"),
                artist_names(row.get("artists")), "artist_tags" if site == "e621" else "uploader",
                original_urls=original_urls, score=distance,
            ))
        self.finish_rows("FuzzySearch", len(matches), skipped)
        return results

    def saucenao_quota(self, header):
        long_remaining = _count(header.get("long_remaining"))
        short_remaining = _count(header.get("short_remaining"))
        if long_remaining is not None and long_remaining <= 0:
            self.defer("SauceNAO", SAUCENAO_LONG_LIMIT_COOLDOWN)
            logger.warning("SauceNAO daily quota exhausted; pausing cooldown_seconds=%.0f",
                           SAUCENAO_LONG_LIMIT_COOLDOWN)
        elif short_remaining is not None and short_remaining <= 0:
            self.defer("SauceNAO", SAUCENAO_SHORT_WINDOW)
            logger.debug("SauceNAO short quota exhausted; pausing cooldown_seconds=%.0f",
                         SAUCENAO_SHORT_WINDOW)

    async def sauce(self, original, image):
        data = await self.json("SauceNAO", "POST", "https://saucenao.com/search.php",
                               data=self.upload("file", image, output_type="2", numres="16",
                                                api_key=self.key("SAUCENAO_API_KEY")))
        header = data.get("header") if isinstance(data, dict) else None
        status = _count(header.get("status")) if isinstance(header, dict) else None
        if status is None:
            raise ProviderError("invalid_response")
        self.saucenao_quota(header)
        if status < 0:
            # Negative status: client-side problem (bad key, bad image, quota) for the whole search.
            raise ProviderError("provider_rejected_search")
        rows = data.get("results")
        if rows is None:
            rows = []
        if not isinstance(rows, list):
            raise ProviderError("missing_or_invalid_results_array")
        if status > 0:
            # Positive status: some index shards failed server-side; the remaining rows are usable.
            logger.debug("SauceNAO partial results status=%s rows=%s", status, len(rows))
            if not rows:
                raise ProviderError("provider_rejected_search")
        floor = _finite_float(header.get("minimum_similarity"))
        if floor is None:
            floor = SAUCENAO_DEFAULT_MIN_SIMILARITY
        results, skipped, below_floor = [], 0, 0
        for row in rows:
            metadata = row.get("data") if isinstance(row, dict) else None
            row_header = row.get("header") if isinstance(row, dict) else None
            score = _finite_float(row_header.get("similarity")) if isinstance(row_header, dict) else None
            if not isinstance(metadata, dict) or score is None:
                skipped += 1
                continue
            if score < floor:
                below_floor += 1
                continue
            names = metadata.get("creator") or metadata.get("member_name") or metadata.get("author_name")
            artists = artist_names([names] if isinstance(names, str) else names)
            urls = metadata.get("ext_urls") if isinstance(metadata.get("ext_urls"), list) else []
            if (e621_id := _post_id(metadata.get("e621_id"))) is not None:
                urls = [f"https://e621.net/posts/{e621_id}", *urls]
            seen = set()
            for url in urls:
                url, platform = canonical_post_url(url)
                if not safe_url(url) or url in seen:
                    continue
                seen.add(url)
                results.append(Candidate(
                    "SauceNAO", url, platform or urlsplit(url).hostname,
                    "high_similarity" if score >= 95 else "similar",
                    artists, "uploader", score=score,
                ))
        if below_floor:
            logger.debug("SauceNAO dropped rows below minimum_similarity=%.2f rows=%s", floor, below_floor)
        self.finish_rows("SauceNAO", len(rows), skipped)
        return results

    async def iqdb(self, original, image):
        data = await self.json("e621 IQDB", "POST", "https://e621.net/iqdb_queries.json",
                               data=self.upload("search[file]", image))
        if isinstance(data, dict):
            # Error envelope ({"success": false, "reason": ...}) or a legacy {"posts": [...]} wrapper.
            if data.get("success") is False:
                raise ProviderError("provider_rejected_search")
            data = data.get("posts")
        if not isinstance(data, list):
            raise ProviderError("missing_or_invalid_results_array")
        digest = hashlib.md5(original, usedforsecurity=False).hexdigest()
        results, skipped = [], 0
        for row in data:
            # Live v2 shape: {"hash", "post_id", "score", "post"}; post.tags is a FLAT list and the
            # md5 is at post.files.meta.md5 (legacy post.file.md5 is still accepted).
            if not isinstance(row, dict):
                skipped += 1
                continue
            post = row.get("post") if isinstance(row.get("post"), dict) else {}
            post_id = _post_id(row.get("post_id")) or _post_id(post.get("id"))
            score = _finite_float(row.get("score") or 0)
            if post_id is None or score is None:
                skipped += 1
                continue
            flags = post.get("flags")
            if isinstance(flags, dict) and flags.get("deleted"):
                continue  # Never link a deleted / taken-down post.
            files = post.get("files") if isinstance(post.get("files"), dict) else {}
            meta = files.get("meta") if isinstance(files.get("meta"), dict) else {}
            legacy = post.get("file") if isinstance(post.get("file"), dict) else {}
            md5 = meta.get("md5") or legacy.get("md5")
            if isinstance(md5, str) and md5.casefold() == digest:
                match = "exact"
            else:
                # IQDB scores are percentages. Strong visual matches are review leads only.
                match = "iqdb_review" if score >= 90 else "similar"
            # IQDB carries no tag categories, so no artist is claimed here. Like Fluffle's e621
            # candidates, an exact match is enriched from live e621 artist tags (e621 metadata);
            # without that enrichment the empty artist set keeps it from being credited.
            results.append(Candidate(
                "e621 IQDB", f"https://e621.net/posts/{post_id}", "e621",
                match, (), "artist_tags", score=score,
            ))
        self.finish_rows("e621 IQDB", len(data), skipped)
        return results

    async def google(self, original, image):
        data = await self.json("Google", "POST", "https://vision.googleapis.com/v1/images:annotate",
                               headers={"X-Goog-Api-Key": self.key("GOOGLE_VISION_API_KEY")},
                               json={"requests": [{"image": {"content": base64.b64encode(image).decode()},
                                                   "features": [{"type": "WEB_DETECTION"}]}]})
        responses = data.get("responses") if isinstance(data, dict) else None
        if not isinstance(responses, list) or not responses or not isinstance(responses[0], dict):
            raise ProviderError("invalid_response")
        result = responses[0]
        if result.get("error"):
            raise ProviderError("provider_rejected_search")
        detection = result.get("webDetection") or {}
        matches = detection.get("pagesWithMatchingImages") if isinstance(detection, dict) else None
        if matches is None and isinstance(detection, dict):
            matches = []
        if not isinstance(matches, list):
            raise ProviderError("invalid_response")
        results, skipped, seen = [], 0, set()
        for row in matches:
            if not isinstance(row, dict):
                skipped += 1
                continue
            url, _ = canonical_post_url(row.get("url"))
            if not safe_url(url) or url in seen:
                continue
            seen.add(url)
            results.append(Candidate("Google", url, urlsplit(url).hostname,
                                     "full_image" if row.get("fullMatchingImages") else "similar"))
        self.finish_rows("Google", len(matches), skipped)
        return results

    async def run(self, name, original, image):
        handler = {"FuzzySearch": self.fuzzy, "SauceNAO": self.sauce,
                   "e621 IQDB": self.iqdb, "Google": self.google}.get(name)
        if handler is None:
            logger.error("Unknown provider requested reason=internal_error")
            return SearchResult(name, [], failure_reason="internal_error")
        try:
            async with asyncio.timeout(self.deadline(name)):
                return SearchResult(name, await handler(original, image))
        except ProviderError as error:
            reason = str(error)
        except asyncio.TimeoutError as error:
            logger.debug("%s request timed out (%s)", name, error_details(error))
            reason = "timeout"
        except aiohttp.ClientError as error:
            logger.debug("%s network request failed (%s)", name, error_details(error))
            reason = "network_error"
        except (ValueError, KeyError, TypeError, AttributeError, IndexError, OverflowError) as error:
            # Row-level problems are skipped by the parsers; reaching this is a parser bug.
            logger.warning("%s response parsing failed reason=invalid_response (%s)",
                           name, error_details(error))
            reason = "invalid_response"
        except Exception as error:  # noqa: BLE001 - one provider bug must not abort the whole search
            logger.error("%s provider failed unexpectedly reason=internal_error (%s)",
                         name, error_details(error))
            reason = "internal_error"
        return SearchResult(name, [], failure_reason=reason)

    async def e621_post(self, post_id):
        async with asyncio.timeout(self.deadline("e621 metadata")):
            data = await self.json("e621 metadata", "GET",
                                   f"https://e621.net/posts/{int(post_id)}.json",
                                   params={"mode": "extended"})
        post = data.get("post", data) if isinstance(data, dict) else None
        if not isinstance(post, dict) or not isinstance(post.get("tags"), dict):
            raise ProviderError("invalid_post_metadata")
        return post
