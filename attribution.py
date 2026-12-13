"""Search orchestration, conservative attribution, and persistent evidence."""

import asyncio
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import time
from collections import Counter
from dataclasses import asdict, dataclass, replace
from urllib.parse import urlsplit

import aiohttp
from PIL import Image

from config import ACCEPTED_MATCHES, DATA_DIR
from image_search import ImageSearcher, SearchResult, fluffle_display_name, fluffle_rank
from logger import error_details, logger
from providers import Candidate, ProviderError, Providers, artist_names, fluffle_candidates, safe_url

FALLBACKS = ("FuzzySearch", "SauceNAO", "e621 IQDB", "Google")
SEARCH_STAGES = (("Fluffle",), FALLBACKS[:2], FALLBACKS[2:3], FALLBACKS[3:])
RETRY_DELAYS = (86400, 7 * 86400)


def canonical_url(url):
    parsed = urlsplit(url)
    return parsed.hostname.removeprefix("www.") + parsed.path.rstrip("/")


def identity(name):
    return re.sub(r"[\s_]+", " ", name.strip().casefold())


def perceptual_hash(image):
    with Image.open(io.BytesIO(image)) as original:
        pixels = list(original.convert("L").resize((9, 8), Image.Resampling.LANCZOS).getdata())
    return f"{int(''.join(str(int(pixels[i] > pixels[i + 1])) for i in range(72) if i % 9 != 8), 2):016x}"


def source_dict(candidate):
    return {"source_url": candidate.url, "source_name": candidate.platform,
            "author_nickname": ", ".join(candidate.artists)}


class AttributionStore:
    def __init__(self, *, read_only=False):
        path = DATA_DIR / "attribution.sqlite3"
        if read_only:
            self.db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        else:
            self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        if read_only:
            return
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS verified (
                digest TEXT PRIMARY KEY, perceptual TEXT NOT NULL, candidate TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS telegram_files (
                file_id TEXT PRIMARY KEY, digest TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS artists (
                name TEXT NOT NULL, alias TEXT NOT NULL, account TEXT NOT NULL,
                PRIMARY KEY (name, alias, account)
            );
            CREATE TABLE IF NOT EXISTS post_images (
                post_id TEXT PRIMARY KEY, file_id TEXT NOT NULL, unique_id TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS jobs (
                post_id TEXT PRIMARY KEY, file_id TEXT NOT NULL, unique_id TEXT NOT NULL,
                created REAL NOT NULL, due REAL, attempt INTEGER NOT NULL DEFAULT 0,
                evidence TEXT
            );
        """)

    def known(self, *, unique_id=None, digest=None):
        if unique_id:
            row = self.db.execute("""
                SELECT candidate FROM telegram_files JOIN verified USING (digest)
                WHERE file_id = ?
            """, (unique_id,)).fetchone()
        else:
            row = self.db.execute("SELECT candidate FROM verified WHERE digest = ?", (digest,)).fetchone()
        return Candidate(**json.loads(row["candidate"])) if row else None

    def remember(self, digest, fingerprint, candidate, unique_id):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO verified VALUES (?, ?, ?)",
                            (digest, fingerprint, json.dumps(asdict(candidate))))
            if unique_id:
                self.db.execute("INSERT OR REPLACE INTO telegram_files VALUES (?, ?)", (unique_id, digest))

    def record_post(self, post_id, file_id, unique_id):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO post_images VALUES (?, ?, ?)",
                            (post_id, file_id, unique_id))

    def refresh_post_image(self, post_id, attachment):
        with self.db:
            if attachment is None:
                self.db.execute("DELETE FROM post_images WHERE post_id = ?", (post_id,))
            else:
                self.db.execute("UPDATE post_images SET file_id=?, unique_id=? WHERE post_id=?",
                                (attachment.file_id, attachment.file_unique_id, post_id))

    def clear_channel_posts(self, channel_id):
        with self.db:
            self.db.execute("DELETE FROM jobs WHERE substr(post_id, 1, instr(post_id, ':') - 1) = ?",
                            (channel_id,))
            self.db.execute("DELETE FROM post_images WHERE substr(post_id, 1, instr(post_id, ':') - 1) = ?",
                            (channel_id,))

    def post_image(self, post_id):
        return self.db.execute("SELECT * FROM post_images WHERE post_id = ?", (post_id,)).fetchone()

    def register_artist(self, name, alias, account):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO artists VALUES (?, ?, ?)", (name, alias, account))

    def aliases(self, name):
        normalized = identity(name)
        return {identity(row["name"]) for row in self.db.execute("SELECT name, alias FROM artists")
                if normalized in (identity(row["name"]), identity(row["alias"]))} or {normalized}

    def verified_original(self, url, artists):
        if not safe_url(url):
            return False
        address = canonical_url(url)
        for row in self.db.execute("SELECT name, alias, account FROM artists"):
            account_owners = self.aliases(row["name"])
            if len(account_owners) != 1 or not any(self.aliases(name) == account_owners for name in artists):
                continue
            account = canonical_url(row["account"])
            if address == account:
                continue
            host, _, path = account.partition("/")
            target_host, _, target_path = address.partition("/")
            if host != target_host:
                continue
            if host in {"twitter.com", "x.com"} and re.fullmatch(fr"{re.escape(path)}/status/\d+", target_path):
                return True
            if host == "bsky.app" and re.fullmatch(fr"{re.escape(path)}/post/[a-z0-9]+", target_path):
                return True
        return False

    def similar(self, fingerprint):
        query = int(fingerprint, 16)
        matches = [(query ^ int(row["perceptual"], 16), row["candidate"])
                   for row in self.db.execute("SELECT perceptual, candidate FROM verified")]
        return [Candidate(**json.loads(value)) for distance, value in
                sorted((mask.bit_count(), value) for mask, value in matches)[:5] if distance <= 4]

    def queue(self, post_id, file_id, unique_id, outcome):
        evidence = review_evidence(outcome)
        now = time.time()
        due = None if evidence else now + RETRY_DELAYS[0]
        with self.db:
            cursor = self.db.execute("""
                INSERT OR IGNORE INTO jobs (post_id, file_id, unique_id, created, due, evidence)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (post_id, file_id, unique_id, now, due, evidence))
        if cursor.rowcount == 1:
            logger.debug("Saved job post=%s state=%s due_epoch=%s", post_id,
                         "review" if evidence else "retry", due)
        return cursor.rowcount == 1 and evidence is not None

    def remove(self, post_id):
        with self.db:
            self.db.execute("DELETE FROM jobs WHERE post_id = ?", (post_id,))

    def due_jobs(self, channels):
        if not channels:
            return []
        placeholders = ", ".join("?" for _ in channels)
        return self.db.execute(f"""
            SELECT * FROM jobs WHERE due <= ?
            AND substr(post_id, 1, instr(post_id, ':') - 1) IN ({placeholders})
            ORDER BY due LIMIT 10
        """, (time.time(), *channels)).fetchall()

    def job(self, post_id):
        return self.db.execute("SELECT * FROM jobs WHERE post_id = ?", (post_id,)).fetchone()

    def save_review(self, job, outcome):
        evidence = review_evidence(outcome)
        with self.db:
            cursor = self.db.execute(
                "UPDATE jobs SET due=NULL, evidence=? WHERE post_id=? AND created=?",
                (evidence, job["post_id"], job["created"]),
            )
        return cursor.rowcount == 1 and evidence is not None

    def finish_attempt(self, job, outcome, *, retryable=True):
        attempt = job["attempt"] + 1
        evidence = review_evidence(outcome)
        due = (job["created"] + RETRY_DELAYS[attempt]
               if retryable and attempt < len(RETRY_DELAYS) and not evidence else None)
        with self.db:
            cursor = self.db.execute("""
                UPDATE jobs SET attempt=?, due=?, evidence=?
                WHERE post_id=? AND created=? AND attempt=? AND due IS NOT NULL
            """, (attempt, due, evidence, job["post_id"], job["created"], job["attempt"]))
        if cursor.rowcount == 1:
            logger.debug("Retry completed post=%s attempt=%s review=%s next_due_epoch=%s retryable=%s",
                         job["post_id"], attempt, evidence is not None, due, retryable)
        return cursor.rowcount == 1 and evidence is not None

    def review(self, post_id):
        return self.db.execute("SELECT * FROM jobs WHERE post_id = ? AND evidence IS NOT NULL",
                               (post_id,)).fetchone()


@dataclass
class Outcome:
    source: Candidate | None
    candidates: list[Candidate]
    failures: dict[str, str]
    leads: list[str]


def review_evidence(outcome):
    if outcome.source or outcome.leads or any(
        item.match in {"exact", "full_image", "hash_match", "high_similarity", "iqdb_review"}
        for item in outcome.candidates
    ):
        return json.dumps(asdict(outcome))
    return None


class AttributionPipeline:
    def __init__(self, fluffle: ImageSearcher, providers: Providers, store=None):
        self.fluffle = fluffle
        self.providers = providers
        self.store = store

    async def lookup(self, name, original, prepared=None):
        if name == "Fluffle":
            result = await self.fluffle.search(original, prepared=prepared)
            return SearchResult(name, fluffle_candidates(result), failure_reason=result.failure_reason)
        if prepared is None:
            try:
                prepared = await asyncio.to_thread(self.fluffle._prepare_image, original)
            except (OSError, ValueError, Image.DecompressionBombError):
                return SearchResult(name, [], failure_reason="invalid_image")
        return await self.providers.run(name, original, prepared)

    async def enrich(self, candidate):
        if "e621 metadata" not in self.providers.enabled or candidate.platform != "e621":
            return candidate
        match = re.fullmatch(r"e621\.net/posts/(\d+)", canonical_url(candidate.url))
        if not match:
            return candidate
        post = await self.providers.e621_post(match[1])
        artists = artist_names(post.get("tags", {}).get("artist")) or candidate.artists
        return replace(candidate, artists=artists, evidence="artist_tags",
                       original_urls=tuple(dict.fromkeys((*candidate.original_urls, *(
                           url for url in post.get("sources", []) if safe_url(url))))))

    def select(self, candidates):
        eligible = [item for item in candidates
                    if item.provider != "Fluffle" or item.match in ACCEPTED_MATCHES]
        exact = [item for item in eligible if item.match == "exact" and item.artists]
        trusted = [item for item in exact if item.evidence in {"artist_tags", "verified_original"}]
        normalize = self.store.aliases if self.store else lambda name: {identity(name)}

        def names(candidate):
            resolved = [normalize(name) for name in candidate.artists]
            if any(len(options) != 1 for options in resolved):
                return None
            return {next(iter(options)) for options in resolved}

        def same_artists(left, right):
            left_names = names(left)
            return left_names is not None and left_names == names(right)

        # An experimental provider's perceptual match alone is insufficient.
        # Require independent image evidence for the same e621 post and agreeing artist names.
        corroborated = [
            replace(item, match="exact", evidence="artist_tags")
            for item in candidates
            if item.provider == "FuzzySearch" and item.match == "hash_match"
            and item.evidence == "artist_tags" and item.artists
            and any(other.provider == "SauceNAO" and other.match == "high_similarity"
                    and other.artists and canonical_url(other.url) == canonical_url(item.url)
                    and same_artists(item, other) for other in candidates)
        ]
        trusted.extend(corroborated)
        if any(names(item) is None for item in (*exact, *trusted)):
            logger.debug("Artist decision deferred reason=ambiguous_alias exact_candidates=%s", len(exact))
            return None
        proposed = [*trusted, *exact]
        if proposed and any(not same_artists(proposed[0], item) for item in proposed[1:]):
            logger.debug("Artist decision deferred reason=conflicting_artist_sets exact_candidates=%s",
                         len(exact))
            return None
        for item in trusted:
            original_urls = (*item.original_urls, *(
                match.url for match in eligible if match.match in {"exact", "full_image"}
            ))
            for url in original_urls:
                if self.store and self.store.verified_original(url, item.artists):
                    return replace(item, url=url, platform=urlsplit(url).hostname,
                                   evidence="verified_original")
            if item.evidence == "verified_original":
                return item
        for item in exact:
            if self.store and self.store.verified_original(item.url, item.artists):
                return replace(item, evidence="verified_original")
        if not trusted:
            logger.debug("Artist decision deferred reason=insufficient_artist_evidence "
                         "eligible_candidates=%s exact_with_artist=%s", len(eligible), len(exact))
        return trusted[0] if trusted else None

    @staticmethod
    def select_source_link(candidates):
        eligible = [item for item in candidates
                    if item.provider == "Fluffle" and item.match in ACCEPTED_MATCHES]
        if not eligible:
            return None
        best = min(eligible, key=lambda item: fluffle_rank(item.match, item.platform, item.score))
        return replace(best, artists=(), platform=fluffle_display_name(best.platform),
                       evidence="source_link")

    async def collect(self, name, original, prepared):
        started = time.monotonic()
        result = await self.lookup(name, original, prepared)
        candidates, failures = [], {}
        if result.failure_reason:
            failures[result.provider] = result.failure_reason
        for candidate in result.candidates:
            if (candidate.match == "exact"
                    and (candidate.provider != "Fluffle" or candidate.match in ACCEPTED_MATCHES)):
                try:
                    candidate = await self.enrich(candidate)
                except (ProviderError, aiohttp.ClientError, TimeoutError, ValueError, KeyError, TypeError) as error:
                    reason = str(error) if isinstance(error, ProviderError) else error_details(error)
                    logger.debug("e621 metadata lookup failed (%s)", reason)
                    failures["e621 metadata"] = "metadata_unavailable"
            candidates.append(candidate)
        tiers = ("exact", "tossup", "alternative", "unlikely", "hash_match", "high_similarity",
                 "similar", "iqdb_review", "full_image")
        counts = Counter(item.match if item.match in tiers else "other" for item in candidates)
        logger.debug("%s results candidates=%s tiers=%s failures=%s elapsed_seconds=%.3f",
                     name, len(candidates), dict(counts), failures, time.monotonic() - started)
        return candidates, failures

    async def search(self, original, unique_id=None, *, dry_run=False, collect=None):
        digest = hashlib.sha256(original).hexdigest()
        if not dry_run and self.store and (known := self.store.known(digest=digest)):
            self.store.remember(digest, perceptual_hash(original), known, unique_id)
            logger.debug("Verified attribution cache hit by image fingerprint")
            return Outcome(known, [], {}, [])
        candidates, failures = [], {}
        try:
            prepared = await asyncio.to_thread(self.fluffle._prepare_image, original)
        except (OSError, ValueError, Image.DecompressionBombError) as error:
            logger.debug("Image preparation failed (%s)", error_details(error))
            return Outcome(None, [], {"image": "invalid_image"}, [])
        logger.debug("Image prepared original_bytes=%s search_bytes=%s dry_run=%s",
                     len(original), len(prepared), dry_run)
        collect = collect or self.collect
        for stage in SEARCH_STAGES:
            names = [name for name in stage if name == "Fluffle" or name.casefold() in self.providers.enabled]
            if not names:
                continue
            logger.debug("Starting provider stage providers=%s", ", ".join(names))
            results = await asyncio.gather(*(collect(name, original, prepared) for name in names))
            for found, errors in results:
                candidates.extend(found)
                failures.update(errors)
            if source := self.select(candidates):
                # Verified decisions made by a human populate the cache.
                return Outcome(source, candidates, failures, [])
        if source := self.select_source_link(candidates):
            return Outcome(source, candidates, failures, [])
        leads = await read_signature(original) if os.getenv("PICSOURCER_OCR") == "1" else []
        if self.store:
            handles = {identity(lead.lstrip("@")) for lead in leads if lead.startswith("@")}
            for row in self.store.db.execute("SELECT name, alias, account FROM artists"):
                if handles.intersection({identity(row["name"]), identity(row["alias"])}):
                    leads.append(f"Registered artist: {row['name']} ({row['account']})")
            try:
                for item in self.store.similar(perceptual_hash(original)):
                    leads.append(f"Similar verified image: {item.url}")
            except (OSError, ValueError, Image.DecompressionBombError):
                pass
        return Outcome(None, candidates, failures, leads)


async def read_signature(image):
    executable = shutil.which("tesseract")
    if not executable:
        logger.debug("OCR skipped reason=tesseract_unavailable")
        return []
    try:
        payload = await asyncio.to_thread(edge_image, image)
    except (OSError, ValueError, Image.DecompressionBombError):
        return []
    try:
        process = await asyncio.create_subprocess_exec(
            executable, "stdin", "stdout", "--psm", "11",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError as error:
        logger.debug("OCR process could not start (%s)", error_details(error))
        return []
    try:
        output, _ = await asyncio.wait_for(process.communicate(payload), 15)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        if process.returncode is None:
            process.kill()
        await process.wait()
        if asyncio.current_task().cancelling():
            raise
        logger.debug("OCR timed out after 15 seconds")
        return []
    if process.returncode:
        logger.debug("OCR failed exit_code=%s", process.returncode)
        return []
    leads = list(dict.fromkeys(re.findall(r"https?://[^\s]+|@[\w.\-]{2,}",
                                         output.decode(errors="replace"))))[:20]
    logger.debug("OCR completed leads=%s", len(leads))
    return leads


def edge_image(data):
    with Image.open(io.BytesIO(data)) as original:
        image = original.convert("L")
        image.thumbnail((2048, 2048))
        width, height = image.size
        edge = max(1, height // 4)
        strip = max(1, width // 4)
        left = image.crop((0, 0, strip, height)).rotate(90, expand=True)
        right = image.crop((width - strip, 0, width, height)).rotate(90, expand=True)
        output = Image.new("L", (max(width, height), 2 * edge + 2 * strip), 255)
        output.paste(image.crop((0, 0, width, edge)), (0, 0))
        output.paste(image.crop((0, height - edge, width, height)), (0, edge))
        output.paste(left, (0, 2 * edge))
        output.paste(right, (0, 2 * edge + strip))
        buffer = io.BytesIO()
        output.save(buffer, format="PNG")
        return buffer.getvalue()
