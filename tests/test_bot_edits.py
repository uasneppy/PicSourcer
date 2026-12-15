"""Caption edits: rebuild from the stored snapshot after a restart, classify every edit failure (CR-01, CR-05, WR-04)."""
import time

import pytest
from telegram import InlineKeyboardMarkup
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TimedOut

import bot as botmod
from attribution import AttributionStore, EDIT_RETRY_DELAYS, Outcome
from test_bot_support import (CAPTION, CHANNEL, CHANNEL_ID, POST, SOURCE, FakeBot, FakePipeline, admin_update,
                              context, db_path, image, make_bot, make_due, make_message, monitored, store)  # noqa: F401


def intake_snapshot(store, message=None):
    message = message or make_message()
    assert store.begin(POST, "file-1", "uniq-1", **botmod.SourceBot.snapshot_fields(message))
    return message


def restart(store, db_path):
    """Simulate a process restart: new store connection, new bot, nothing kept in memory."""
    store.db.close()
    reopened = AttributionStore(path=db_path)
    return reopened, make_bot(reopened)


async def test_retry_edits_from_snapshot_after_restart(store, db_path, monitored):
    intake_snapshot(store)
    store.set_pending(POST, SOURCE)
    store, bot = restart(store, db_path)
    try:
        assert bot.review_messages == {}
        job = make_due(store)
        fake = FakeBot()
        await bot.retry_job(fake, job)
        assert len(fake.edits) == 1
        edit = fake.edits[0]
        assert edit["chat_id"] == CHANNEL_ID and edit["message_id"] == 42
        assert edit["caption"] == CAPTION + "\n\nby artist"
        # WR-04: the inline keyboard and show_caption_above_media are sent back unchanged.
        assert isinstance(edit["reply_markup"], InlineKeyboardMarkup)
        assert edit["reply_markup"].inline_keyboard[0][0].url == "https://example.org/shop"
        assert edit["show_caption_above_media"] is True
        # Original entity kept; new ones at the UTF-16 offset ("Hello 🦊" = 8 units + 2 newlines).
        types = [(entity.type, entity.offset) for entity in edit["caption_entities"]]
        assert types == [("bold", 0), ("bold", 10), ("text_link", 10)]
        assert store.job(POST) is None and store.is_edited(POST)
    finally:
        store.db.close()


async def test_live_message_fast_path_keeps_keyboard(store, monitored, image):
    message = make_message()
    bot = make_bot(store, FakePipeline(Outcome(SOURCE, [], {}, [], "artist_tags")))
    fake = FakeBot()
    await bot.handle_channel_post(botmod.Update(update_id=1, channel_post=message), context(fake))
    assert len(fake.edits) == 1
    assert fake.edits[0]["reply_markup"] == message.reply_markup
    assert store.is_edited(POST) and store.job(POST) is None


async def test_job_without_snapshot_goes_to_review_instead_of_editing(store, monitored):
    # A row created by an older release has no snapshot and no live message after restart.
    store.record_post(POST, "file-1", "uniq-1")
    store.queue(POST, "file-1", "uniq-1", Outcome(None, [], {}, []))
    store.set_pending(POST, SOURCE)
    bot = make_bot(store)
    fake = FakeBot()
    await bot.retry_job(fake, make_due(store))
    assert fake.edits == []
    assert store.job(POST)["state"] == "review"


async def test_stale_snapshot_after_long_outage_is_not_used(store, monitored):
    intake_snapshot(store)
    store.set_pending(POST, SOURCE)
    with store.db:
        store.db.execute("UPDATE jobs SET snapshot_at=? WHERE post_id=?", (time.time() - 60, POST))
    store.set_setting(botmod.HEARTBEAT_KEY, time.time() - 30 * 3600)
    bot = make_bot(store)
    bot.prepare_startup()
    assert bot.snapshot_valid_after > 0
    fake = FakeBot()
    await bot.retry_job(fake, make_due(store))
    assert fake.edits == []
    assert store.job(POST)["state"] == "review"
    # The decision survives a further restart.
    assert make_bot(store).snapshot_valid_after == pytest.approx(bot.snapshot_valid_after)


async def test_short_outage_keeps_snapshots_usable(store, monitored):
    intake_snapshot(store)
    store.set_pending(POST, SOURCE)
    store.set_setting(botmod.HEARTBEAT_KEY, time.time() - 600)
    bot = make_bot(store)
    bot.prepare_startup()
    fake = FakeBot()
    await bot.retry_job(fake, make_due(store))
    assert len(fake.edits) == 1 and store.is_edited(POST)


@pytest.mark.parametrize("error, state, notified", [
    (RetryAfter(30), "apply_pending", False),
    (TimedOut(), "apply_pending", False),
    (NetworkError("Bad Gateway"), "apply_pending", False),
    (BadRequest("Message to edit not found"), "gone", False),
    (BadRequest("MESSAGE_ID_INVALID"), "gone", False),
    (BadRequest("MESSAGE_CAPTION_TOO_LONG"), "too_long", True),
    (Forbidden("bot is not a member of the channel chat"), "review", True),
    (BadRequest("Can't parse entities"), "review", True),
])
async def test_edit_failure_kinds_route_through_store(store, monitored, error, state, notified, monkeypatch):
    intake_snapshot(store)
    store.set_pending(POST, SOURCE)
    bot = make_bot(store)
    monkeypatch.setattr(botmod, "ADMIN_ID", 1)
    bot.review_chat = "1"
    fake = FakeBot()
    fake.edit_errors.append(error)
    await bot.retry_job(fake, make_due(store))
    job = store.job(POST)
    assert job["state"] == state
    assert (len(fake.sent) == 1) is notified
    if state == "apply_pending":
        assert job["due"] >= time.time() + EDIT_RETRY_DELAYS[0] - 5
        assert job["edit_attempts"] == 1
    if isinstance(error, RetryAfter):
        assert job["due"] >= time.time() + 30


async def test_not_modified_counts_as_success(store, monitored):
    intake_snapshot(store)
    store.set_pending(POST, SOURCE)
    bot = make_bot(store)
    fake = FakeBot()
    fake.edit_errors.append(BadRequest("Message is not modified: specified new message content is the same"))
    await bot.retry_job(fake, make_due(store))
    assert store.job(POST) is None and store.is_edited(POST)


async def test_deleted_post_never_notifies_admin(store, monitored, image, monkeypatch):
    monkeypatch.setattr(botmod, "ADMIN_ID", 1)
    bot = make_bot(store, FakePipeline(Outcome(SOURCE, [], {}, [], "artist_tags")))
    bot.review_chat = "1"
    fake = FakeBot()
    fake.edit_errors.append(BadRequest("Message to edit not found"))
    await bot.handle_channel_post(botmod.Update(update_id=1, channel_post=make_message()), context(fake))
    assert store.job(POST)["state"] == "gone"
    assert fake.sent == []
    assert POST not in bot.review_messages
    assert store.pending_reviews() == []
    # The retry loop never picks it up again.
    assert store.due_jobs([CHANNEL]) == []


async def test_transient_edit_failure_is_retried_then_applied(store, monitored, image):
    bot = make_bot(store, FakePipeline(Outcome(SOURCE, [], {}, [], "artist_tags")))
    fake = FakeBot()
    fake.edit_errors.append(TimedOut())
    await bot.handle_channel_post(botmod.Update(update_id=1, channel_post=make_message()), context(fake))
    assert store.job(POST)["state"] == "apply_pending"
    assert store.pending_reviews() == []
    pipeline_calls = bot.search_pipeline.calls
    await bot.retry_job(fake, make_due(store))
    # apply_pending applies the stored decision without searching again.
    assert bot.search_pipeline.calls == pipeline_calls
    assert len(fake.edits) == 2 and store.is_edited(POST)


async def test_too_long_caption_with_emoji_is_too_long_not_failed(store, monitored, image):
    caption = "a" * 980 + "🦊" * 20
    bot = make_bot(store, FakePipeline(Outcome(SOURCE, [], {}, [], "artist_tags")))
    fake = FakeBot()
    await bot.handle_channel_post(botmod.Update(update_id=1, channel_post=make_message(caption=caption,
                                                                                      entities=())),
                                  context(fake))
    assert fake.edits == []
    assert store.job(POST)["state"] == "too_long"


async def test_verify_source_without_snapshot_does_not_claim_pending(store, monitored, image):
    store.record_post(POST, "file-1", "uniq-1")
    store.queue(POST, "file-1", "uniq-1", Outcome(None, [], {}, ["lead"]))
    bot = make_bot(store)
    fake = FakeBot()
    update = admin_update()
    await bot.verify_source(update, context(fake, POST, "uniq-1", "https://x.com/a/status/1", "Some", "Artist"))
    reply = update.message.replies[0][0]
    assert "NOT updated" in reply and "pending" not in reply.lower()
    assert fake.edits == []
    assert store.job(POST)["state"] == "review"
    assert store.pending_source(POST).provider == "admin"


async def test_verify_source_after_restart_edits_from_snapshot(store, db_path, monitored, image):
    intake_snapshot(store)
    store.queue(POST, "file-1", "uniq-1", Outcome(None, [], {}, ["lead"]))
    store, bot = restart(store, db_path)
    try:
        fake = FakeBot()
        update = admin_update()
        await bot.verify_source(update, context(fake, POST, "uniq-1", "https://x.com/a/status/1", "Some", "Artist"))
        assert update.message.replies[0][0] == "Verified source saved and caption updated."
        assert fake.edits[0]["caption"] == CAPTION + "\n\nby Some Artist"
        assert store.is_edited(POST)
    finally:
        store.db.close()


async def test_verify_source_while_paused_is_applied_after_resume(store, monitored, image):
    intake_snapshot(store)
    store.queue(POST, "file-1", "uniq-1", Outcome(None, [], {}, ["lead"]))
    bot = make_bot(store)
    bot.is_paused = True
    fake = FakeBot()
    update = admin_update()
    await bot.verify_source(update, context(fake, POST, "uniq-1", "https://x.com/a/status/1", "Some", "Artist"))
    assert "after /pause off" in update.message.replies[0][0]
    assert fake.edits == [] and store.job(POST)["state"] == "apply_pending"
    bot.is_paused = False
    make_due(store)
    await bot.retry_round(fake)
    assert len(fake.edits) == 1 and store.is_edited(POST)


async def test_verify_source_rejects_malformed_post_id(store, monitored, image):
    bot = make_bot(store)
    update = admin_update()
    await bot.verify_source(update, context(FakeBot(), "abc:1", "uniq-1", "https://x.com/a/status/1", "A"))
    assert update.message.replies[0][0].startswith("Usage:")
