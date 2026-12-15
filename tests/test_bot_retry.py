"""Supervised retry loop: error isolation, restart, heartbeat, pruning, starvation, shutdown (CR-02, WR-03)."""
import asyncio
import sqlite3
import time
from types import SimpleNamespace

import bot as botmod
from attribution import Outcome
from test_bot_support import (CHANNEL, POST, SOURCE, FakeBot, FakePipeline, image, make_bot, make_due,
                              monitored, store, db_path)  # noqa: F401

OTHER = f"{CHANNEL}:43"


def queue_retry(store, post_id=POST):
    store.begin(post_id, "file-1", "uniq-1")
    store.queue(post_id, "file-1", "uniq-1", Outcome(None, [], {}, []))
    return make_due(store, post_id)


async def test_one_crashing_job_does_not_stop_the_round(store, monitored, image, monkeypatch):
    queue_retry(store, POST)
    queue_retry(store, OTHER)
    bot = make_bot(store, FakePipeline(Outcome(SOURCE, [], {}, [], "artist_tags")))
    original = bot.retry_search

    async def flaky(bot_, job, revision):
        if job["post_id"] == POST:
            raise sqlite3.OperationalError("database is locked")
        return await original(bot_, job, revision)

    monkeypatch.setattr(bot, "retry_search", flaky)
    fake = FakeBot()
    await bot.retry_round(fake)
    assert store.is_edited(OTHER)
    # The crashing job is pushed back instead of blocking the head of the queue.
    assert store.job(POST)["due"] > time.time() + botmod.RETRY_CRASH_POSTPONE_SECONDS - 5


async def test_retry_loop_survives_a_failing_poll(store, monitored, monkeypatch):
    monkeypatch.setattr(botmod, "RETRY_INTERVAL_SECONDS", 0)
    bot = make_bot(store)
    calls = []

    async def failing_round(bot_):
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        if len(calls) == 3:
            bot.shutting_down = True

    monkeypatch.setattr(bot, "retry_round", failing_round)
    await asyncio.wait_for(bot.retry_pending(SimpleNamespace(bot=FakeBot())), timeout=2)
    assert len(calls) == 3


async def test_retry_task_is_restarted_if_it_dies(store, monitored, monkeypatch):
    monkeypatch.setattr(botmod, "RETRY_INTERVAL_SECONDS", 0)
    bot = make_bot(store)
    runs = []
    restarted = asyncio.Event()

    async def dying(application, initial_delay=0):
        runs.append(initial_delay)
        if len(runs) == 1:
            raise RuntimeError("unexpected")
        restarted.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(bot, "retry_pending", dying)
    first = bot.launch_retry_task(SimpleNamespace(bot=FakeBot()), 0)
    await asyncio.wait_for(restarted.wait(), timeout=2)
    assert first.done() and bot.retry_task is not first and not bot.retry_task.done()
    # Shutdown cancels it for good: no further restart.
    bot.shutting_down = True
    await bot.stop_retries()
    await asyncio.sleep(0)
    assert bot.retry_task.cancelled() and len(runs) == 2


async def test_round_writes_heartbeat_and_prunes_daily(store, monitored, monkeypatch):
    bot = make_bot(store)
    prunes = []
    monkeypatch.setattr(store, "prune_edited", lambda *args, **kwargs: prunes.append(1) or 0)
    await bot.retry_round(FakeBot())
    await bot.retry_round(FakeBot())
    assert prunes == [1]
    assert store.get_setting(botmod.HEARTBEAT_KEY) > time.time() - 5


async def test_startup_recovers_interrupted_searches(store, monitored):
    store.begin(POST, "file-1", "uniq-1")
    bot = make_bot(store)
    bot.prepare_startup()
    assert [row["post_id"] for row in store.due_jobs([CHANNEL])] == [POST]


async def test_in_flight_posts_are_excluded_from_due_jobs(store, monitored, image):
    queue_retry(store)
    bot = make_bot(store)
    bot.active_posts.add(POST)
    fake = FakeBot()
    await bot.retry_round(fake)
    assert image == [] and store.job(POST)["due"] == 0


async def test_stopped_channel_jobs_are_not_retried(store, monitored, image):
    queue_retry(store)
    bot = make_bot(store)
    bot.stopped_channels.add(CHANNEL)
    await bot.retry_round(FakeBot())
    assert image == []


async def test_suspended_mid_round_job_is_postponed(store, monitored, image):
    job = queue_retry(store)
    bot = make_bot(store)
    bot.is_paused = True
    await bot.retry_job(FakeBot(), job)
    assert store.job(POST)["due"] > time.time() + botmod.SUSPENDED_POSTPONE_SECONDS - 5
    assert image == []


async def test_edited_job_is_dropped_not_skipped_forever(store, monitored, image):
    job = queue_retry(store)
    store.mark_edited(POST, drop_job=False)
    bot = make_bot(store)
    await bot.retry_job(FakeBot(), job)
    assert store.job(POST) is None


async def test_miss_is_recorded_as_attempt(store, monitored, image):
    job = queue_retry(store)
    bot = make_bot(store, FakePipeline(Outcome(None, [], {}, [])))
    await bot.retry_job(FakeBot(), job)
    assert store.job(POST)["attempt"] == 1 and store.job(POST)["state"] == "retry"


async def test_no_attempt_recorded_while_shutting_down(store, monitored, image):
    job = queue_retry(store)
    pipeline = FakePipeline(Outcome(None, [], {}, []))
    pipeline.gate = asyncio.Event()
    bot = make_bot(store, pipeline)
    task = asyncio.create_task(bot.retry_job(FakeBot(), job))
    await pipeline.started.wait()
    bot.shutting_down = True
    pipeline.gate.set()
    await task
    assert dict(store.job(POST)) == dict(job)


async def test_search_exception_becomes_quick_retry(store, monitored, image):
    job = queue_retry(store)
    pipeline = FakePipeline()
    pipeline.error = RuntimeError("provider bug")
    bot = make_bot(store, pipeline)
    await bot.retry_job(FakeBot(), job)
    row = store.job(POST)
    assert row["state"] == "retry" and row["transient"] == 1 and row["attempt"] == 1
