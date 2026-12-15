"""Offline fakes for bot.py tests: a fake Telegram Bot, a fake pipeline and PTB objects built by hand.

No test in this suite starts the Application, polls, or makes a network request.
"""
import asyncio
import inspect
import io
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from PIL import Image
import telegram
from telegram import (Chat, InlineKeyboardButton, InlineKeyboardMarkup, Message, MessageEntity, PhotoSize,
                      Update)

import bot as botmod
import config
from attribution import AttributionStore, Outcome
from providers import Candidate

CHANNEL = "-1001234567890"
CHANNEL_ID = int(CHANNEL)
POST = f"{CHANNEL}:42"
SOURCE = Candidate("Fluffle", "https://e621.net/posts/7", "e621", "exact", ("artist",), "artist_tags")
CAPTION = "Hello 🦊"
KEYBOARD = InlineKeyboardMarkup([[InlineKeyboardButton("Buy prints", url="https://example.org/shop")]])


def check_call(method, *args, **kwargs):
    """Fail like Python would if the arguments do not fit the REAL PTB telegram.Bot method signature."""
    signature = inspect.signature(getattr(telegram.Bot, method))
    try:
        return signature.bind(None, *args, **kwargs).arguments
    except TypeError as error:
        raise AssertionError(f"telegram.Bot.{method} does not accept these arguments: {error}") from None


class FakeBot:
    """Async stand-in for telegram.Bot; raises queued PTB exceptions on demand.

    Every method validates its arguments against the real PTB signature (check_call), so a
    misspelled or removed keyword fails the test instead of passing silently.
    """

    def __init__(self):
        self.id = 999
        self.username = "picsourcer_test_bot"
        self.edits = []
        self.edit_errors = []
        self.member = SimpleNamespace(status="administrator", can_edit_messages=True)
        self.member_errors = []
        self.member_calls = 0
        self.sent = []
        self.chats = {}
        self.chat_errors = {}
        self.me_calls = 0
        self.me_errors = []

    async def edit_message_caption(self, *args, **kwargs):
        check_call("edit_message_caption", *args, **kwargs)
        self.edits.append(kwargs)
        if self.edit_errors:
            raise self.edit_errors.pop(0)
        return True

    async def get_chat_member(self, *args, **kwargs):
        check_call("get_chat_member", *args, **kwargs)
        self.member_calls += 1
        if self.member_errors:
            raise self.member_errors.pop(0)
        return self.member

    async def send_message(self, *args, **kwargs):
        arguments = check_call("send_message", *args, **kwargs)
        self.sent.append((arguments["chat_id"], arguments["text"]))

    async def get_chat(self, *args, **kwargs):
        chat_id = check_call("get_chat", *args, **kwargs)["chat_id"]
        if chat_id in self.chat_errors:
            raise self.chat_errors[chat_id]
        return SimpleNamespace(title=self.chats.get(chat_id, "Channel"))

    async def get_me(self, *args, **kwargs):
        check_call("get_me", *args, **kwargs)
        self.me_calls += 1
        if self.me_errors:
            raise self.me_errors.pop(0)
        return SimpleNamespace(id=self.id, username=self.username, is_bot=True)

    async def get_file(self, *args, **kwargs):
        check_call("get_file", *args, **kwargs)
        raise AssertionError("tests must patch bot.download_image instead of downloading")


class FakePipeline:
    def __init__(self, outcome=None):
        self.outcome = outcome or Outcome(None, [], {}, [])
        self.calls = 0
        self.gate = None
        self.started = asyncio.Event()
        self.error = None

    async def search(self, image, unique_id=None):
        self.calls += 1
        self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error
        return self.outcome


class FakeMessage:
    """Records replies of admin commands."""

    def __init__(self):
        self.replies = []

    async def reply_text(self, text, **kwargs):
        self.replies.append((text, kwargs))


def make_message(message_id=42, caption=CAPTION, entities=(MessageEntity("bold", 0, 5),), markup=KEYBOARD,
                 above=True, chat_id=CHANNEL_ID, photo=True, date=None):
    chat = Chat(id=chat_id, type=Chat.CHANNEL, title="Channel")
    photos = (PhotoSize("file-1", "uniq-1", 10, 10, file_size=100),) if photo else ()
    return Message(message_id=message_id, date=date or datetime.now(timezone.utc), chat=chat,
                   caption=caption, caption_entities=entities, photo=photos, reply_markup=markup,
                   show_caption_above_media=above, text=None if photo else "text post")


def channel_update(message, update_id=1):
    return Update(update_id=update_id, channel_post=message)


def edited_update(message, update_id=2):
    return Update(update_id=update_id, edited_channel_post=message)


def context(fake_bot, *args):
    return SimpleNamespace(bot=fake_bot, args=list(args))


def admin_update():
    return SimpleNamespace(message=FakeMessage())


def make_bot(store, pipeline=None):
    return botmod.SourceBot(attributions=store, image_searcher=SimpleNamespace(),
                            providers=SimpleNamespace(enabled=set()), search_pipeline=pipeline or FakePipeline())


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "attribution.sqlite3"


@pytest.fixture
def store(db_path):
    store = AttributionStore(path=db_path)
    yield store
    store.db.close()


@pytest.fixture
def monitored(monkeypatch):
    monkeypatch.setattr(config, "MONITORED_CHANNELS", [CHANNEL])
    monkeypatch.setattr(config, "CHANNELS_FILE", config.DATA_DIR / "test_channels.json")
    return [CHANNEL]


def png_bytes():
    picture = Image.new("RGB", (32, 32))
    picture.putdata([(x * 8, y * 8, (x + y) * 4) for y in range(32) for x in range(32)])
    buffer = io.BytesIO()
    picture.save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.fixture
def image(monkeypatch):
    calls = []
    data = png_bytes()

    async def fake_download(file_id, bot):
        calls.append(file_id)
        return data

    monkeypatch.setattr(botmod, "download_image", fake_download)
    return calls


def make_due(store, post_id=POST):
    with store.db:
        store.db.execute("UPDATE jobs SET due=? WHERE post_id=?", (0, post_id))
    return store.job(post_id)
