"""Final-wave regressions in bot.py: evidence kept across retries (CR-01), /verify_source keeps evidence
(WR-01), guarded skips (WR-02), Telegram-contact outage guard (WR-04), /list_channels state error (WR-06)
and the crash cap (WR-08)."""
import json
import time

import pytest
from telegram.error import TimedOut

import bot as botmod
import config
from attribution import MAX_JOB_CRASHES, Outcome
from providers import Candidate
from test_bot_support import (CHANNEL, POST, SOURCE, FakeBot, FakePipeline, admin_update, channel_update,
                              context, db_path, image, make_bot, make_due, make_message, monitored,
                              store)  # noqa: F401
from utils import ImageDownloadError

WEAK = Candidate("Google", "https://www.furaffinity.net/view/5/", "www.furaffinity.net", "full_image")


def notifying_bot(store, pipeline=None):
    bot = make_bot(store, pipeline)
    bot.review_chat = str(config.ADMIN_ID)
    return bot


def snapshot_job(store, post_id=POST):
    message = make_message()
    assert store.begin(post_id, "file-1", "uniq-1", **botmod.SourceBot.snapshot_fields(message))
    return store.job(post_id)


# ------------------------------------------------------------------ CR-01


async def test_weak_intake_evidence_survives_empty_retries_and_notifies(store, monitored, image):
    pipeline = FakePipeline(Outcome(None, [WEAK], {}, [], "no_candidates"))
    bot = notifying_bot(store, pipeline)
    fake = FakeBot()
    await bot.handle_channel_post(channel_update(make_message()), context(fake))
    assert store.job(POST)["state"] == "retry" and fake.sent == []

    pipeline.outcome = Outcome(None, [], {"Google": "http_403"}, [], "no_candidates")
    for expected_attempt in (1, 2):
        make_due(store)
        await bot.retry_round(fake)
        assert store.job(POST)["attempt"] == expected_attempt
    job = store.job(POST)
    assert job["state"] == "review" and job["due"] is None
    assert [item["url"] for item in json.loads(job["evidence"])["candidates"]] == [WEAK.url]
    assert fake.sent == [(config.ADMIN_ID, f"PicSourcer review available. Use /review_source {POST}")]


# ------------------------------------------------------------------ WR-01


async def test_verify_source_without_snapshot_keeps_provider_evidence(store, monitored, image):
    found = Candidate("SauceNAO", "https://e621.net/posts/9", "e621", "high_similarity", ("someone",), "uploader")
    store.record_post(POST, "file-1", "uniq-1")
    store.queue(POST, "file-1", "uniq-1", Outcome(None, [found], {}, ["@lead"]))
    bot = make_bot(store)
    update = admin_update()
    await bot.verify_source(update, context(FakeBot(), POST, "uniq-1", "https://x.com/a/status/1", "Some", "Artist"))
    assert "NOT updated" in update.message.replies[0][0]
    job = store.get_job(POST)
    assert job["state"] == "review" and job["pending_candidate"].provider == "admin"
    evidence = job["evidence_data"]
    assert evidence["source"]["url"] == "https://x.com/a/status/1"
    assert [item["url"] for item in evidence["candidates"]] == [found.url]
    assert evidence["leads"] == ["@lead"]


# ------------------------------------------------------------------ WR-02


def failing_download(action, code="bad_request"):
    async def download(file_id, bot):
        action()
        raise ImageDownloadError("bad", code=code)
    return download


async def test_retry_skip_cannot_overwrite_an_admin_decision(store, monitored, monkeypatch):
    snapshot_job(store)
    store.queue(POST, "file-1", "uniq-1", Outcome(None, [], {}, []))
    job = make_due(store)
    # /verify_source lands while the retry's download is in flight; the edit is deferred.
    monkeypatch.setattr(botmod, "download_image",
                        failing_download(lambda: store.set_pending(POST, SOURCE, delay=3600)))
    bot = make_bot(store)
    assert await bot.retry_search(FakeBot(), job, 0) is False
    row = store.job(POST)
    assert row["state"] == "apply_pending" and row["due"] is not None
    assert store.pending_source(POST) == SOURCE


async def test_retry_skip_does_not_recreate_a_job_dropped_by_an_owner_edit(store, monitored, monkeypatch):
    snapshot_job(store)
    store.queue(POST, "file-1", "uniq-1", Outcome(None, [], {}, []))
    job = make_due(store)
    monkeypatch.setattr(botmod, "download_image", failing_download(lambda: store.mark_edited(POST)))
    bot = make_bot(store)
    await bot.retry_search(FakeBot(), job, 0)
    assert store.job(POST) is None and store.is_edited(POST)


async def test_retry_permanent_outcome_is_skipped_only_if_unchanged(store, monitored, image):
    snapshot_job(store)
    store.queue(POST, "file-1", "uniq-1", Outcome(None, [], {}, []))
    job = make_due(store)
    bot = make_bot(store, FakePipeline(Outcome(None, [], {"image": "invalid_image"}, [], "invalid_image")))
    await bot.retry_search(FakeBot(), job, 0)
    assert store.job(POST)["state"] == "skipped" and store.job(POST)["last_error"] == "invalid_image"


async def test_intake_permission_failure_after_owner_edit_does_not_recreate_job(store, monitored, image):
    class EditDuringCheck(FakeBot):
        async def get_chat_member(self, *args, **kwargs):
            store.mark_edited(POST)  # the owner's edit is handled while the check is in flight
            raise TimedOut()

    bot = make_bot(store)
    await bot.handle_channel_post(channel_update(make_message()), context(EditDuringCheck()))
    assert store.job(POST) is None and store.is_edited(POST)


async def test_intake_skip_does_not_overwrite_a_decision_made_meanwhile(store, monitored, monkeypatch):
    async def download(file_id, bot):
        store.set_pending(POST, SOURCE, delay=3600)  # /verify_source decided during the download
        raise ImageDownloadError("bad", code="bad_request")

    monkeypatch.setattr(botmod, "download_image", download)
    bot = make_bot(store)
    await bot.handle_channel_post(channel_update(make_message()), context(FakeBot()))
    assert store.job(POST)["state"] == "apply_pending"


# ------------------------------------------------------------------ WR-04


async def test_heartbeat_needs_a_successful_telegram_call(store, monitored):
    bot = make_bot(store)
    store.set_setting(botmod.HEARTBEAT_KEY, 1000.0)
    fake = FakeBot()
    fake.me_errors.append(TimedOut())
    await bot.retry_round(fake)
    assert store.get_setting(botmod.HEARTBEAT_KEY) == 1000.0  # process alive, Telegram not reached
    await bot.retry_round(fake)
    assert fake.me_calls == 2 and store.get_setting(botmod.HEARTBEAT_KEY) > time.time() - 5


async def test_snapshot_edit_refused_at_apply_time_when_contact_is_lost(store, monitored):
    snapshot_job(store)
    store.set_pending(POST, SOURCE)
    bot = make_bot(store)
    bot.prepare_startup()  # contact confirmed at startup
    store.set_setting(botmod.HEARTBEAT_KEY, time.time() - 30 * 3600)  # then Telegram unreachable for 30 h
    fake = FakeBot()
    await bot.retry_job(fake, make_due(store))
    assert fake.edits == [] and store.job(POST)["state"] == "review"


async def test_contact_regained_after_long_gap_invalidates_older_snapshots(store, monitored):
    snapshot_job(store)
    store.set_pending(POST, SOURCE)
    bot = make_bot(store)
    bot.prepare_startup()
    store.set_setting(botmod.HEARTBEAT_KEY, time.time() - 30 * 3600)
    fake = FakeBot()
    await bot.heartbeat(fake)  # Telegram reachable again: the gap is detected without a restart
    assert bot.snapshot_valid_after > time.time() - 5
    assert store.get_setting(botmod.SNAPSHOT_VALID_AFTER_KEY) == pytest.approx(bot.snapshot_valid_after)
    await bot.retry_job(fake, make_due(store))
    assert fake.edits == [] and store.job(POST)["state"] == "review"


async def test_cached_live_message_is_not_used_when_contact_is_lost(store, monitored):
    message = make_message()
    assert store.begin(POST, "file-1", "uniq-1", **botmod.SourceBot.snapshot_fields(message))
    store.set_pending(POST, SOURCE)
    bot = make_bot(store)
    bot.remember_message(POST, message)
    store.set_setting(botmod.HEARTBEAT_KEY, time.time() - 30 * 3600)
    fake = FakeBot()
    await bot.retry_job(fake, make_due(store))
    assert fake.edits == [] and store.job(POST)["state"] == "review"


async def test_regained_contact_drops_cached_messages(store, monitored):
    bot = make_bot(store)
    bot.remember_message(POST, make_message())
    store.set_setting(botmod.HEARTBEAT_KEY, time.time() - 30 * 3600)
    assert await bot.heartbeat(FakeBot()) is True
    assert bot.review_messages == {}


async def test_short_contact_gap_keeps_snapshot_edits(store, monitored):
    snapshot_job(store)
    store.set_pending(POST, SOURCE)
    bot = make_bot(store)
    store.set_setting(botmod.HEARTBEAT_KEY, time.time() - 3600)
    fake = FakeBot()
    await bot.heartbeat(fake)
    await bot.retry_job(fake, make_due(store))
    assert len(fake.edits) == 1 and store.is_edited(POST)


# ------------------------------------------------------------------ WR-06


async def test_list_channels_reports_an_unloaded_channel_file(store, monkeypatch):
    monkeypatch.setattr(config, "MONITORED_CHANNELS", [])
    monkeypatch.setitem(config._CHANNEL_STATE, "load_error", "unreadable")
    bot = make_bot(store)
    update = admin_update()
    await bot.list_channels(update, context(FakeBot()))
    reply = update.message.replies[0][0]
    assert "could not be loaded" in reply and "unreadable" in reply
    assert "No channels are currently being monitored" not in reply


# ------------------------------------------------------------------ WR-08


async def crash_rounds(bot, store, fake, rounds):
    for _ in range(rounds):
        make_due(store)
        await bot.retry_round(fake)


async def test_crashing_search_job_is_closed_after_the_cap(store, monitored, image, monkeypatch):
    snapshot_job(store)
    store.queue(POST, "file-1", "uniq-1", Outcome(None, [], {}, []))
    bot = make_bot(store)

    async def broken(*args, **kwargs):
        raise AttributeError("malformed getFile result")

    monkeypatch.setattr(bot, "retry_search", broken)
    fake = FakeBot()
    await crash_rounds(bot, store, fake, MAX_JOB_CRASHES - 1)
    job = store.job(POST)
    assert job["state"] == "retry" and job["crashes"] == MAX_JOB_CRASHES - 1
    assert job["due"] > time.time() + botmod.RETRY_CRASH_POSTPONE_SECONDS - 5
    await crash_rounds(bot, store, fake, 1)
    job = store.job(POST)
    assert job["state"] == "skipped" and job["last_error"] == "internal_error" and job["due"] is None


async def test_crashing_search_job_with_evidence_goes_to_review(store, monitored, image, monkeypatch):
    snapshot_job(store)
    store.queue(POST, "file-1", "uniq-1", Outcome(None, [WEAK], {}, []))
    bot = notifying_bot(store)

    async def broken(*args, **kwargs):
        raise TypeError("bug")

    monkeypatch.setattr(bot, "retry_search", broken)
    fake = FakeBot()
    await crash_rounds(bot, store, fake, MAX_JOB_CRASHES)
    assert store.job(POST)["state"] == "review" and len(fake.sent) == 1


async def test_crashing_apply_job_goes_to_review_after_the_cap(store, monitored, monkeypatch):
    snapshot_job(store)
    store.set_pending(POST, SOURCE)
    bot = notifying_bot(store)

    async def broken(*args, **kwargs):
        raise RuntimeError("persistent failure after the edit")

    monkeypatch.setattr(bot, "retry_apply", broken)
    fake = FakeBot()
    await crash_rounds(bot, store, fake, MAX_JOB_CRASHES)
    job = store.job(POST)
    assert job["state"] == "review" and job["last_error"] == "failed" and job["due"] is None
    assert len(fake.sent) == 1
