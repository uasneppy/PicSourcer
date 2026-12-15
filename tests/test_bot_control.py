"""Admin commands: persisted /pause and /stop, validation, escaping, gating, startup warnings (CR-03, WR-05, WR-08, WR-09, WR-13, WR-16)."""
import logging
import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from telegram import Chat, Message, MessageEntity, Update, User
from telegram.error import BadRequest, TimedOut
from telegram.ext import CommandHandler, MessageHandler

import bot as botmod
import config
from attribution import AttributionStore, Outcome
from test_bot_support import (CHANNEL, POST, FakeBot, admin_update, context, db_path, make_bot, monitored,
                              store)  # noqa: F401

OTHER_CHANNEL = "-1009876543210"


def reopen(store, db_path):
    store.db.close()
    reopened = AttributionStore(path=db_path)
    return reopened, make_bot(reopened)


async def test_pause_and_stop_survive_restart(store, db_path, monitored):
    bot = make_bot(store)
    await bot.pause_bot(admin_update(), context(FakeBot()))
    await bot.stop_channel(admin_update(), context(FakeBot(), CHANNEL))
    store, restarted = reopen(store, db_path)
    try:
        assert restarted.is_paused is True
        assert restarted.stopped_channels == {CHANNEL}
        await restarted.resume_channel(admin_update(), context(FakeBot(), CHANNEL))
        await restarted.pause_bot(admin_update(), context(FakeBot(), "off"))
        store, again = reopen(store, db_path)
        assert again.is_paused is False and again.stopped_channels == set()
    finally:
        store.db.close()


async def test_pause_toggle_and_explicit_arguments(store, monitored):
    bot = make_bot(store)
    update = admin_update()
    await bot.pause_bot(update, context(FakeBot(), "on"))
    await bot.pause_bot(update, context(FakeBot(), "ON"))
    assert bot.is_paused is True
    await bot.pause_bot(update, context(FakeBot()))  # toggle
    assert bot.is_paused is False
    await bot.pause_bot(update, context(FakeBot(), "maybe"))
    assert bot.is_paused is False and update.message.replies[-1][0].startswith("Usage")
    assert store.get_control()["paused"] is False


async def test_failed_write_keeps_memory_unchanged(store, monitored, monkeypatch):
    bot = make_bot(store)

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "set_paused", locked)
    monkeypatch.setattr(store, "set_channel_stopped", locked)
    update = admin_update()
    await bot.pause_bot(update, context(FakeBot()))
    await bot.stop_channel(update, context(FakeBot(), CHANNEL))
    assert bot.is_paused is False and bot.stopped_channels == set()
    assert all("Nothing was changed" in reply for reply, _ in update.message.replies)


async def test_delete_channel_clears_persisted_stop(store, monitored):
    bot = make_bot(store)
    await bot.stop_channel(admin_update(), context(FakeBot(), CHANNEL))
    store.begin(POST, "file-1", "uniq-1")
    await bot.delete_channel(admin_update(), context(FakeBot(), CHANNEL))
    assert store.get_control()["stopped_channels"] == []
    assert bot.stopped_channels == set() and store.job(POST) is None
    assert CHANNEL not in config.MONITORED_CHANNELS


@pytest.mark.parametrize("command", ["stop_channel", "delete_channel", "add_channel"])
@pytest.mark.parametrize("value", ["-100abc", "-100 ", "-1001", "12345678"])
async def test_channel_ids_are_validated(store, monitored, command, value):
    bot = make_bot(store)
    update = admin_update()
    fake = FakeBot()
    await getattr(bot, command)(update, context(fake, value))
    assert "Invalid channel ID format" in update.message.replies[0][0]
    assert fake.member_calls == 0


async def test_add_channel_plain_member_gets_clear_reply(store, monitored):
    bot = make_bot(store)
    fake = FakeBot()
    fake.member = SimpleNamespace(status="member")  # ChatMemberMember has no can_edit_messages
    update = admin_update()
    await bot.add_channel(update, context(fake, OTHER_CHANNEL))
    assert "not an admin" in update.message.replies[0][0]
    assert OTHER_CHANNEL not in config.MONITORED_CHANNELS


async def test_add_channel_transient_error_and_success(store, monitored):
    bot = make_bot(store)
    fake = FakeBot()
    fake.member_errors.append(TimedOut())
    update = admin_update()
    await bot.add_channel(update, context(fake, OTHER_CHANNEL))
    assert "try again" in update.message.replies[0][0]
    await bot.add_channel(update, context(fake, f" {OTHER_CHANNEL} "))
    assert OTHER_CHANNEL in config.MONITORED_CHANNELS


async def test_list_channels_escapes_markdown(store, monitored):
    bot = make_bot(store)
    fake = FakeBot()
    fake.chats[CHANNEL] = "a\\_b *bold* [x](y) end\\"
    update = admin_update()
    await bot.list_channels(update, context(fake))
    text, kwargs = update.message.replies[0]
    assert kwargs["parse_mode"] == "MarkdownV2"
    assert "a\\\\\\_b \\*bold\\* \\[x\\]\\(y\\) end\\\\" in text


async def test_list_channels_chunks_and_falls_back_to_plain_text(store, monkeypatch):
    channels = [f"-100{1000000 + index}" for index in range(80)]
    monkeypatch.setattr(config, "MONITORED_CHANNELS", channels)
    bot = make_bot(store)
    fake = FakeBot()

    class Rejecting:
        def __init__(self):
            self.replies = []

        async def reply_text(self, text, **kwargs):
            if kwargs.get("parse_mode"):
                raise BadRequest("Can't parse entities")
            self.replies.append(text)

    update = SimpleNamespace(message=Rejecting())
    await bot.list_channels(update, context(fake))
    assert len(update.message.replies) > 1
    assert all(len(text) <= 4096 for text in update.message.replies)
    assert sum(text.count("ID: -100") for text in update.message.replies) == 80


async def test_review_listing_uses_pending_reviews(store, monitored):
    store.begin(POST, "file-1", "uniq-1")
    store.queue(POST, "file-1", "uniq-1", Outcome(None, [], {}, [], "conflicting_artist_sets"))
    bot = make_bot(store)
    update = admin_update()
    await bot.review_source(update, context(FakeBot()))
    assert update.message.replies[0][0] == POST
    await bot.review_source(update, context(FakeBot(), POST))
    assert "State: review" in update.message.replies[1][0]


def build_command(text, user_id, chat_type, fake):
    command = text.split()[0]
    message = Message(message_id=1, date=datetime.now(timezone.utc),
                      chat=Chat(id=user_id if chat_type == Chat.PRIVATE else -100555, type=chat_type),
                      from_user=User(id=user_id, first_name="U", is_bot=False), text=text,
                      entities=(MessageEntity(MessageEntity.BOT_COMMAND, 0, len(command)),))
    message.set_bot(fake)
    return Update(update_id=1, message=message)


class FakeApplication:
    def __init__(self):
        self.handlers = []
        self.error_handlers = []

    def add_handler(self, handler, group=0):
        self.handlers.append(handler)

    def add_error_handler(self, callback):
        self.error_handlers.append(callback)


def test_admin_commands_are_admin_only(store, monkeypatch):
    monkeypatch.setattr(botmod, "ADMIN_ID", 4242)
    bot = make_bot(store)
    application = FakeApplication()
    bot.register_handlers(application)
    commands = [handler for handler in application.handlers if isinstance(handler, CommandHandler)]
    names = {name for handler in commands for name in handler.commands}
    assert names == {"start", "help", "add_channel", "delete_channel", "list_channels", "pause", "stop",
                     "resume", "review_source", "verify_source", "artist_account"}
    fake = FakeBot()
    for handler in commands:
        name = next(iter(handler.commands))
        assert handler.check_update(build_command(f"/{name} x", 4242, Chat.PRIVATE, fake))
        assert not handler.check_update(build_command(f"/{name} x", 777, Chat.PRIVATE, fake))
        assert not handler.check_update(build_command(f"/{name} x", 4242, Chat.GROUP, fake))


def test_slow_commands_do_not_block_dispatch(store, monkeypatch):
    monkeypatch.setattr(botmod, "ADMIN_ID", 4242)
    bot = make_bot(store)
    application = FakeApplication()
    bot.register_handlers(application)
    blocking = {next(iter(handler.commands)): handler.block
                for handler in application.handlers if isinstance(handler, CommandHandler)}
    assert blocking["verify_source"] is False and blocking["list_channels"] is False
    assert blocking["add_channel"] is False
    assert blocking["pause"] is True and blocking["stop"] is True
    edit_handler, post_handler = [handler for handler in application.handlers if isinstance(handler, MessageHandler)]
    # PTB's default is DEFAULT_TRUE (a DefaultValue that is truthy): edits stay ordered and blocking.
    assert bool(edit_handler.block) is True and post_handler.block is False


def test_no_admin_registers_no_commands(store, monkeypatch):
    monkeypatch.setattr(botmod, "ADMIN_ID", None)
    application = FakeApplication()
    make_bot(store).register_handlers(application)
    assert not any(isinstance(handler, CommandHandler) for handler in application.handlers)


@pytest.mark.parametrize("admin, chat, expected", [
    (1, "", "not set"),
    (1, "-100123", "differs"),
    (1, " 1", "whitespace"),
    (None, "1", "ADMIN_ID"),
    (1, "1", None),
])
def test_review_notification_warning(store, monkeypatch, caplog, admin, chat, expected):
    monkeypatch.setattr(botmod, "ADMIN_ID", admin)
    bot = make_bot(store)
    bot.review_chat = chat
    problem = bot.review_notification_problem()
    assert (problem is None) if expected is None else (expected in problem)
    records = []
    handler = logging.Handler()
    handler.emit = records.append
    botmod.logger.addHandler(handler)
    try:
        bot.log_startup_warnings()
    finally:
        botmod.logger.removeHandler(handler)
    warnings = [record for record in records if record.levelno == logging.WARNING]
    assert bool(warnings) is (expected is not None)
    # The configured value itself is never logged.
    assert all(chat.strip() not in record.getMessage() for record in warnings if chat.strip() not in ("", "1"))
