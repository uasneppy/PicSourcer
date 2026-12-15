"""Search orchestration, conservative attribution, and persistent evidence."""

import asyncio
import hashlib
import io
import ipaddress
import json
import re
import shutil
import sqlite3
import time
import unicodedata
from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import aiohttp
from PIL import Image

import config
import image_search
from config import (ACCEPTED_MATCHES, DATA_DIR, EDITED_POSTS_FILE, META_ARTIST_TAGS, PLATFORM_HOSTS,
                    PUBLISHABLE_HOSTS)
from image_search import ImageSearcher, SearchResult, fluffle_display_name, fluffle_rank
from logger import error_details, logger
from providers import Candidate, ProviderError, Providers, artist_names, fluffle_candidates, safe_url

FALLBACKS = ("FuzzySearch", "SauceNAO", "e621 IQDB", "Google")
SEARCH_STAGES = (("Fluffle",), FALLBACKS[:2], FALLBACKS[2:3], FALLBACKS[3:])

# Long schedule for genuine misses: retry N is due at created + RETRY_DELAYS[N-1].
RETRY_DELAYS = (86400, 7 * 86400)
# Short schedule for transient failures (timeouts, 429, 5xx, Telegram network errors).
TRANSIENT_RETRY_DELAYS = (120, 300, 900)
# Backoff for a decided attribution whose caption edit failed transiently.
EDIT_RETRY_DELAYS = (60, 300, 900, 3600, 21600)
# A job left in `searching` longer than this belongs to a killed search and is due again.
SEARCH_STALE_SECONDS = 300
# set_pending() makes the job due after this grace period in case the process dies mid-edit.
APPLY_GRACE_SECONDS = 60
# Suggested retention for prune_edited(); longer than any job's lifetime.
EDITED_TTL_SECONDS = 30 * 86400
# Largest side decoded for the perceptual hash and for the OCR edge strips (WR-10).
PERCEPTUAL_DECODE_SIDE = 512
OCR_DECODE_SIDE = 2048

# Failure-reason contract shared with providers.py / image_search.py.
# Remote-side transient failures (timeouts, connection errors, HTTP 408/429/5xx): retried soon.
TRANSIENT_FAILURE_REASONS = frozenset({"timeout", "network_error", "http_408", "http_429"})
# Our own limiter declined to wait for a provider slot (no request was sent). This is not a
# quick-retry reason when another provider completed: a quick re-search would repeat paid calls
# (Google Vision, the SauceNAO quota). The miss follows the long schedule instead, and the limited
# provider gets its turn on that retry. It is a quick-retry reason only when nothing completed.
SELF_LIMITED_REASONS = frozenset({"rate_limited"})
# A job whose processing raised this many times is closed (review if it has evidence, else skipped).
MAX_JOB_CRASHES = 3
# Failures recorded under these keys are always transient (Telegram download / bot retry crash).
TRANSIENT_FAILURE_SOURCES = frozenset({"Telegram", "retry", "store"})
# Outcome.reason values that ask for a quick retry instead of a decision.
TRANSIENT_OUTCOME_REASONS = frozenset({"metadata_pending", "store_error"})
# Outcome.reason values for images that can never be searched (retrying cannot help).
PERMANENT_OUTCOME_REASONS = frozenset({"invalid_image", "image_too_large"})
# Outcome.reason values that must reach a human instead of an automatic edit.
REVIEW_REASONS = frozenset({"conflicting_artist_sets", "ambiguous_alias", "uncorroborated_link",
                            "host_not_allowed"})

TRUSTED_EVIDENCE = frozenset({"artist_tags", "verified_original"})
# Evidence a search can end on: these stop automatic retries and notify the admin.
STRONG_MATCHES = frozenset({"exact", "hash_match", "high_similarity"})
# Weak evidence is stored for /review_source but does not stop the retry schedule.
WEAK_MATCHES = frozenset({"full_image", "iqdb_review", "tossup"})
# Matches from an independent provider that can confirm a Fluffle source link.
CORROBORATING_MATCHES = frozenset({"exact", "hash_match", "high_similarity", "iqdb_review", "full_image"})
# Providers whose e621 tags are a cached index copy until live metadata confirms them.
INDEXED_TAG_PROVIDERS = frozenset({"Fluffle", "FuzzySearch"})

JOB_STATES = ("searching", "retry", "review", "apply_pending", "too_long", "gone", "skipped", "done")
NOTIFY_STATES = frozenset({"review", "too_long"})
EDIT_FAILURE_KINDS = frozenset({"retry", "gone", "too_long", "forbidden", "failed"})

_POST_ID = re.compile(r"-?\d+:\d+")
_X_HOSTS = frozenset({"x.com", "twitter.com", "mobile.twitter.com", "mobile.x.com",
                      "fxtwitter.com", "vxtwitter.com", "fixupx.com", "fixvx.com"})
_POST_PATTERNS = (
    ("e621", re.compile(r"^(?:[\w-]+\.)?(?:e621|e926)\.net/(?:posts|post/show)/(\d+)$", re.I)),
    ("furaffinity", re.compile(r"^(?:[\w-]+\.)?furaffinity\.net/(?:view|full)/(\d+)$", re.I)),
    ("weasyl", re.compile(r"^(?:[\w-]+\.)?weasyl\.com/(?:~[^/]+/submissions|submission|view)/(\d+)(?:/.*)?$",
                          re.I)),
    ("inkbunny", re.compile(r"^(?:[\w-]+\.)?inkbunny\.net/s/(\d+)(?:-p\d+)?$", re.I)),
    ("deviantart", re.compile(r"^(?:[\w-]+\.)?deviantart\.com/.+-(\d+)$", re.I)),
)
_META_PATTERN = re.compile(r"unknown_artist\w*|\w+_warning|\w*_dnp|avoid_posting\w*")
_HANDLE = re.compile(r"(?<![\w@.])@([A-Za-z0-9_][A-Za-z0-9_.\-]{2,})")
_URL = re.compile(r"https?://[^\s]+")
_CANDIDATE_FIELDS = frozenset(field.name for field in fields(Candidate))

_JOB_COLUMNS = (
    ("state", "TEXT"),
    ("channel_id", "TEXT"),
    ("message_id", "INTEGER"),
    ("caption", "TEXT"),
    ("caption_entities", "TEXT"),
    ("reply_markup", "TEXT"),
    ("show_caption_above", "INTEGER"),
    ("snapshot_at", "REAL"),
    ("pending_source", "TEXT"),
    ("transient", "INTEGER NOT NULL DEFAULT 0"),
    ("edit_attempts", "INTEGER NOT NULL DEFAULT 0"),
    ("last_error", "TEXT"),
    ("updated", "REAL"),
    ("crashes", "INTEGER NOT NULL DEFAULT 0"),
)
# Job states that hold a decision or an admin-visible result; record_skip never overwrites them.
_DECIDED_STATES = ("apply_pending", "review", "too_long", "gone")


def canonical_url(url):
    parsed = urlsplit(url)
    return (parsed.hostname or "").removeprefix("www.") + parsed.path.rstrip("/")


def identity(name):
    """Normalise an artist name for comparison: NFKC, casefold, no @, and -_. treated as spaces."""
    name = unicodedata.normalize("NFKC", name).casefold().strip().lstrip("@")
    return re.sub(r"[\s_\-.]+", " ", name).strip()


def credit_names(names):
    """Drop e621 pseudo-artist tags (any spelling) from a list of credited names."""
    cleaned = []
    for name in names or ():
        if not isinstance(name, str):
            continue
        name = name.strip()
        key = re.sub(r"[\s_]+", "_", unicodedata.normalize("NFKC", name).casefold())
        if (not name or key in META_ARTIST_TAGS or key.replace("_", " ") in META_ARTIST_TAGS
                or _META_PATTERN.fullmatch(key)):
            continue
        cleaned.append(name)
    return tuple(dict.fromkeys(cleaned))


def sanitize_candidate(candidate):
    artists = credit_names(candidate.artists)
    return candidate if artists == tuple(candidate.artists) else replace(candidate, artists=artists)


def candidate_from_dict(data):
    """Rebuild a Candidate from stored JSON, ignoring unknown keys; None when it is unusable."""
    if not isinstance(data, dict):
        return None
    values = {key: value for key, value in data.items() if key in _CANDIDATE_FIELDS}
    for key in ("artists", "original_urls"):
        raw = values.get(key) or ()
        values[key] = tuple(item for item in raw if isinstance(item, str)) if isinstance(raw, (list, tuple)) else ()
    if not all(isinstance(values.get(key), str) for key in ("provider", "url", "platform", "match")):
        return None
    if not isinstance(values.get("evidence", ""), str):
        return None
    score = values.get("score")
    if score is not None and (isinstance(score, bool) or not isinstance(score, (int, float))):
        values["score"] = None
    try:
        return Candidate(**values)
    except TypeError:
        return None


def decode_candidate(text):
    if not text:
        return None
    try:
        return candidate_from_dict(json.loads(text))
    except (TypeError, ValueError):
        return None


def encode_candidate(candidate):
    return json.dumps(asdict(candidate)) if candidate is not None else None


def post_identity(url):
    """Return (site, post_id) for a known art-site post URL, ("url", canonical) otherwise, None if invalid."""
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower().removeprefix("www.")
    except (TypeError, ValueError, AttributeError):
        return None
    if not host:
        return None
    path = parsed.path.rstrip("/")
    address = host + path
    if host in _X_HOSTS:
        match = re.fullmatch(r"/[^/]+/status/(\d+)(?:/(?:photo|video)/\d+)?", path)
        if match:
            return "x", match[1]
    if host == "bsky.app":
        match = re.fullmatch(r"/profile/([^/]+)/post/([a-z0-9]+)", path, re.I)
        if match:
            return "bluesky", f"{match[1].casefold()}/{match[2]}"
    if host.endswith("inkbunny.net") and path == "/submissionview.php":
        submission = parse_qs(parsed.query).get("id", [""])[0]
        if submission.isdigit():
            return "inkbunny", submission
    for site, pattern in _POST_PATTERNS:
        match = pattern.fullmatch(address)
        if match:
            return site, match[1]
    return "url", address


def publishable_url(url, platform=None):
    """Whether an automatic caption may link to url (allowlisted host matching the platform)."""
    if not safe_url(url):
        return False
    parsed = urlsplit(url)
    try:
        if parsed.port is not None:
            return False
    except ValueError:
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        pass
    if not host.isascii() or "xn--" in host:
        return False

    def on(hosts):
        return any(host == allowed or host.endswith("." + allowed) for allowed in hosts)

    key = re.sub(r"[^a-z0-9]", "", (platform or "").lower())
    if key in PLATFORM_HOSTS:
        return on(PLATFORM_HOSTS[key])
    return on(PUBLISHABLE_HOSTS)


def is_publishable(candidate):
    # Admin-verified sources (/verify_source) are the admin's explicit choice.
    return candidate.provider == "admin" or publishable_url(candidate.url, candidate.platform)


def is_transient_failure(reason):
    """True for remote failures that should be retried soon (timeouts, network, HTTP 408/429/5xx).

    Our own limiter's `rate_limited` is not included (see SELF_LIMITED_REASONS).
    """
    reason = str(reason or "").strip().lower()
    return reason in TRANSIENT_FAILURE_REASONS or bool(re.fullmatch(r"http_5\d\d", reason))


def is_self_limited(reason):
    return str(reason or "").strip().lower() in SELF_LIMITED_REASONS


@contextmanager
def _reduced_image(data, max_side):
    """Open an image for analysis at most max_side pixels wide, within the shared decode bound.

    The header is checked against MAX_IMAGE_PIXELS before any pixel is decoded, JPEGs are decoded
    at a reduced DCT scale, and the number of concurrent decodes is bounded (image_search).
    """
    with image_search._DECODE_SLOTS:
        with Image.open(io.BytesIO(data)) as original:
            width, height = original.size
            if width * height > config.MAX_IMAGE_PIXELS:
                raise Image.DecompressionBombError("image declares too many pixels")
            if max(width, height) > max_side:
                # draft() (JPEG) plus a reducing resize; the full-size copy is never converted.
                original.thumbnail((max_side, max_side), Image.Resampling.LANCZOS, reducing_gap=3.0)
            yield original


def perceptual_hash(image):
    with _reduced_image(image, PERCEPTUAL_DECODE_SIDE) as original:
        # An "L" image's bytes are its pixel values (same as the deprecated getdata()).
        pixels = list(original.convert("L").resize((9, 8), Image.Resampling.LANCZOS).tobytes())
    return f"{int(''.join(str(int(pixels[i] > pixels[i + 1])) for i in range(72) if i % 9 != 8), 2):016x}"


def source_dict(candidate):
    """Caption inputs for a selected candidate; pseudo-artist tags never reach the caption."""
    return {"source_url": candidate.url, "source_name": candidate.platform,
            "author_nickname": ", ".join(credit_names(candidate.artists)),
            "evidence": candidate.evidence, "provider": candidate.provider,
            "platform_key": re.sub(r"[^a-z0-9]", "", (candidate.platform or "").lower())}


def split_post_id(post_id):
    channel_id, _, message = str(post_id).partition(":")
    return channel_id, int(message) if message.isdigit() else None


def _json_text(value):
    if value is None:
        return None
    if isinstance(value, str):
        json.loads(value)
        return value
    return json.dumps(value, ensure_ascii=False)


def _field(job, key, default=None):
    try:
        value = job[key]
    except (KeyError, IndexError):
        return default
    return default if value is None else value


def _same_job(row, expect):
    """Whether `row` is still the job that `expect` was read from (optimistic concurrency)."""
    return all(_field(row, key) == _field(expect, key) for key in ("created", "state", "attempt", "transient"))


@dataclass(frozen=True)
class Plan:
    state: str
    due: float | None
    attempt: int
    transient: int
    evidence: str | None
    pending: str | None


class AttributionStore:
    def __init__(self, *, read_only=False, path=None):
        path = Path(path) if path is not None else DATA_DIR / "attribution.sqlite3"
        if read_only:
            self.db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        else:
            self.db = sqlite3.connect(path, timeout=5)
        self.db.row_factory = sqlite3.Row
        # Wait for a competing writer (benchmark, backup) instead of failing at once.
        self.db.execute("PRAGMA busy_timeout = 5000")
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
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY, value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS edited_posts (
                post_id TEXT PRIMARY KEY, at REAL NOT NULL
            );
        """)
        self._migrate()
        try:
            self.import_edited_posts()
        except (OSError, ValueError, sqlite3.Error) as error:
            logger.warning("Legacy edited-post import failed (%s)", error_details(error))

    def _migrate(self):
        """Add new job columns to databases created by older releases; safe to run repeatedly."""
        existing = {row["name"] for row in self.db.execute("PRAGMA table_info(jobs)")}
        for name, definition in _JOB_COLUMNS:
            if name not in existing:
                self.db.execute(f"ALTER TABLE jobs ADD COLUMN {name} {definition}")
        with self.db:
            self.db.execute("""
                UPDATE jobs SET state = CASE
                    WHEN due IS NOT NULL THEN 'retry'
                    WHEN evidence IS NOT NULL THEN 'review'
                    ELSE 'done' END
                WHERE state IS NULL
            """)
            self.db.execute("""
                UPDATE jobs SET channel_id = substr(post_id, 1, instr(post_id, ':') - 1)
                WHERE channel_id IS NULL AND instr(post_id, ':') > 0
            """)
            self.db.execute("""
                UPDATE jobs SET message_id = CAST(substr(post_id, instr(post_id, ':') + 1) AS INTEGER)
                WHERE message_id IS NULL AND instr(post_id, ':') > 0
            """)
        self.db.execute("CREATE INDEX IF NOT EXISTS jobs_due ON jobs (due)")
        self.db.execute("CREATE INDEX IF NOT EXISTS edited_posts_at ON edited_posts (at)")

    # ------------------------------------------------------------ verified cache

    def known(self, *, unique_id=None, digest=None):
        if unique_id:
            row = self.db.execute("""
                SELECT candidate FROM telegram_files JOIN verified USING (digest)
                WHERE file_id = ?
            """, (unique_id,)).fetchone()
        else:
            row = self.db.execute("SELECT candidate FROM verified WHERE digest = ?", (digest,)).fetchone()
        if not row:
            return None
        candidate = decode_candidate(row["candidate"])
        if candidate is None:
            logger.warning("Verified cache entry could not be decoded; ignoring it")
        return candidate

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

    # ----------------------------------------------------------- artist registry

    def register_artist(self, name, alias, account):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO artists VALUES (?, ?, ?)", (name, alias, account))

    def artist_accounts(self):
        return self.db.execute("SELECT name, alias, account FROM artists").fetchall()

    def aliases(self, name):
        normalized = identity(name)
        return {identity(row["name"]) for row in self.db.execute("SELECT name, alias FROM artists")
                if normalized in (identity(row["name"]), identity(row["alias"]))} or {normalized}

    @staticmethod
    def _account(url):
        """Return (site, handle) for a registered X or Bluesky account URL."""
        try:
            parsed = urlsplit(url)
            host = (parsed.hostname or "").lower().removeprefix("www.")
        except (TypeError, ValueError, AttributeError):
            return None
        segments = [segment for segment in parsed.path.split("/") if segment]
        if host in _X_HOSTS and len(segments) == 1:
            return "x", segments[0].lstrip("@")
        if host == "bsky.app" and len(segments) == 2 and segments[0] == "profile":
            return "bluesky", segments[1]
        return None

    def verified_original_url(self, url, artists):
        """Return the canonical publication URL if url is a post by a registered account of artists."""
        if not safe_url(url):
            return None
        target = post_identity(url)
        if not target or target[0] not in {"x", "bluesky"}:
            return None
        path = urlsplit(url).path
        for row in self.artist_accounts():
            account_owners = self.aliases(row["name"])
            if len(account_owners) != 1 or not any(self.aliases(name) == account_owners for name in artists):
                continue
            account = self._account(row["account"])
            if not account or account[0] != target[0]:
                continue
            site, handle = account
            if site == "x":
                match = re.fullmatch(r"/([^/]+)/status/(\d+)(?:/(?:photo|video)/\d+)?/?", path)
                if match and match[1].casefold() == handle.casefold():
                    return f"https://x.com/{handle}/status/{match[2]}"
            else:
                match = re.fullmatch(r"/profile/([^/]+)/post/([a-z0-9]+)/?", path, re.I)
                if match and match[1].casefold() == handle.casefold():
                    return f"https://bsky.app/profile/{handle}/post/{match[2]}"
        return None

    def verified_original(self, url, artists):
        return self.verified_original_url(url, artists) is not None

    def similar(self, fingerprint):
        query = int(fingerprint, 16)
        # Near-uniform images (flat backgrounds, text cards) have almost no set bits and
        # collide with each other, so they are never treated as similar.
        if not 8 <= query.bit_count() <= 56:
            return []
        matches = []
        for row in self.db.execute("SELECT perceptual, candidate FROM verified"):
            try:
                stored = int(row["perceptual"], 16)
            except (TypeError, ValueError):
                continue
            if 8 <= stored.bit_count() <= 56:
                matches.append(((query ^ stored).bit_count(), row["candidate"]))
        results = []
        for distance, value in sorted(matches, key=lambda item: item[0])[:5]:
            candidate = decode_candidate(value) if distance <= 4 else None
            if candidate is not None:
                results.append(candidate)
        return results

    # -------------------------------------------------------------- job planning

    @staticmethod
    def _plan(outcome, *, attempt, transient, retryable, created, now, prior=None):
        """Plan the job after a search. `prior` is the evidence already stored for the job: it is
        merged with this outcome's evidence (never replaced), and retries that run out with any
        stored evidence end in `review`, not `done`."""
        retryable = retryable and outcome.reason not in PERMANENT_OUTCOME_REASONS
        evidence = merge_evidence(prior, review_evidence(outcome))
        strength = evidence_strength(outcome)
        if outcome.source is not None:
            # A decided attribution that the caller could not apply goes to review.
            return Plan("review", None, attempt, 0, evidence, encode_candidate(outcome.source))
        transient_failure = outcome_is_transient(outcome)
        if not transient_failure and any(is_self_limited(reason) for reason in outcome.failures.values()):
            logger.debug("Self-imposed provider rate limit is not a quick-retry reason; "
                         "following the normal schedule")
        quick = retryable and transient_failure and (
            strength != "strong" or outcome.reason in TRANSIENT_OUTCOME_REASONS)
        if quick and transient < len(TRANSIENT_RETRY_DELAYS):
            return Plan("retry", now + TRANSIENT_RETRY_DELAYS[transient], attempt, transient + 1, evidence, None)
        if strength == "strong":
            return Plan("review", None, attempt, 0, evidence, None)
        if retryable and attempt < len(RETRY_DELAYS):
            return Plan("retry", max(created + RETRY_DELAYS[attempt], now + 60), attempt, 0, evidence, None)
        return Plan("review" if evidence else "done", None, attempt, 0, evidence, None)

    # ------------------------------------------------------------------ job API

    def begin(self, post_id, file_id, unique_id, *, caption=None, caption_entities=None, reply_markup=None,
              show_caption_above_media=None):
        """Write the provisional `searching` job and the post snapshot before any search starts."""
        now = time.time()
        channel_id, message_id = split_post_id(post_id)
        above = None if show_caption_above_media is None else int(bool(show_caption_above_media))
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO post_images VALUES (?, ?, ?)", (post_id, file_id, unique_id))
            cursor = self.db.execute("""
                INSERT INTO jobs (post_id, file_id, unique_id, created, due, attempt, evidence, state,
                                  channel_id, message_id, caption, caption_entities, reply_markup,
                                  show_caption_above, snapshot_at, transient, edit_attempts, updated)
                VALUES (?, ?, ?, ?, ?, 0, NULL, 'searching', ?, ?, ?, ?, ?, ?, ?, 0, 0, ?)
                ON CONFLICT (post_id) DO UPDATE SET
                    file_id=excluded.file_id, unique_id=excluded.unique_id, due=excluded.due,
                    caption=excluded.caption, caption_entities=excluded.caption_entities,
                    reply_markup=excluded.reply_markup, show_caption_above=excluded.show_caption_above,
                    snapshot_at=excluded.snapshot_at, updated=excluded.updated
                WHERE jobs.state = 'searching'
            """, (post_id, file_id, unique_id, now, now + SEARCH_STALE_SECONDS, channel_id, message_id,
                  caption, _json_text(caption_entities), _json_text(reply_markup), above, now, now))
        started = cursor.rowcount == 1
        logger.debug("Provisional job saved=%s state=searching", started)
        return started

    def queue(self, post_id, file_id, unique_id, outcome, *, retryable=True, create=True):
        """Finalise the intake search: insert a job, or update this post's `searching` row.

        With create=False (intake after begin()) a missing row is not re-created: it was deleted by
        an owner edit (mark_edited) or /delete_channel. A post with an edit marker never gets a new row.
        """
        now = time.time()
        row = self.job(post_id)
        if row is not None and row["state"] != "searching":
            return False
        if row is None and not create:
            logger.debug("Job no longer exists; not re-creating it")
            return False
        created = row["created"] if row is not None else now
        plan = self._plan(outcome, attempt=_field(row, "attempt", 0) if row else 0,
                          transient=_field(row, "transient", 0) if row else 0,
                          retryable=retryable, created=created, now=now,
                          prior=_field(row, "evidence") if row else None)
        channel_id, message_id = split_post_id(post_id)
        with self.db:
            if row is None:
                cursor = self.db.execute("""
                    INSERT OR IGNORE INTO jobs (post_id, file_id, unique_id, created, due, attempt, evidence,
                                                state, channel_id, message_id, pending_source, transient, updated)
                    SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                    WHERE NOT EXISTS (SELECT 1 FROM edited_posts WHERE post_id = ?)
                """, (post_id, file_id, unique_id, created, plan.due, plan.attempt, plan.evidence, plan.state,
                      channel_id, message_id, plan.pending, plan.transient, now, post_id))
            else:
                cursor = self.db.execute("""
                    UPDATE jobs SET file_id=?, unique_id=?, due=?, attempt=?, evidence=?, state=?,
                        pending_source=COALESCE(?, pending_source), transient=?, updated=?
                    WHERE post_id=? AND state='searching'
                """, (file_id, unique_id, plan.due, plan.attempt, plan.evidence, plan.state, plan.pending,
                      plan.transient, now, post_id))
        if cursor.rowcount == 1:
            logger.debug("Saved job state=%s due_epoch=%s transient=%s", plan.state, plan.due, plan.transient)
        return cursor.rowcount == 1 and plan.state in NOTIFY_STATES

    def remove(self, post_id):
        with self.db:
            self.db.execute("DELETE FROM jobs WHERE post_id = ?", (post_id,))

    def due_jobs(self, channels, *, exclude=(), limit=10):
        """Return up to `limit` due jobs in `channels`, skipping `exclude`d and edited posts."""
        if not channels:
            return []
        channels = list(dict.fromkeys(channels))
        exclude = list(dict.fromkeys(exclude))
        channel_marks = ", ".join("?" for _ in channels)
        exclude_clause = f"AND post_id NOT IN ({', '.join('?' for _ in exclude)})" if exclude else ""
        return self.db.execute(f"""
            SELECT * FROM jobs WHERE due IS NOT NULL AND due <= ?
            AND channel_id IN ({channel_marks}) {exclude_clause}
            AND NOT EXISTS (SELECT 1 FROM edited_posts WHERE edited_posts.post_id = jobs.post_id)
            ORDER BY due, post_id LIMIT ?
        """, (time.time(), *channels, *exclude, max(1, int(limit)))).fetchall()

    def postpone(self, post_id, seconds):
        """Push a due job back without consuming an attempt (for jobs the caller had to skip)."""
        with self.db:
            cursor = self.db.execute("UPDATE jobs SET due=?, updated=? WHERE post_id=? AND due IS NOT NULL",
                                     (time.time() + max(0, seconds), time.time(), post_id))
        return cursor.rowcount == 1

    def recover_interrupted(self):
        """Make every `searching` job due now; call once at startup, before handling updates."""
        with self.db:
            cursor = self.db.execute("UPDATE jobs SET due=?, updated=? WHERE state='searching'",
                                     (time.time(), time.time()))
        if cursor.rowcount:
            logger.info("Recovered interrupted searches count=%s", cursor.rowcount)
        return cursor.rowcount

    def job(self, post_id):
        return self.db.execute("SELECT * FROM jobs WHERE post_id = ?", (post_id,)).fetchone()

    def get_job(self, post_id):
        """Return the job as a dict with decoded `snapshot`, `pending_candidate` and `evidence_data`."""
        row = self.job(post_id)
        if row is None:
            return None
        data = dict(row)
        data["snapshot"] = self._snapshot(row)
        data["pending_candidate"] = decode_candidate(row["pending_source"])
        try:
            data["evidence_data"] = json.loads(row["evidence"]) if row["evidence"] else None
        except ValueError:
            data["evidence_data"] = None
        return data

    @staticmethod
    def _snapshot(row):
        if row is None or row["snapshot_at"] is None or row["message_id"] is None:
            return None
        try:
            entities = json.loads(row["caption_entities"]) if row["caption_entities"] else []
            markup = json.loads(row["reply_markup"]) if row["reply_markup"] else None
            chat_id = int(row["channel_id"])
        except (TypeError, ValueError):
            return None
        return {
            "chat_id": chat_id,
            "message_id": row["message_id"],
            "caption": row["caption"],
            "caption_entities": entities if isinstance(entities, list) else [],
            "reply_markup": markup if isinstance(markup, dict) else None,
            "show_caption_above_media": None if row["show_caption_above"] is None else bool(row["show_caption_above"]),
            "taken_at": row["snapshot_at"],
        }

    def snapshot(self, post_id):
        return self._snapshot(self.job(post_id))

    def pending_source(self, post_id):
        row = self.job(post_id)
        return decode_candidate(row["pending_source"]) if row is not None else None

    def set_pending(self, post_id, source, *, delay=APPLY_GRACE_SECONDS):
        """Record a decided attribution before the caption edit; it becomes due after `delay`."""
        now = time.time()
        with self.db:
            cursor = self.db.execute("""
                UPDATE jobs SET state='apply_pending', pending_source=?, due=?, transient=0, updated=?
                WHERE post_id=?
            """, (encode_candidate(source), now + max(0, delay), now, post_id))
        return cursor.rowcount == 1

    def mark_applied(self, post_id):
        """The caption edit succeeded: blacklist the post and delete its job in one transaction."""
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO edited_posts VALUES (?, ?)", (post_id, time.time()))
            self.db.execute("DELETE FROM jobs WHERE post_id = ?", (post_id,))

    def mark_edit_failed(self, post_id, kind, retry_after=None):
        """Classify a failed caption edit; returns True when the admin should be notified."""
        if kind not in EDIT_FAILURE_KINDS:
            raise ValueError("unknown edit failure kind")
        row = self.job(post_id)
        if row is None:
            logger.debug("Edit failure for a post without a job kind=%s", kind)
            return False
        now = time.time()
        previous = row["state"]
        pending = row["pending_source"]
        if kind == "retry":
            attempts = (row["edit_attempts"] or 0) + 1
            if attempts <= len(EDIT_RETRY_DELAYS):
                delay = EDIT_RETRY_DELAYS[attempts - 1]
                if hasattr(retry_after, "total_seconds"):
                    retry_after = retry_after.total_seconds()
                if isinstance(retry_after, (int, float)) and not isinstance(retry_after, bool) and retry_after > 0:
                    delay = max(delay, float(retry_after) + 1)
                # Without a stored decision the retry loop searches again instead of editing.
                state = "apply_pending" if pending else "retry"
                with self.db:
                    self.db.execute("""
                        UPDATE jobs SET state=?, due=?, edit_attempts=?, last_error='retry', updated=?
                        WHERE post_id=?
                    """, (state, now + delay, attempts, now, post_id))
                logger.debug("Caption edit rescheduled attempt=%s delay_seconds=%s state=%s",
                             attempts, delay, state)
                return False
            logger.info("Caption edit retries exhausted attempts=%s; sending to review", attempts - 1)
        if kind == "gone":
            with self.db:
                self.db.execute("""
                    UPDATE jobs SET state='gone', due=NULL, last_error='gone', updated=? WHERE post_id=?
                """, (now, post_id))
            return False
        evidence = row["evidence"]
        if evidence is None:
            evidence = review_evidence(Outcome(decode_candidate(pending), [], {},
                                               [f"Caption edit failed: {kind}"], f"edit_{kind}"))
        state = "too_long" if kind == "too_long" else "review"
        with self.db:
            self.db.execute("""
                UPDATE jobs SET state=?, due=NULL, evidence=?, last_error=?, updated=? WHERE post_id=?
            """, (state, evidence, kind, now, post_id))
        return previous not in NOTIFY_STATES and evidence is not None

    def record_skip(self, post_id, reason, *, file_id="", unique_id="", expect=None):
        """Terminal state for posts that can never be searched (non-retryable download, invalid image).

        Returns True when the admin should be notified: a job that already holds evidence is never
        closed silently, it goes to `review` (evidence kept, `last_error` = reason) instead of
        `skipped`. A job in a decision state (apply_pending, review, too_long, gone) is never
        overwritten. With `expect` (a row from job()/due_jobs()/get_job()) the skip applies only
        if the row still has the same created/state/attempt/transient, and no row is ever
        inserted. Without `expect` a missing row is created, unless the post has an edit marker.
        """
        now = time.time()
        reason = str(reason)[:64]
        channel_id, message_id = split_post_id(post_id)
        row = self.job(post_id)
        if expect is not None and (row is None or not _same_job(row, expect)):
            logger.debug("Skip not recorded; the job changed meanwhile reason=%s", reason)
            return False
        if row is None:
            with self.db:
                cursor = self.db.execute("""
                    INSERT OR IGNORE INTO jobs (post_id, file_id, unique_id, created, due, attempt, evidence,
                                                state, channel_id, message_id, last_error, updated)
                    SELECT ?, ?, ?, ?, NULL, 0, NULL, 'skipped', ?, ?, ?, ?
                    WHERE NOT EXISTS (SELECT 1 FROM edited_posts WHERE post_id = ?)
                """, (post_id, file_id or "", unique_id or "", now, channel_id, message_id, reason, now, post_id))
            if cursor.rowcount == 1:
                logger.info("Post skipped reason=%s", reason)
            return False
        if row["state"] in _DECIDED_STATES:
            logger.info("Skip not recorded; the job holds a decision state=%s reason=%s", row["state"], reason)
            return False
        state = "review" if row["evidence"] is not None else "skipped"
        with self.db:
            cursor = self.db.execute("""
                UPDATE jobs SET due=NULL, state=?, transient=0, last_error=?, updated=?
                WHERE post_id=? AND created=? AND state=?
            """, (state, reason, now, post_id, row["created"], row["state"]))
        if cursor.rowcount != 1:
            return False
        if state == "review":
            logger.info("Post cannot be searched again reason=%s; stored evidence goes to review", reason)
            return row["state"] not in NOTIFY_STATES
        logger.info("Post skipped reason=%s", reason)
        return False

    def save_review(self, job, outcome):
        """Send the job to review with `outcome`; evidence already stored for the job is kept (merged)."""
        row = self.job(job["post_id"])
        prior = row["evidence"] if row is not None and row["created"] == job["created"] else None
        evidence = merge_evidence(prior, review_evidence(outcome))
        with self.db:
            cursor = self.db.execute("""
                UPDATE jobs SET due=NULL, evidence=?, state='review', transient=0,
                    pending_source=COALESCE(?, pending_source), updated=?
                WHERE post_id=? AND created=?
            """, (evidence, encode_candidate(outcome.source), time.time(), job["post_id"], job["created"]))
        return cursor.rowcount == 1 and evidence is not None

    def finish_attempt(self, job, outcome, *, retryable=True):
        """Record a delayed search; returns True when the admin should be notified.

        Evidence stored by earlier searches is merged with this outcome's evidence, never replaced,
        so an empty retry cannot erase a weak lead; retries that run out with evidence end in review.
        """
        now = time.time()
        state = _field(job, "state", "retry")
        transient = _field(job, "transient", 0)
        # A recovered `searching` job redoes the intake search, and a quick retry redoes the
        # search that failed transiently; neither consumes a long-schedule attempt.
        attempt = job["attempt"] if state == "searching" or transient else job["attempt"] + 1
        plan = self._plan(outcome, attempt=attempt, transient=transient, retryable=retryable,
                          created=job["created"], now=now, prior=_field(job, "evidence"))
        with self.db:
            cursor = self.db.execute("""
                UPDATE jobs SET attempt=?, due=?, evidence=?, state=?, transient=?,
                    pending_source=COALESCE(?, pending_source), crashes=0, updated=?
                WHERE post_id=? AND created=? AND attempt=? AND transient=? AND state=? AND due IS NOT NULL
            """, (plan.attempt, plan.due, plan.evidence, plan.state, plan.transient, plan.pending, now,
                  job["post_id"], job["created"], job["attempt"], transient, state))
        if cursor.rowcount == 1:
            logger.debug("Retry completed attempt=%s state=%s next_due_epoch=%s transient=%s retryable=%s",
                         plan.attempt, plan.state, plan.due, plan.transient, retryable)
        return cursor.rowcount == 1 and plan.state in NOTIFY_STATES and state not in NOTIFY_STATES

    def record_crash(self, post_id, postpone_seconds):
        """Count a processing crash of a due job and push it back; returns the crash count (0 = no job)."""
        now = time.time()
        with self.db:
            cursor = self.db.execute("""
                UPDATE jobs SET crashes=COALESCE(crashes, 0) + 1, last_error='internal_error',
                    due=CASE WHEN due IS NULL THEN NULL ELSE ? END, updated=?
                WHERE post_id=?
            """, (now + max(0, postpone_seconds), now, post_id))
        if cursor.rowcount != 1:
            return 0
        row = self.job(post_id)
        return int(row["crashes"] or 0) if row is not None else 0

    def review(self, post_id):
        return self.db.execute("SELECT * FROM jobs WHERE post_id = ? AND evidence IS NOT NULL",
                               (post_id,)).fetchone()

    def pending_reviews(self, limit=20):
        """Jobs waiting for the admin: `review` first, then `too_long`, newest first."""
        return self.db.execute("""
            SELECT * FROM jobs WHERE state IN ('review', 'too_long') AND evidence IS NOT NULL
            ORDER BY CASE state WHEN 'review' THEN 0 ELSE 1 END, created DESC LIMIT ?
        """, (max(1, int(limit)),)).fetchall()

    def dismiss(self, post_id):
        with self.db:
            cursor = self.db.execute("DELETE FROM jobs WHERE post_id = ?", (post_id,))
        return cursor.rowcount == 1

    # ------------------------------------------------------------ control state

    def get_setting(self, key, default=None):
        row = self.db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row["value"])
        except ValueError:
            return default

    def set_setting(self, key, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, json.dumps(value)))

    def get_control(self):
        stopped = self.get_setting("stopped_channels", [])
        return {"paused": bool(self.get_setting("paused", False)),
                "stopped_channels": sorted({str(item) for item in stopped} if isinstance(stopped, list) else set())}

    def set_paused(self, paused):
        self.set_setting("paused", bool(paused))

    def set_channel_stopped(self, channel_id, stopped):
        channel_id = str(channel_id).strip()
        with self.db:
            row = self.db.execute("SELECT value FROM settings WHERE key = 'stopped_channels'").fetchone()
            try:
                current = set(json.loads(row["value"])) if row else set()
            except (TypeError, ValueError):
                current = set()
            current = current | {channel_id} if stopped else current - {channel_id}
            self.db.execute("INSERT OR REPLACE INTO settings VALUES ('stopped_channels', ?)",
                            (json.dumps(sorted(current)),))

    # ------------------------------------------------------------- edited posts

    def mark_edited(self, post_id, *, drop_job=True):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO edited_posts VALUES (?, ?)", (post_id, time.time()))
            if drop_job:
                self.db.execute("DELETE FROM jobs WHERE post_id = ?", (post_id,))

    def is_edited(self, post_id):
        return self.db.execute("SELECT 1 FROM edited_posts WHERE post_id = ?", (post_id,)).fetchone() is not None

    def prune_edited(self, max_age_seconds=EDITED_TTL_SECONDS):
        """Forget edit markers older than max_age_seconds, except for posts that still have a job."""
        with self.db:
            cursor = self.db.execute("""
                DELETE FROM edited_posts WHERE at < ?
                AND post_id NOT IN (SELECT post_id FROM jobs)
            """, (time.time() - max_age_seconds,))
        return cursor.rowcount

    def import_edited_posts(self, path=None):
        """Import the legacy edited_posts.json once per file version; returns rows added."""
        candidates = [Path(path)] if path is not None else [EDITED_POSTS_FILE, Path("edited_posts.json")]
        source = next((item for item in candidates if item.is_file()), None)
        if source is None:
            return 0
        stat = source.stat()
        marker = f"{source.resolve()}:{stat.st_mtime_ns}:{stat.st_size}"
        if self.get_setting("edited_posts_import") == marker:
            return 0
        data = json.loads(source.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            logger.warning("Legacy edited-post file is not a JSON list; not imported")
            return 0
        post_ids = {str(item).strip() for item in data
                    if isinstance(item, (str, int)) and not isinstance(item, bool)}
        post_ids = sorted(item for item in post_ids if _POST_ID.fullmatch(item))
        before = self.db.total_changes
        now = time.time()
        with self.db:
            self.db.executemany("INSERT OR IGNORE INTO edited_posts VALUES (?, ?)",
                                [(post_id, now) for post_id in post_ids])
            added = self.db.total_changes - before
            self.db.execute("INSERT OR REPLACE INTO settings VALUES ('edited_posts_import', ?)",
                            (json.dumps(marker),))
        logger.info("Imported legacy edited posts added=%s total=%s", added, len(post_ids))
        return added


@dataclass
class Outcome:
    source: Candidate | None
    candidates: list[Candidate]
    failures: dict[str, str]
    leads: list[str]
    reason: str | None = None
    # Providers this search queried (set by AttributionPipeline.search); not stored as evidence.
    searched: tuple[str, ...] = ()


@dataclass(frozen=True)
class Decision:
    source: Candidate | None
    reason: str


def review_evidence(outcome):
    if (outcome.source or outcome.leads or outcome.reason in REVIEW_REASONS
            or any(item.match in STRONG_MATCHES | WEAK_MATCHES for item in outcome.candidates)):
        data = asdict(outcome)
        data.pop("searched", None)
        return json.dumps(data)
    return None


def _as_list(value):
    return value if isinstance(value, list) else []


def _candidate_key(item):
    return (item.get("provider"), item.get("url"), item.get("match")) if isinstance(item, dict) else None


def merge_evidence(prior, current):
    """Merge two review-evidence JSON texts; nothing already stored for the admin is dropped.

    The newer outcome's source, failures and reason come first; candidates and leads are the
    de-duplicated union (newest first). A replaced older source is kept as a candidate.
    """
    if not prior:
        return current
    if not current:
        return prior
    try:
        old, new = json.loads(prior), json.loads(current)
    except ValueError:
        return current
    if not isinstance(old, dict):
        return current
    if not isinstance(new, dict):
        return prior
    merged = dict(old)
    merged.update(new)
    candidates, seen = [], set()
    old_source = old.get("source")
    extra = [old_source] if isinstance(old_source, dict) and new.get("source") else []
    if new.get("source") is None and isinstance(old_source, dict):
        merged["source"] = old_source
    for item in (*_as_list(new.get("candidates")), *_as_list(old.get("candidates")), *extra):
        key = _candidate_key(item)
        if key is None or key in seen or (item is old_source and _candidate_key(new.get("source")) == key):
            continue
        seen.add(key)
        candidates.append(item)
    merged["candidates"] = candidates
    merged["leads"] = list(dict.fromkeys(str(lead) for lead in (*_as_list(new.get("leads")),
                                                                 *_as_list(old.get("leads")))))
    if new.get("reason") not in REVIEW_REASONS and old.get("reason") in REVIEW_REASONS:
        merged["reason"] = old["reason"]
    elif not new.get("reason"):
        merged["reason"] = old.get("reason")
    return json.dumps(merged)


def evidence_strength(outcome):
    """'strong' stops retries and notifies, 'weak' is stored while retries continue, None is a miss."""
    if (outcome.source is not None or outcome.reason in REVIEW_REASONS
            or any(item.match in STRONG_MATCHES for item in outcome.candidates)):
        return "strong"
    if outcome.leads or any(item.match in WEAK_MATCHES for item in outcome.candidates):
        return "weak"
    return None


def outcome_is_transient(outcome):
    """Whether the outcome deserves a quick re-search (see TRANSIENT_RETRY_DELAYS).

    A remote transient failure (timeout, network, HTTP 408/429/5xx) or a Telegram/retry/store
    failure always qualifies. Our own limiter's `rate_limited` qualifies only when the search
    queried providers and none of them completed: then a quick retry repeats no successful call.
    """
    if outcome.reason in TRANSIENT_OUTCOME_REASONS:
        return True
    self_limited = False
    for provider, reason in outcome.failures.items():
        if provider in TRANSIENT_FAILURE_SOURCES or is_transient_failure(reason):
            return True
        self_limited = self_limited or is_self_limited(reason)
    searched = tuple(getattr(outcome, "searched", ()) or ())
    return self_limited and bool(searched) and all(name in outcome.failures for name in searched)


def metadata_failure_reason(error):
    if isinstance(error, ProviderError):
        return str(error)
    if isinstance(error, (TimeoutError, asyncio.TimeoutError, aiohttp.ServerTimeoutError)):
        return "timeout"
    if isinstance(error, aiohttp.ClientError):
        return "network_error"
    return "metadata_unavailable"


class AttributionPipeline:
    def __init__(self, fluffle: ImageSearcher, providers: Providers, store=None):
        self.fluffle = fluffle
        self.providers = providers
        self.store = store
        config.log_effective_settings(logger)

    def metadata_enabled(self):
        return config.E621_METADATA_ENABLED or "e621 metadata" in self.providers.enabled

    async def lookup(self, name, original, prepared=None):
        if name == "Fluffle":
            result = await self.fluffle.search(original, prepared=prepared)
            return SearchResult(name, fluffle_candidates(result), failure_reason=result.failure_reason)
        if prepared is None:
            try:
                prepared = await self.fluffle.prepare(original)
            except (Image.DecompressionBombError, MemoryError):
                return SearchResult(name, [], failure_reason="image_too_large")
            except (OSError, ValueError):
                return SearchResult(name, [], failure_reason="invalid_image")
        return await self.providers.run(name, original, prepared)

    async def enrich(self, candidate):
        """Replace indexed e621 credits with the live post's artist tags (authoritative, may be empty)."""
        if not self.metadata_enabled() or candidate.platform != "e621":
            return candidate
        key = post_identity(candidate.url)
        if not key or key[0] != "e621":
            return candidate
        post = await self.providers.e621_post(key[1])
        tags = post.get("tags")
        artists = credit_names(artist_names(tags.get("artist") if isinstance(tags, dict) else None))
        sources = post.get("sources")
        sources = sources if isinstance(sources, list) else []
        return replace(candidate, artists=artists, evidence="artist_tags" if artists else "unknown",
                       original_urls=tuple(dict.fromkeys((*candidate.original_urls, *(
                           url for url in sources if safe_url(url))))))

    @staticmethod
    def _label(candidate):
        # Fluffle and FuzzySearch copy e621 tags into their own index; the copy can be stale.
        if (candidate.platform == "e621" and candidate.evidence == "artist_tags"
                and candidate.provider in INDEXED_TAG_PROVIDERS):
            return replace(candidate, evidence="indexed_tags")
        return candidate

    @staticmethod
    def _should_enrich(candidate):
        if candidate.platform != "e621":
            return False
        if candidate.match == "exact":
            return candidate.provider != "Fluffle" or candidate.match in ACCEPTED_MATCHES
        return candidate.provider == "FuzzySearch" and candidate.match == "hash_match"

    def decide(self, candidates):
        """Choose an artist credit, or explain why none is safe (Decision.reason)."""
        candidates = [sanitize_candidate(item) for item in candidates]
        eligible = [item for item in candidates
                    if item.provider != "Fluffle" or item.match in ACCEPTED_MATCHES]
        exact = [item for item in eligible if item.match == "exact" and item.artists]
        trusted = [item for item in exact if item.evidence in TRUSTED_EVIDENCE]
        normalize = self.store.aliases if self.store else lambda name: {identity(name)}

        def names(candidate):
            resolved = [normalize(name) for name in candidate.artists]
            if any(len(options) != 1 for options in resolved):
                return None
            return {next(iter(options)) for options in resolved}

        def same_artists(left, right):
            left_names = names(left)
            return left_names is not None and left_names == names(right)

        # An experimental provider's perceptual match alone is insufficient. Require an
        # independent SauceNAO match on the same post (site + post id) and live e621 tags.
        for item in candidates:
            if not (item.provider == "FuzzySearch" and item.match == "hash_match"
                    and item.evidence == "artist_tags" and item.artists):
                continue
            key = post_identity(item.url)
            if key and key[0] != "url" and any(
                    other.provider == "SauceNAO" and other.match == "high_similarity"
                    and post_identity(other.url) == key for other in candidates):
                trusted.append(replace(item, match="exact"))

        # A post published by a registered artist account is trusted on its own.
        if self.store:
            for item in exact:
                if item.evidence in TRUSTED_EVIDENCE:
                    continue
                if verified := self.store.verified_original_url(item.url, item.artists):
                    trusted.append(replace(item, url=verified, platform=urlsplit(verified).hostname,
                                           evidence="verified_original"))

        if not trusted:
            logger.debug("Artist decision deferred reason=insufficient_artist_evidence "
                         "eligible_candidates=%s exact_with_artist=%s", len(eligible), len(exact))
            return Decision(None, "insufficient_artist_evidence")
        if any(names(item) is None for item in trusted):
            logger.debug("Artist decision deferred reason=ambiguous_alias trusted_candidates=%s", len(trusted))
            return Decision(None, "ambiguous_alias")
        if any(not same_artists(trusted[0], item) for item in trusted[1:]):
            logger.debug("Artist decision deferred reason=conflicting_artist_sets trusted_candidates=%s",
                         len(trusted))
            return Decision(None, "conflicting_artist_sets")
        # Uploader names from other platforms may corroborate but never veto a trusted credit.
        disagreeing = sum(1 for item in exact if item.evidence not in TRUSTED_EVIDENCE
                          and not same_artists(trusted[0], item))
        if disagreeing:
            logger.debug("Untrusted uploader names differ from the trusted credit count=%s", disagreeing)
        for item in trusted:
            if item.evidence == "verified_original":
                return Decision(item, "verified_original")
        if self.store:
            for item in trusted:
                original_urls = (*item.original_urls, *(
                    match.url for match in eligible if match.match in {"exact", "full_image"}
                ))
                for url in original_urls:
                    if verified := self.store.verified_original_url(url, item.artists):
                        return Decision(replace(item, url=verified, platform=urlsplit(verified).hostname,
                                                evidence="verified_original"), "verified_original")
        return Decision(trusted[0], "artist_tags")

    def select(self, candidates):
        return self.decide(candidates).source

    @staticmethod
    def corroborated_link(item, candidates):
        """Whether an independent (non-Fluffle) provider matched the same post as item."""
        key = post_identity(item.url)
        return key is not None and any(
            other.provider != "Fluffle" and other.match in CORROBORATING_MATCHES
            and post_identity(other.url) == key for other in candidates)

    @staticmethod
    def link_decision(candidates):
        """Choose a bare Fluffle source link: exact on its own, other tiers only when corroborated."""
        eligible = [item for item in candidates
                    if item.provider == "Fluffle" and item.match in ACCEPTED_MATCHES]
        if not eligible:
            return Decision(None, "no_source_link")
        exact = [item for item in eligible if item.match == "exact"]
        pool = exact or [item for item in eligible if AttributionPipeline.corroborated_link(item, candidates)]
        if not pool:
            return Decision(None, "uncorroborated_link")
        allowed = [item for item in pool if publishable_url(item.url, item.platform)]
        if not allowed:
            return Decision(None, "host_not_allowed")
        best = min(allowed, key=lambda item: fluffle_rank(item.match, item.platform, item.score))
        return Decision(replace(best, artists=(), platform=fluffle_display_name(best.platform),
                                evidence="source_link"), "source_link" if exact else "corroborated_link")

    @staticmethod
    def select_source_link(candidates):
        return AttributionPipeline.link_decision(candidates).source

    def _metadata_pending(self, candidates, failures):
        """An e621 credit could not be confirmed only because live metadata failed transiently."""
        # Unconfirmed: indexed Fluffle/FuzzySearch tags, or an IQDB hit that carries no artists yet.
        # A successful lookup sets evidence to artist_tags (with artists) or unknown.
        # Here our own limiter counts too: without the live lookup the post could only get a bare link.
        reason = failures.get("e621 metadata")
        return (is_transient_failure(reason) or is_self_limited(reason)) and any(
            self._should_enrich(item) and item.evidence != "unknown"
            and not (item.evidence in TRUSTED_EVIDENCE and item.artists) for item in candidates)

    async def collect(self, name, original, prepared):
        started = time.monotonic()
        result = await self.lookup(name, original, prepared)
        candidates, failures = [], {}
        if result.failure_reason:
            failures[result.provider] = result.failure_reason
        for candidate in result.candidates:
            candidate = self._label(candidate)
            if self._should_enrich(candidate):
                try:
                    candidate = await self.enrich(candidate)
                except (ProviderError, aiohttp.ClientError, TimeoutError, ValueError, KeyError, TypeError) as error:
                    reason = str(error) if isinstance(error, ProviderError) else error_details(error)
                    logger.debug("e621 metadata lookup failed (%s)", reason)
                    failures["e621 metadata"] = metadata_failure_reason(error)
            candidates.append(candidate)
        tiers = ("exact", "tossup", "alternative", "unlikely", "hash_match", "high_similarity",
                 "similar", "iqdb_review", "full_image")
        counts = Counter(item.match if item.match in tiers else "other" for item in candidates)
        logger.debug("%s results candidates=%s tiers=%s failures=%s elapsed_seconds=%.3f",
                     name, len(candidates), dict(counts), failures, time.monotonic() - started)
        return candidates, failures

    async def search(self, original, unique_id=None, *, dry_run=False, collect=None):
        digest = hashlib.sha256(original).hexdigest()
        if not dry_run and self.store:
            known = None
            try:
                known = self.store.known(digest=digest)
            except sqlite3.Error as error:
                logger.warning("Verified cache lookup failed (%s)", error_details(error))
            if known:
                try:
                    fingerprint = await asyncio.to_thread(perceptual_hash, original)
                    self.store.remember(digest, fingerprint, known, unique_id)
                except (OSError, ValueError, MemoryError, Image.DecompressionBombError, sqlite3.Error) as error:
                    logger.debug("Verified cache refresh failed (%s)", error_details(error))
                logger.debug("Verified attribution cache hit by image fingerprint")
                return Outcome(known, [], {}, [], "verified_cache")
        candidates, failures = [], {}
        try:
            prepared = await self.fluffle.prepare(original)
        except (Image.DecompressionBombError, MemoryError) as error:
            # Permanent for this image: the caller records a skip instead of dropping the post.
            logger.warning("Image rejected before search reason=image_too_large (%s)", error_details(error))
            return Outcome(None, [], {"image": "image_too_large"}, [], "image_too_large")
        except (OSError, ValueError) as error:
            logger.debug("Image preparation failed (%s)", error_details(error))
            return Outcome(None, [], {"image": "invalid_image"}, [], "invalid_image")
        logger.debug("Image prepared original_bytes=%s search_bytes=%s dry_run=%s",
                     len(original), len(prepared), dry_run)
        collect = collect or self.collect
        decision = Decision(None, "no_candidates")
        searched = []
        for stage in SEARCH_STAGES:
            names = [name for name in stage if name == "Fluffle" or name.casefold() in self.providers.enabled]
            if not names:
                continue
            logger.debug("Starting provider stage providers=%s", ", ".join(names))
            searched.extend(names)
            results = await asyncio.gather(*(collect(name, original, prepared) for name in names))
            for found, errors in results:
                candidates.extend(found)
                failures.update(errors)
            try:
                decision = self.decide(candidates)
            except sqlite3.Error as error:
                logger.warning("Attribution store unavailable during selection (%s)", error_details(error))
                failures["store"] = "store_error"
                return Outcome(None, candidates, failures, [], "store_error", tuple(searched))
            if decision.source:
                if not is_publishable(decision.source):
                    logger.info("Attribution held for review reason=host_not_allowed")
                    return Outcome(None, candidates, failures,
                                   ["Selected source is not on an allowed host"], "host_not_allowed", tuple(searched))
                return Outcome(decision.source, candidates, failures, [], decision.reason, tuple(searched))
        if decision.reason in {"conflicting_artist_sets", "ambiguous_alias"}:
            # Disagreeing evidence goes to a human, never to a bare-link auto-edit.
            logger.info("Attribution deferred to review reason=%s", decision.reason)
            return Outcome(None, candidates, failures, [f"Artist decision deferred: {decision.reason}"],
                           decision.reason, tuple(searched))
        if self._metadata_pending(candidates, failures):
            logger.info("Attribution deferred reason=metadata_pending")
            return Outcome(None, candidates, failures, [], "metadata_pending", tuple(searched))
        link = self.link_decision(candidates)
        if link.source:
            return Outcome(link.source, candidates, failures, [], link.reason, tuple(searched))
        if link.reason in REVIEW_REASONS:
            logger.info("Source link held for review reason=%s", link.reason)
        reason = link.reason if link.reason in REVIEW_REASONS else decision.reason
        leads = await read_signature(original) if config.OCR_ENABLED else []
        if self.store:
            handles = {identity(lead) for lead in leads if lead.startswith("@")}
            try:
                for row in self.store.artist_accounts():
                    if handles.intersection({identity(row["name"]), identity(row["alias"])}):
                        leads.append(f"Registered artist: {row['name']} ({row['account']})")
            except sqlite3.Error as error:
                logger.debug("Registered artist lookup failed (%s)", error_details(error))
            try:
                fingerprint = await asyncio.to_thread(perceptual_hash, original)
                for item in self.store.similar(fingerprint):
                    leads.append(f"Similar verified image: {item.url}")
            except (OSError, ValueError, MemoryError, Image.DecompressionBombError, sqlite3.Error):
                pass
        return Outcome(None, candidates, failures, leads, reason, tuple(searched))


def signature_leads(text):
    """Extract review leads from OCR text: URLs and @handles of 3+ characters that are not emails."""
    urls = _URL.findall(text)
    handles = []
    for handle in _HANDLE.findall(text):
        handle = handle.rstrip(".-")
        if len(handle) >= 3:
            handles.append("@" + handle)
    return list(dict.fromkeys([*urls, *handles]))[:20]


async def read_signature(image):
    executable = shutil.which("tesseract")
    if not executable:
        logger.debug("OCR skipped reason=tesseract_unavailable")
        return []
    try:
        payload = await asyncio.to_thread(edge_image, image)
    except (OSError, ValueError, MemoryError, Image.DecompressionBombError):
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
    leads = signature_leads(output.decode(errors="replace"))
    logger.debug("OCR completed leads=%s", len(leads))
    return leads


def edge_image(data):
    with _reduced_image(data, OCR_DECODE_SIDE) as original:
        image = original.convert("L")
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
