import json
import logging
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import List

from dotenv import load_dotenv

# Load environment variables
load_dotenv()

# Problems found while parsing the environment. config.py cannot import logger.py
# (logger imports config), so they are collected here and logged once at startup
# by log_effective_settings(). Entries never contain raw environment values.
CONFIG_WARNINGS: List[str] = []

_TRUE_VALUES = {"1", "true", "yes", "on"}
_FALSE_VALUES = {"0", "false", "no", "off"}


def env_int(name, default, lo, hi, *, environ=None, warnings=None):
    """Read a bounded integer, falling back to the default on empty or invalid input."""
    environ = os.environ if environ is None else environ
    warnings = CONFIG_WARNINGS if warnings is None else warnings
    raw = str(environ.get(name, "")).strip()
    if not raw:
        return default
    try:
        value = int(raw, 10)
    except ValueError:
        warnings.append(f"{name} is not an integer; using default={default}")
        return default
    clamped = max(lo, min(hi, value))
    if clamped != value:
        warnings.append(f"{name} is outside {lo}..{hi}; using {clamped}")
    return clamped


def env_bool(name, default, *, environ=None, warnings=None):
    """Read a boolean that accepts 1/true/yes/on and 0/false/no/off in any letter case."""
    environ = os.environ if environ is None else environ
    warnings = CONFIG_WARNINGS if warnings is None else warnings
    raw = str(environ.get(name, "")).strip().lower()
    if not raw:
        return default
    if raw in _TRUE_VALUES:
        return True
    if raw in _FALSE_VALUES:
        return False
    warnings.append(f"{name} is not a recognised boolean; using default={default}")
    return default


def parse_log_level(raw, default="DEBUG", *, warnings=None):
    """Return an upper-case logging level name; unknown names fall back to the default."""
    warnings = CONFIG_WARNINGS if warnings is None else warnings
    value = str(raw or "").strip().upper()
    if not value:
        return default
    if value == "WARN":
        value = "WARNING"
    if isinstance(logging.getLevelName(value), int):
        return value
    warnings.append(f"LOG_LEVEL is not a known level; using {default}")
    return default


# ==============================================================================
# Directories
# ==============================================================================

DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)

LOGS_DIR = DATA_DIR / "logs"
LOGS_DIR.mkdir(parents=True, exist_ok=True)

# ==============================================================================
# Telegram Bot
# ==============================================================================

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")

try:
    # Telegram user IDs have at most 52 significant bits.
    admin_id = int(os.getenv("ADMIN_ID", ""), 10)
    ADMIN_ID = admin_id if 0 < admin_id < 2**52 else None
except ValueError:
    ADMIN_ID = None

# Telegram counts caption length in UTF-16 code units (see utils.utf16_len).
CAPTION_LIMIT = 1024

# ==============================================================================
# Persistent Files
# ==============================================================================

CHANNELS_FILE = DATA_DIR / "monitored_channels.json"

# Legacy JSON blacklist of edited posts written by bot.py before the SQLite
# edited_posts table existed. AttributionStore imports it (idempotently) on start.
EDITED_POSTS_FILE = DATA_DIR / "edited_posts.json"

# ==============================================================================
# Logging
# ==============================================================================

# Case-insensitive; an unknown name falls back to DEBUG instead of crashing at import.
LOG_LEVEL = parse_log_level(os.getenv("LOG_LEVEL", "DEBUG"))

LOG_FORMAT = (
    "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)

# ==============================================================================
# Image Processing
# ==============================================================================

# The Bot API's getFile download limit is 20 MB; larger files cannot be fetched at all.
MAX_FILE_SIZE = 20 * 1024 * 1024

# Images with more pixels than this are rejected from the header, before any decode,
# so a small but huge-dimension file cannot exhaust memory.
MAX_IMAGE_PIXELS = env_int("PICSOURCER_MAX_IMAGE_PIXELS", 40_000_000, 1_000_000, 178_000_000)

# Local OCR of signatures around the image edges (needs tesseract).
OCR_ENABLED = env_bool("PICSOURCER_OCR", False)

# ==============================================================================
# Fluffle Reverse-Image Search  (https://api.fluffle.xyz/v1/search)
# ==============================================================================
# Fluffle replaces both the old @FindFurryPicBot MTProto search and the per-site
# scraping: a single request returns the source URL, platform and artist credits.

# Fluffle requires every client to identify itself with a descriptive User-Agent
# of the form "applicationName/applicationVersion (by yourName on somePlatform)".
FLUFFLE_API_URL = os.getenv("FLUFFLE_API_URL", "https://api.fluffle.xyz/v1/search")
FLUFFLE_USER_AGENT = os.getenv(
    "FLUFFLE_USER_AGENT",
    "PicSourcer/2.0 (by uasneppy on GitHub)",
)

# Furry art is predominantly adult, so include NSFW results by default — otherwise
# most posts return no match. Fluffle also treats every Twitter/Bluesky result as
# explicit, so those need this enabled too.
FLUFFLE_INCLUDE_NSFW = env_bool("FLUFFLE_INCLUDE_NSFW", True)

# Number of candidate matches Fluffle should return (Fluffle accepts 8–32).
FLUFFLE_LIMIT = env_int("FLUFFLE_LIMIT", 32, 8, 32)

# Restrict the search to specific platforms (comma-separated). Empty = search all.
# Valid names: "Fur Affinity", "Twitter", "e621", "Weasyl", "Furry Network",
#              "DeviantArt", "Inkbunny", "Bluesky"
FLUFFLE_PLATFORMS = [
    p.strip() for p in os.getenv("FLUFFLE_PLATFORMS", "").split(",") if p.strip()
]

# Network timeout (seconds) for a single Fluffle request. 0 would mean "no timeout"
# in aiohttp, so the value is bounded.
FLUFFLE_TIMEOUT = env_int("FLUFFLE_TIMEOUT", 30, 5, 120)

# Longest edge (px) an image is resized to before uploading to Fluffle. Keeps the
# payload comfortably under Fluffle's 4 MiB / 16 MP limits and speeds up matching.
FLUFFLE_MAX_DIMENSION = env_int("FLUFFLE_MAX_DIMENSION", 2048, 256, 4096)

# Live e621 post metadata is authoritative for e621 artist credits. Credits indexed
# by Fluffle/FuzzySearch are only trusted after this lookup confirms them, so it is
# on by default (one GET per exact e621 hit). Listing "e621 metadata" in
# PICSOURCER_PROVIDERS also enables it.
E621_METADATA_ENABLED = env_bool("PICSOURCER_E621_METADATA", True)

# ------------------------------------------------------------------------------
# Result selection
# ------------------------------------------------------------------------------

# Fluffle grades each result by confidence. The list also defines preference
# (best first). Compared case-insensitively (Fluffle returns e.g.
# "exact"/"tossUp"/"alternative"/"unlikely"), so keep these lowercase.
MATCH_ORDER = ["exact", "tossup", "alternative", "unlikely"]


def parse_accepted_matches(raw, *, warnings=None):
    """Parse FLUFFLE_ACCEPTED_MATCHES into known tiers; empty or invalid input means {"exact"}."""
    warnings = CONFIG_WARNINGS if warnings is None else warnings
    tokens = {re.sub(r"[\s_\-]+", "", token.lower())
              for token in re.split(r"[,;|\s]+", str(raw or "")) if token.strip()}
    accepted = tokens & set(MATCH_ORDER)
    if tokens - accepted:
        warnings.append("FLUFFLE_ACCEPTED_MATCHES contains unknown tiers; they are ignored")
    if not accepted:
        warnings.append("FLUFFLE_ACCEPTED_MATCHES has no valid tier; using exact")
        accepted = {"exact"}
    return accepted


# Tiers eligible for a Fluffle source link. Only "exact" is ever auto-applied on its
# own; any other accepted tier needs an independent provider to confirm the same
# post (attribution.select_source_link), otherwise it goes to admin review.
ACCEPTED_MATCHES = parse_accepted_matches(os.getenv("FLUFFLE_ACCEPTED_MATCHES", "exact,tossUp"))

# When several trusted results tie on confidence, prefer the platform with the
# richest / most reliable artist attribution. Lower number = higher priority.
# NOTE: Fluffle's response `platform` field uses camelCase machine names
# ("furAffinity", "deviantArt", ...). Keys here are normalised to
# lowercase-alphanumeric so casing/spacing never matters when looking them up.
PLATFORM_PRIORITY = {
    "e621": 0,
    "furaffinity": 1,
    "weasyl": 2,
    "inkbunny": 3,
    "furrynetwork": 4,
    "deviantart": 5,
    "twitter": 6,
    "bluesky": 7,
}

# Pretty, human-readable names for captions, keyed by the same normalised name.
PLATFORM_DISPLAY_NAMES = {
    "e621": "e621",
    "furaffinity": "Fur Affinity",
    "weasyl": "Weasyl",
    "inkbunny": "Inkbunny",
    "furrynetwork": "Furry Network",
    "deviantart": "DeviantArt",
    "twitter": "Twitter",
    "bluesky": "Bluesky",
}

# Hosts an automatically applied source link may point to, keyed by the same
# normalised platform name. A subdomain of a listed host also matches
# (www.furaffinity.net, artist.deviantart.com). When a candidate's platform is a
# key here, its URL must be on that platform's hosts; otherwise the URL must be on
# any listed host. IP literals, ports and other hosts are never auto-published
# (attribution.publishable_url); such matches go to admin review instead.
# Admin-verified sources (/verify_source) are exempt.
PLATFORM_HOSTS = {
    "e621": ("e621.net", "e926.net"),
    "furaffinity": ("furaffinity.net",),
    "twitter": ("x.com", "twitter.com"),
    "x": ("x.com", "twitter.com"),
    "bluesky": ("bsky.app",),
    "deviantart": ("deviantart.com",),
    "inkbunny": ("inkbunny.net",),
    "weasyl": ("weasyl.com",),
    "furrynetwork": ("furrynetwork.com",),
    "pixiv": ("pixiv.net",),
    "sofurry": ("sofurry.com",),
}
PUBLISHABLE_HOSTS = frozenset(host for hosts in PLATFORM_HOSTS.values() for host in hosts)

# e621 artist-category tags that are not real artist names — filtered out of
# credits. Matching is case-insensitive; a space-separated spelling of each tag is
# included because some providers return "unknown artist" instead of
# "unknown_artist". attribution.credit_names also drops any *_warning / *_dnp tag.
_META_ARTIST_TAGS = {
    "unknown_artist", "unknown_artist_signature", "anonymous_artist", "avoid_posting",
    "conditional_dnp", "third-party_edit", "third_party_edit", "sound_warning",
    "epilepsy_warning", "jumpscare_warning", "ai_generated", "ai_assisted",
    "stable_diffusion", "novelai", "midjourney", "artist_unknown", "unknown",
    "anonymous", "uncredited", "uncredited_artist", "unknown_colorist", "unknown_editor",
}
META_ARTIST_TAGS = _META_ARTIST_TAGS | {tag.replace("_", " ") for tag in _META_ARTIST_TAGS}

# ==============================================================================
# Channel Management
# ==============================================================================

_CHANNEL_ID = re.compile(r"-100\d{5,}")


class ChannelStateError(OSError):
    """The saved channel list could not be loaded, so writing it would lose data."""


def normalize_channels(values, *, warnings=None):
    """Strip, validate (-100 followed by digits) and de-duplicate channel IDs."""
    warnings = CONFIG_WARNINGS if warnings is None else warnings
    channels = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            warnings.append("Ignoring a monitored channel entry that is not a string or integer")
            continue
        channel = str(value).strip()
        if not channel:
            continue
        if not _CHANNEL_ID.fullmatch(channel):
            warnings.append("Ignoring a monitored channel entry that is not a -100… channel ID")
            continue
        channels.append(channel)
    return list(dict.fromkeys(channels))


def load_channels(path=None, environ=None, *, warnings=None):
    """Return (channels, error). error is None or a short code; on error the list is empty.

    Once the state file exists it is authoritative: an unreadable or malformed file
    never falls back to MONITORED_CHANNELS from the environment, because that list can
    contain channels the admin removed. An empty or whitespace-only file means no channels.
    """
    path = CHANNELS_FILE if path is None else Path(path)
    environ = os.environ if environ is None else environ
    warnings = CONFIG_WARNINGS if warnings is None else warnings
    if path.exists():
        try:
            text = path.read_text(encoding="utf-8")
            # An empty or whitespace-only file (e.g. touched, or the repository's "\n") holds no
            # channels and is safe to overwrite; only non-empty malformed content is refused.
            data = json.loads(text) if text.strip() else []
        except (OSError, ValueError) as error:
            warnings.append(f"Monitored channel file could not be read ({type(error).__name__}); "
                            "monitoring no channels and refusing to overwrite it")
            return [], "unreadable"
        if not isinstance(data, list):
            warnings.append("Monitored channel file is not a JSON list; "
                            "monitoring no channels and refusing to overwrite it")
            return [], "not_a_list"
        return normalize_channels(data, warnings=warnings), None
    return normalize_channels(str(environ.get("MONITORED_CHANNELS", "")).split(","),
                              warnings=warnings), None


def _load_channels() -> List[str]:
    channels, error = load_channels()
    _CHANNEL_STATE["load_error"] = error
    if error:
        # The logger is not available yet; never print exception text.
        sys.stderr.write(f"ERROR monitored channel state not loaded reason={error}\n")
    return channels


def write_json_atomic(path: Path, data) -> None:
    """Replace a state file only after its complete contents have been written."""
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False
        ) as handle:
            temporary_path = Path(handle.name)
            json.dump(data, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


_CHANNEL_STATE = {"load_error": None}
MONITORED_CHANNELS = _load_channels()


def channel_state_error():
    """Return the load error code of the channel file, or None when it loaded cleanly."""
    return _CHANNEL_STATE["load_error"]


def _check_channel_state():
    if _CHANNEL_STATE["load_error"]:
        raise ChannelStateError("monitored channel state was not loaded; refusing to overwrite it")


def is_monitored_channel(channel_id: str) -> bool:
    return str(channel_id).strip() in MONITORED_CHANNELS


def get_monitored_channels() -> List[str]:
    return MONITORED_CHANNELS.copy()


def add_monitored_channel(channel_id: str) -> None:
    channel_id = str(channel_id).strip()
    _check_channel_state()
    if channel_id not in MONITORED_CHANNELS:
        updated = [*MONITORED_CHANNELS, channel_id]
        write_json_atomic(CHANNELS_FILE, updated)
        MONITORED_CHANNELS[:] = updated


def remove_monitored_channel(channel_id: str) -> None:
    channel_id = str(channel_id).strip()
    _check_channel_state()
    if channel_id in MONITORED_CHANNELS:
        updated = [channel for channel in MONITORED_CHANNELS if channel != channel_id]
        write_json_atomic(CHANNELS_FILE, updated)
        MONITORED_CHANNELS[:] = updated


# ==============================================================================
# Startup report
# ==============================================================================

_SETTINGS_LOGGED = {"done": False}


def effective_settings():
    """Return the parsed, non-secret settings that change attribution behaviour."""
    return {
        "log_level": LOG_LEVEL,
        "fluffle_limit": FLUFFLE_LIMIT,
        "fluffle_timeout": FLUFFLE_TIMEOUT,
        "fluffle_max_dimension": FLUFFLE_MAX_DIMENSION,
        "fluffle_include_nsfw": FLUFFLE_INCLUDE_NSFW,
        "fluffle_platforms": len(FLUFFLE_PLATFORMS),
        "accepted_matches": ",".join(tier for tier in MATCH_ORDER if tier in ACCEPTED_MATCHES),
        "ocr": OCR_ENABLED,
        "e621_metadata": E621_METADATA_ENABLED,
        "max_file_bytes": MAX_FILE_SIZE,
        "max_image_pixels": MAX_IMAGE_PIXELS,
        "monitored_channels": len(MONITORED_CHANNELS),
        "channel_state_error": _CHANNEL_STATE["load_error"],
    }


def log_effective_settings(log=None, *, force=False):
    """Log the effective settings at INFO and any parse warnings, once per process."""
    if _SETTINGS_LOGGED["done"] and not force:
        return False
    if log is None:
        from logger import logger as log  # Imported lazily: logger.py imports config.
    _SETTINGS_LOGGED["done"] = True
    log.info("Effective settings %s",
             " ".join(f"{key}={value}" for key, value in effective_settings().items()))
    for warning in dict.fromkeys(CONFIG_WARNINGS):
        log.warning("Configuration: %s", warning)
    if _CHANNEL_STATE["load_error"]:
        log.error("Monitored channel file was not loaded reason=%s; no channel is monitored and "
                  "channel changes are refused until the file is fixed", _CHANNEL_STATE["load_error"])
    return True
