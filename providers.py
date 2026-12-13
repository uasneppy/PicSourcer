"""Opt-in reverse-image search providers and their provider-specific evidence."""

import asyncio
import base64
import hashlib
import os
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

import aiohttp

from config import FLUFFLE_USER_AGENT, META_ARTIST_TAGS
from image_search import SearchResult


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


def artist_names(names):
    if not isinstance(names, (tuple, list)):
        return ()
    cleaned = (re.sub(r"_\(artist\)$", "", name.strip()) for name in names if isinstance(name, str))
    return tuple(dict.fromkeys(name for name in cleaned if name and name.casefold() not in META_ARTIST_TAGS))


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
    intervals = {"FuzzySearch": 2, "SauceNAO": 5, "e621 IQDB": 60, "Google": 1, "e621 metadata": 1}

    def __init__(self):
        self.enabled = {
            name.strip().casefold() for name in os.getenv("PICSOURCER_PROVIDERS", "").split(",")
            if name.strip()
        }
        self.next_request = {}
        self.locks = {name: asyncio.Lock() for name in self.intervals}
        self.session = None

    async def close(self):
        if self.session:
            await self.session.close()

    async def json(self, provider, method, url, **kwargs):
        async with self.locks[provider]:
            loop = asyncio.get_running_loop()
            await asyncio.sleep(max(0, self.next_request.get(provider, 0) - loop.time()))
            if self.session is None:
                self.session = aiohttp.ClientSession(
                    trust_env=True, timeout=aiohttp.ClientTimeout(total=35),
                    headers={"User-Agent": FLUFFLE_USER_AGENT},
                )
            try:
                async with self.session.request(method, url, allow_redirects=False, **kwargs) as response:
                    if response.status != 200:
                        retry_after = response.headers.get("Retry-After", "")
                        if response.status == 429 and retry_after.isdecimal():
                            self.next_request[provider] = loop.time() + int(retry_after)
                        raise ProviderError(f"http_{response.status}")
                    return await response.json(content_type=None)
            finally:
                self.next_request[provider] = max(self.next_request.get(provider, 0),
                                                  loop.time() + self.intervals[provider])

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

    async def fuzzy(self, original, image):
        data = await self.json("FuzzySearch", "POST", "https://api-next.fuzzysearch.net/image",
                               headers={"X-Api-Key": self.key("FUZZYSEARCH_API_KEY")},
                               data=self.upload("image", image))
        digest = hashlib.sha256(original).hexdigest()
        results = []
        for row in data["matches"]:
            site = row["site"]
            url = row.get("url")
            if site == "e621":
                url = f"https://e621.net/posts/{int(row['site_id'])}"
            elif site == "FurAffinity":
                url = f"https://www.furaffinity.net/view/{int(row['site_id'])}/"
            elif site == "Twitter":
                continue  # The indexed URL can be a media URL rather than a publication.
            if safe_url(url):
                results.append(Candidate(
                    "FuzzySearch", url, site,
                    "exact" if row.get("sha256") == digest else
                    ("hash_match" if row.get("distance") == 0 else "similar"),
                    artist_names(row.get("artists")), "artist_tags" if site == "e621" else "uploader",
                    original_urls=tuple(url for url in (row.get("site_info") or {}).get("sources") or []
                                        if safe_url(url)), score=row.get("distance"),
                ))
        return results

    async def sauce(self, original, image):
        data = await self.json("SauceNAO", "POST", "https://saucenao.com/search.php",
                               data=self.upload("file", image, output_type="2", numres="16",
                                                api_key=self.key("SAUCENAO_API_KEY")))
        if int(data["header"]["status"]) != 0:
            raise ProviderError("provider_rejected_search")
        results = []
        for row in data.get("results", []):
            metadata = row["data"]
            names = metadata.get("creator") or metadata.get("member_name") or metadata.get("author_name")
            score = float(row["header"]["similarity"])
            for url in metadata.get("ext_urls", []):
                if safe_url(url):
                    results.append(Candidate(
                        "SauceNAO", url, urlsplit(url).hostname,
                        "high_similarity" if score >= 95 else "similar",
                        artist_names([names] if isinstance(names, str) else names),
                        "uploader", score=score,
                    ))
        return results

    async def iqdb(self, original, image):
        data = await self.json("e621 IQDB", "POST", "https://e621.net/iqdb_queries.json",
                               data=self.upload("search[file]", image))
        rows = data["posts"] if isinstance(data, dict) else data
        digest = hashlib.md5(original, usedforsecurity=False).hexdigest()
        results = []
        for row in rows:
            post = row.get("post") or {}
            post_id = row.get("post_id") or post["id"]
            score = float(row.get("score") or 0)
            if (post.get("file") or {}).get("md5") == digest:
                match = "exact"
            else:
                # IQDB scores are percentages. Strong visual matches are review leads only.
                match = "iqdb_review" if score >= 90 else "similar"
            results.append(Candidate(
                "e621 IQDB", f"https://e621.net/posts/{int(post_id)}", "e621",
                match, artist_names((post.get("tags") or {}).get("artist")), "artist_tags",
                score=score,
            ))
        return results

    async def google(self, original, image):
        data = await self.json("Google", "POST", "https://vision.googleapis.com/v1/images:annotate",
                               headers={"X-Goog-Api-Key": self.key("GOOGLE_VISION_API_KEY")},
                               json={"requests": [{"image": {"content": base64.b64encode(image).decode()},
                                                   "features": [{"type": "WEB_DETECTION"}]}]})
        result = data["responses"][0]
        if result.get("error"):
            raise ProviderError("provider_rejected_search")
        matches = result.get("webDetection", {}).get("pagesWithMatchingImages", [])
        return [Candidate("Google", row["url"], urlsplit(row["url"]).hostname,
                          "full_image" if row.get("fullMatchingImages") else "similar")
                for row in matches if safe_url(row.get("url"))]

    async def run(self, name, original, image):
        handlers = {"FuzzySearch": self.fuzzy, "SauceNAO": self.sauce,
                    "e621 IQDB": self.iqdb, "Google": self.google}
        try:
            return SearchResult(name, await handlers[name](original, image))
        except ProviderError as error:
            reason = str(error)
        except asyncio.TimeoutError:
            reason = "timeout"
        except aiohttp.ClientError:
            reason = "network_error"
        except (ValueError, KeyError, TypeError, AttributeError, IndexError):
            reason = "invalid_response"
        return SearchResult(name, [], failure_reason=reason)

    async def e621_post(self, post_id):
        return (await self.json("e621 metadata", "GET",
                                f"https://e621.net/posts/{int(post_id)}.json"))["post"]
