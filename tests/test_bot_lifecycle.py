"""The real PTB 22.8 lifecycle and wire format over a fake Telegram transport (no network).

- test_real_run_on_old_schema_database: the real SourceBot().run() (real Application, post_init,
  post_stop, our SIGTERM handler) on a database created by the old release (bba9590) with rows.
- test_snapshot_edit_sends_identical_wire_parameters: a real ExtBot serialises the intake edit and the
  snapshot-based retry edit after a restart; the request parameters must be identical.
"""
import asyncio
import json
import os
import signal
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest
from telegram import Update
from telegram.ext import ApplicationBuilder, ExtBot
from telegram.request import BaseRequest

import attribution
import bot as botmod
import config
from attribution import AttributionStore, Outcome
from providers import Candidate
from test_store_migration import CHANNEL, build_old_db

BOT_USER = {"id": 999, "is_bot": True, "first_name": "PicSourcer", "username": "picsourcer_test_bot"}
ADMIN_MEMBER = {
    "status": "administrator", "user": BOT_USER, "can_be_edited": False, "is_anonymous": False,
    "can_manage_chat": True, "can_delete_messages": True, "can_manage_video_chats": True,
    "can_restrict_members": True, "can_promote_members": False, "can_change_info": True,
    "can_invite_users": True, "can_post_messages": True, "can_edit_messages": True,
    "can_post_stories": True, "can_edit_stories": True, "can_delete_stories": True,
}


class FakeTransport(BaseRequest):
    """Answers Bot API calls locally; records (method, parameters) for every call."""

    def __init__(self, calls, edit_statuses=None):
        self.calls = calls
        self.edit_statuses = edit_statuses if edit_statuses is not None else []

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    @property
    def read_timeout(self):
        return 5

    async def do_request(self, url, method, request_data=None, read_timeout=None, write_timeout=None,
                         connect_timeout=None, pool_timeout=None):
        name = url.rsplit("/", 1)[-1]
        self.calls.append((name, dict(request_data.json_parameters) if request_data else {}))
        if name == "getMe":
            result = BOT_USER
        elif name == "getUpdates":
            await asyncio.sleep(0.05)
            result = []
        elif name == "getChatMember":
            result = ADMIN_MEMBER
        elif name == "getFile":
            result = True  # malformed on purpose: PTB cannot parse it (WR-08 path, never a download)
        elif name == "editMessageCaption" and self.edit_statuses:
            status = self.edit_statuses.pop(0)
            return status, json.dumps({"ok": False, "error_code": status, "description": "Bad Gateway"}).encode()
        else:
            result = True
        return 200, json.dumps({"ok": True, "result": result}).encode()


@pytest.fixture
def old_database(tmp_path, monkeypatch):
    build_old_db(tmp_path / "attribution.sqlite3")
    db = sqlite3.connect(tmp_path / "attribution.sqlite3")
    with db:  # make the old not-yet-due retry row due as well
        db.execute("UPDATE jobs SET due = ? WHERE post_id = ?", (time.time() - 5, f"{CHANNEL}:4"))
    db.close()
    legacy = tmp_path / "edited_posts.json"
    legacy.write_text(json.dumps([f"{CHANNEL}:5", f"{CHANNEL}:6"]), encoding="utf-8")
    monkeypatch.setattr(attribution, "DATA_DIR", tmp_path)
    monkeypatch.setattr(attribution, "EDITED_POSTS_FILE", legacy)
    monkeypatch.setattr(config, "MONITORED_CHANNELS", [CHANNEL])
    monkeypatch.setitem(config._CHANNEL_STATE, "load_error", None)
    return tmp_path / "attribution.sqlite3"


def test_real_run_on_old_schema_database(old_database, monkeypatch):
    calls = []
    original_token = ApplicationBuilder.token

    def token(self, value):
        return (original_token(self, value).request(FakeTransport(calls))
                .get_updates_request(FakeTransport(calls)))

    monkeypatch.setattr(ApplicationBuilder, "token", token)
    monkeypatch.setattr(botmod, "RETRY_STARTUP_DELAY_SECONDS", 0)
    monkeypatch.setattr(botmod, "RETRY_INTERVAL_SECONDS", 3600)  # exactly one retry round
    original_round = botmod.SourceBot.retry_round
    rounds = []

    async def round_then_sigterm(self, bot):
        await original_round(self, bot)
        rounds.append(time.monotonic())
        os.kill(os.getpid(), signal.SIGTERM)  # handled by SourceBot's own handler on the loop

    monkeypatch.setattr(botmod.SourceBot, "retry_round", round_then_sigterm)
    previous_handler = signal.getsignal(signal.SIGTERM)
    source_bot = botmod.SourceBot()

    def watchdog():
        # Never hang the suite: if the signal path is broken, stop PTB from outside.
        application = source_bot.application
        if application is not None and not rounds_done.is_set():
            loop = getattr(source_bot, "_test_loop", None)
            if loop is not None:
                loop.call_soon_threadsafe(application.stop_running)

    rounds_done = threading.Event()
    original_new_loop = asyncio.new_event_loop

    def new_loop():
        loop = original_new_loop()
        source_bot._test_loop = loop
        return loop

    monkeypatch.setattr(botmod.asyncio, "new_event_loop", new_loop)
    timer = threading.Timer(30, watchdog)
    timer.start()
    started = time.monotonic()
    try:
        source_bot.run()  # returns normally; a startup error would raise SystemExit
    finally:
        rounds_done.set()
        timer.cancel()
        signal.signal(signal.SIGTERM, previous_handler)
    elapsed = time.monotonic() - started

    assert len(rounds) == 1 and elapsed < 20
    assert source_bot.shutting_down and source_bot.shutdown_task is not None
    names = {name for name, _ in calls}
    assert {"getMe", "getUpdates", "getChatMember", "getFile"} <= names

    db = sqlite3.connect(old_database)
    db.row_factory = sqlite3.Row
    try:
        jobs = {row["post_id"]: row for row in db.execute("SELECT * FROM jobs")}
        # Old row 1's image is in the verified cache, but an old row has no caption snapshot:
        # the source goes to review instead of an edit.
        cached = jobs[f"{CHANNEL}:1"]
        assert cached["state"] == "review" and json.loads(cached["pending_source"])["provider"] == "admin"
        # Old row 4: the malformed getFile result became a bounded quick retry, not a crash loop (WR-08).
        retried = jobs[f"{CHANNEL}:4"]
        assert retried["state"] == "retry" and retried["transient"] == 1 and retried["attempt"] == 1
        assert retried["crashes"] == 0
        # The other old rows keep their meaning.
        assert jobs[f"{CHANNEL}:2"]["state"] == "review" and jobs[f"{CHANNEL}:2"]["evidence"]
        assert jobs[f"{CHANNEL}:3"]["state"] == "done"
        edited = {row["post_id"] for row in db.execute("SELECT post_id FROM edited_posts")}
        assert edited == {f"{CHANNEL}:5", f"{CHANNEL}:6"}
        settings = {row["key"]: json.loads(row["value"]) for row in db.execute("SELECT * FROM settings")}
        assert settings[botmod.HEARTBEAT_KEY] > time.time() - 60  # stamped after a real getMe
        assert "edited_posts_import" in settings
    finally:
        db.close()


class FixedPipeline:
    async def search(self, image, unique_id=None):
        source = Candidate("Fluffle", "https://e621.net/posts/7", "e621", "exact", ("artist_x",), "artist_tags")
        return Outcome(source, [], {}, [], "artist_tags")


def channel_post(message_id):
    return {"update_id": message_id, "channel_post": {
        "message_id": message_id, "date": int(time.time()),
        "chat": {"id": int(CHANNEL), "type": "channel", "title": "Channel"},
        "photo": [{"file_id": "F", "file_unique_id": f"U{message_id}", "width": 10, "height": 10}],
        "caption": "Fox 🦊 art",
        "caption_entities": [{"type": "bold", "offset": 0, "length": 3},
                             {"type": "custom_emoji", "offset": 4, "length": 2,
                              "custom_emoji_id": "5368324170671202286"}],
        "show_caption_above_media": True,
        "reply_markup": {"inline_keyboard": [[{"text": "Shop", "url": "https://example.org/shop"}]]}}}


async def test_snapshot_edit_sends_identical_wire_parameters(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "MONITORED_CHANNELS", [CHANNEL])

    async def fake_download(file_id, bot):
        return b"image"

    monkeypatch.setattr(botmod, "download_image", fake_download)
    calls = []
    telegram_bot = ExtBot("123456:TEST-TOKEN-NOT-REAL", request=FakeTransport(calls, edit_statuses=[502]),
                          get_updates_request=FakeTransport(calls))
    await telegram_bot.initialize()
    store = AttributionStore(path=tmp_path / "attribution.sqlite3")
    try:
        def new_bot():
            return botmod.SourceBot(attributions=store, image_searcher=SimpleNamespace(),
                                    providers=SimpleNamespace(enabled=set()), search_pipeline=FixedPipeline())

        first = new_bot()
        context = SimpleNamespace(bot=telegram_bot, args=[])
        # Intake: the edit gets a 502 and stays apply_pending.
        await first.handle_channel_post(Update.de_json(channel_post(2), telegram_bot), context)
        assert store.job(f"{CHANNEL}:2")["state"] == "apply_pending"

        # Restart: nothing in memory; the retry rebuilds the edit from the stored snapshot.
        restarted = new_bot()
        with store.db:
            store.db.execute("UPDATE jobs SET due = 0")
        await restarted.retry_round(telegram_bot)
        assert store.is_edited(f"{CHANNEL}:2") and store.job(f"{CHANNEL}:2") is None

        edits = [params for name, params in calls if name == "editMessageCaption"]
        assert len(edits) == 2 and edits[0] == edits[1]
        edit = edits[1]
        assert edit["caption"] == "Fox 🦊 art\n\nby artist_x"
        entities = json.loads(edit["caption_entities"])
        # "Fox 🦊 art\n\n" is 12 UTF-16 code units; the custom emoji entity is kept unchanged.
        assert [(item["type"], item["offset"], item["length"]) for item in entities] == [
            ("bold", 0, 3), ("custom_emoji", 4, 2), ("bold", 12, 11), ("text_link", 12, 11)]
        assert entities[1]["custom_emoji_id"] == "5368324170671202286"
        assert json.loads(edit["reply_markup"]) == {
            "inline_keyboard": [[{"text": "Shop", "url": "https://example.org/shop"}]]}
        assert json.loads(edit["show_caption_above_media"]) is True
    finally:
        store.db.close()
        await telegram_bot.shutdown()
