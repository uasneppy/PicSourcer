"""Channel-post intake: durable job before the search, bounded shutdown, pause mid-search, skips (CR-04, WR-02, WR-06, WR-12, WR-17)."""
import asyncio
import time

import pytest
from telegram.error import Forbidden, NetworkError

import bot as botmod
import config
from attribution import AttributionStore, Outcome, SEARCH_STALE_SECONDS
from providers import Candidate
from test_bot_support import (CHANNEL, POST, SOURCE, FakeBot, FakePipeline, channel_update, context, db_path,
                              edited_update, image, make_bot, make_due, make_message, monitored,
                              store)  # noqa: F401
from utils import ImageDownloadError


async def test_in_flight_post_leaves_searching_row_and_is_recovered(store, db_path, monitored, image):
    pipeline = FakePipeline(Outcome(SOURCE, [], {}, [], "artist_tags"))
    pipeline.gate = asyncio.Event()  # the search never finishes before "SIGKILL"
    bot = make_bot(store, pipeline)
    fake = FakeBot()
    task = asyncio.create_task(bot.handle_channel_post(channel_update(make_message()), context(fake)))
    await pipeline.started.wait()
    job = store.job(POST)
    assert job["state"] == "searching" and job["snapshot_at"] is not None
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert store.job(POST)["state"] == "searching"  # no fake attempt was recorded

    # Restart: recover_interrupted() makes the row due, the retry loop searches and applies it.
    store.db.close()
    reopened = AttributionStore(path=db_path)
    try:
        restarted = make_bot(reopened, FakePipeline(Outcome(SOURCE, [], {}, [], "artist_tags")))
        restarted.prepare_startup()
        due = reopened.due_jobs([CHANNEL])
        assert [row["post_id"] for row in due] == [POST]
        await restarted.retry_job(fake, due[0])
        assert len(fake.edits) == 1 and reopened.is_edited(POST)
    finally:
        reopened.db.close()


async def test_stale_searching_row_becomes_due_without_restart(store, monitored):
    store.begin(POST, "file-1", "uniq-1")
    job = store.job(POST)
    assert job["due"] == pytest.approx(job["created"] + SEARCH_STALE_SECONDS, abs=2)


async def test_graceful_shutdown_is_bounded_and_cancels_stuck_posts(store, monitored, image, monkeypatch):
    monkeypatch.setattr(botmod, "SHUTDOWN_GRACE_SECONDS", 0.2)
    monkeypatch.setattr(botmod, "SHUTDOWN_CANCEL_SECONDS", 1)
    pipeline = FakePipeline()
    pipeline.gate = asyncio.Event()
    bot = make_bot(store, pipeline)
    stopped = []
    bot.application = type("App", (), {"stop_running": lambda self: stopped.append(True)})()
    handler = bot.tracked(bot.handle_channel_post)
    fake = FakeBot()
    task = asyncio.create_task(handler(channel_update(make_message()), context(fake)))
    await pipeline.started.wait()
    retry = asyncio.create_task(asyncio.sleep(3600))
    bot.retry_task = retry

    loop = asyncio.get_running_loop()
    started = loop.time()
    await bot.graceful_shutdown()
    assert loop.time() - started < 2
    assert stopped == [True]
    assert retry.cancelled() and task.cancelled()
    assert bot.inflight_tasks == set()
    assert store.job(POST)["state"] == "searching"


async def test_graceful_shutdown_waits_for_posts_that_finish_in_time(store, monitored, image):
    pipeline = FakePipeline(Outcome(SOURCE, [], {}, [], "artist_tags"))
    pipeline.gate = asyncio.Event()
    bot = make_bot(store, pipeline)
    bot.application = type("App", (), {"stop_running": lambda self: None})()
    fake = FakeBot()
    task = asyncio.create_task(bot.tracked(bot.handle_channel_post)(channel_update(make_message()), context(fake)))
    await pipeline.started.wait()
    asyncio.get_running_loop().call_later(0.05, pipeline.gate.set)
    await bot.graceful_shutdown()
    assert task.done() and not task.cancelled()
    assert store.is_edited(POST)


async def test_post_arriving_during_shutdown_is_only_recorded(store, monitored, image):
    bot = make_bot(store)
    bot.shutting_down = True
    fake = FakeBot()
    await bot.handle_channel_post(channel_update(make_message()), context(fake))
    assert image == [] and fake.member_calls == 0
    assert store.job(POST)["state"] == "searching"


async def test_pause_during_search_keeps_the_result_for_resume(store, monitored, image):
    pipeline = FakePipeline(Outcome(SOURCE, [], {}, [], "artist_tags"))
    pipeline.gate = asyncio.Event()
    bot = make_bot(store, pipeline)
    fake = FakeBot()
    task = asyncio.create_task(bot.handle_channel_post(channel_update(make_message()), context(fake)))
    await pipeline.started.wait()
    bot.is_paused = True
    pipeline.gate.set()
    await task
    assert fake.edits == []
    assert store.job(POST)["state"] == "apply_pending"
    make_due(store)
    await bot.retry_round(fake)  # still paused: nothing happens
    assert fake.edits == []
    bot.is_paused = False
    await bot.retry_round(fake)
    assert len(fake.edits) == 1 and store.is_edited(POST)


async def test_stop_during_search_without_source_keeps_a_retry_job(store, monitored, image):
    pipeline = FakePipeline(Outcome(None, [], {}, []))
    pipeline.gate = asyncio.Event()
    bot = make_bot(store, pipeline)
    task = asyncio.create_task(bot.handle_channel_post(channel_update(make_message()), context(FakeBot())))
    await pipeline.started.wait()
    bot.stopped_channels.add(CHANNEL)
    pipeline.gate.set()
    await task
    assert store.job(POST)["state"] == "retry"


async def test_post_arriving_while_paused_is_not_processed(store, monitored, image):
    bot = make_bot(store)
    bot.is_paused = True
    await bot.handle_channel_post(channel_update(make_message()), context(FakeBot()))
    assert store.job(POST) is None


async def test_transient_permission_failure_keeps_the_job(store, monitored, image):
    bot = make_bot(store)
    fake = FakeBot()
    fake.member_errors.append(NetworkError("Bad Gateway"))
    await bot.handle_channel_post(channel_update(make_message()), context(fake))
    job = store.job(POST)
    assert job["state"] == "retry" and job["transient"] == 1
    assert image == []  # no paid search while Telegram is unreachable


async def test_missing_permission_is_recorded_as_skip(store, monitored, image):
    bot = make_bot(store)
    fake = FakeBot()
    fake.member_errors.append(Forbidden("bot is not a member of the channel chat"))
    await bot.handle_channel_post(channel_update(make_message()), context(fake))
    job = store.job(POST)
    assert job["state"] == "skipped" and job["last_error"] == "no_edit_permission"


async def test_retry_loop_postpones_on_transient_permission_failure(store, monitored, image):
    store.begin(POST, "file-1", "uniq-1")
    store.queue(POST, "file-1", "uniq-1", Outcome(None, [], {}, []))
    bot = make_bot(store)
    fake = FakeBot()
    fake.member_errors.append(NetworkError("Bad Gateway"))
    await bot.retry_job(fake, make_due(store))
    assert store.job(POST)["due"] > time.time() + botmod.PERMISSION_RETRY_SECONDS - 5
    assert image == []


@pytest.mark.parametrize("code", ["too_large", "too_many_pixels", "bad_request", "telegram_error"])
async def test_non_retryable_download_failure_is_skipped(store, monitored, monkeypatch, code):
    async def failing(file_id, bot):
        raise ImageDownloadError("safe message", code=code)

    monkeypatch.setattr(botmod, "download_image", failing)
    bot = make_bot(store)
    await bot.handle_channel_post(channel_update(make_message()), context(FakeBot()))
    job = store.job(POST)
    assert job["state"] == "skipped" and job["last_error"] == code


async def test_retryable_download_failure_is_queued_as_transient(store, monitored, monkeypatch):
    async def failing(file_id, bot):
        raise ImageDownloadError("safe message", retryable=True, code="timeout")

    monkeypatch.setattr(botmod, "download_image", failing)
    bot = make_bot(store)
    await bot.handle_channel_post(channel_update(make_message()), context(FakeBot()))
    job = store.job(POST)
    assert job["state"] == "retry" and job["transient"] == 1


@pytest.mark.parametrize("reason", ["image_too_large", "invalid_image"])
async def test_permanent_outcomes_are_skipped(store, monitored, image, reason):
    bot = make_bot(store, FakePipeline(Outcome(None, [], {"image": reason}, [], reason)))
    await bot.handle_channel_post(channel_update(make_message()), context(FakeBot()))
    job = store.job(POST)
    assert job["state"] == "skipped" and job["last_error"] == reason


async def test_weak_source_is_never_auto_published(store, monitored, image, monkeypatch):
    weak = Candidate("Fluffle", "https://e621.net/posts/7", "e621", "tossup", (), "source_link")
    monkeypatch.setattr(botmod, "ADMIN_ID", 1)
    bot = make_bot(store, FakePipeline(Outcome(weak, [weak], {}, [], "source_link")))
    bot.review_chat = "1"
    fake = FakeBot()
    await bot.handle_channel_post(channel_update(make_message()), context(fake))
    assert fake.edits == []
    assert store.job(POST)["state"] == "review"
    assert len(fake.sent) == 1


async def test_manual_edit_blocks_pending_work_and_is_persisted(store, monitored, image):
    bot = make_bot(store)
    store.begin(POST, "file-1", "uniq-1")
    await bot.remember_manual_edit(edited_update(make_message()), context(FakeBot()))
    assert store.is_edited(POST) and store.job(POST) is None
    # WR-07: the marker lives in SQLite; the legacy JSON file is never rewritten.
    assert not config.EDITED_POSTS_FILE.exists()
    # A later duplicate post update is ignored.
    await bot.handle_channel_post(channel_update(make_message()), context(FakeBot()))
    assert store.job(POST) is None


async def test_text_post_edit_is_not_remembered(store, monitored):
    bot = make_bot(store)
    message = make_message(photo=False, caption=None, entities=(), markup=None, above=None)
    await bot.remember_manual_edit(edited_update(message), context(FakeBot()))
    assert not store.is_edited(POST)
