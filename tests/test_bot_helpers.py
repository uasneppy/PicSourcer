"""Pure helpers in bot.py: Telegram error classification, caption composition, auto-publish gate."""
from datetime import timedelta

import pytest
from telegram import MessageEntity
from telegram.error import BadRequest, ChatMigrated, Forbidden, NetworkError, RetryAfter, TimedOut

import bot as botmod
from bot import auto_publishable, classify_telegram_error, compose_caption
from providers import Candidate
from utils import utf16_len


@pytest.mark.parametrize("error, expected", [
    (RetryAfter(17), ("retry", 17)),
    (TimedOut(), ("retry", None)),
    (NetworkError("Bad Gateway"), ("retry", None)),
    (NetworkError("Internal Server Error (500)"), ("retry", None)),
    (TimeoutError(), ("retry", None)),
    (BadRequest("Message is not modified: specified new message content is the same"), ("not_modified", None)),
    (BadRequest("Message to edit not found"), ("gone", None)),
    (BadRequest("MESSAGE_ID_INVALID"), ("gone", None)),
    (BadRequest("MESSAGE_CAPTION_TOO_LONG"), ("too_long", None)),
    (BadRequest("Bad Request: not enough rights to edit the message"), ("forbidden", None)),
    (BadRequest("Can't parse entities: unsupported start tag"), ("failed", None)),
    (Forbidden("bot was kicked from the channel chat"), ("forbidden", None)),
    (ChatMigrated(-1009876543210), ("forbidden", None)),
    (ValueError("anything else"), ("failed", None)),
])
def test_classify_telegram_error(error, expected):
    kind, retry_after = classify_telegram_error(error)
    if isinstance(error, RetryAfter):
        # PTB may expose retry_after as int or timedelta depending on its settings.
        value = retry_after.total_seconds() if isinstance(retry_after, timedelta) else retry_after
        assert (kind, value) == ("retry", 17)
    else:
        assert (kind, retry_after) == expected


def test_bad_request_is_classified_before_network_error():
    # BadRequest subclasses NetworkError; a deleted post must not be retried as a network failure.
    assert issubclass(BadRequest, NetworkError)
    assert classify_telegram_error(BadRequest("Message to edit not found"))[0] == "gone"


def test_compose_caption_uses_utf16_offsets():
    source = {"author_nickname": "Artist", "source_name": "e621", "source_url": "https://e621.net/posts/7"}
    caption, entities = compose_caption("🦊🦊 fox", (MessageEntity("bold", 0, 4),), source)
    assert caption == "🦊🦊 fox\n\nby Artist"
    bold, link = entities[-2:]
    # Each fox emoji is 2 UTF-16 units: 4 + " fox" (4) + "\n\n" (2) = 10.
    assert bold.offset == link.offset == 10 == utf16_len("🦊🦊 fox\n\n")
    assert bold.length == link.length == len("by Artist")
    assert link.url == "https://e621.net/posts/7"
    assert entities[0].type == "bold" and entities[0].length == 4


def test_compose_caption_limit_counts_utf16_units():
    source = {"author_nickname": "Artist", "source_name": "e621", "source_url": "https://e621.net/posts/7"}
    credit = "\n\nby Artist"
    # 1000 code points but 1020 UTF-16 units: fits by code points, not by Telegram's count.
    original = "a" * 980 + "🦊" * 20
    assert len(original + credit) <= botmod.CAPTION_LIMIT < utf16_len(original + credit)
    assert compose_caption(original, (), source) is None
    fitting = "a" * (botmod.CAPTION_LIMIT - utf16_len(credit))
    assert compose_caption(fitting, (), source)[0] == fitting + credit


def test_compose_caption_without_artist_uses_platform_link():
    source = {"author_nickname": "", "source_name": "Bluesky", "source_url": "https://bsky.app/profile/a/post/b",
              "platform_key": "bluesky"}
    caption, _ = compose_caption("", (), source)
    # The dead "Автор на Bluesky" branch is gone; README documents "on Bluesky".
    assert caption == "on Bluesky"


@pytest.mark.parametrize("candidate, reason, expected", [
    (Candidate("admin", "https://example.org/x", "Source", "exact", ("A",), "verified_original"), None, True),
    (Candidate("Fluffle", "https://e621.net/posts/7", "e621", "exact", ("A",), "artist_tags"), "artist_tags", True),
    (Candidate("Fluffle", "https://e621.net/posts/7", "e621", "exact", (), "source_link"), "source_link", True),
    (Candidate("Fluffle", "https://e621.net/posts/7", "e621", "tossup", (), "source_link"), "corroborated_link", True),
    # Weak evidence never auto-publishes.
    (Candidate("Fluffle", "https://e621.net/posts/7", "e621", "tossup", (), "source_link"), "source_link", False),
    (Candidate("Fluffle", "https://e621.net/posts/7", "e621", "exact", ("A",), "indexed_tags"), None, False),
    (Candidate("e621 IQDB", "https://e621.net/posts/7", "e621", "iqdb_review", ("A",), "artist_tags"), None, False),
    (Candidate("Fluffle", "https://e621.net/posts/7", "e621", "exact", ("conditional_dnp",), "artist_tags"),
     None, False),
    (Candidate("Google", "https://evil.example/x", "evil.example", "exact", ("A",), "artist_tags"), None, False),
    (None, None, False),
])
def test_auto_publishable(candidate, reason, expected):
    assert auto_publishable(candidate, reason) is expected
