import asyncio
import dataclasses
import functools
import hashlib
import json
import os
import re
import signal
import sqlite3
import sys
import time
from weakref import WeakValueDictionary

from PIL import Image
from telegram import InlineKeyboardMarkup, MessageEntity, Update
from telegram.error import BadRequest, ChatMigrated, Forbidden, NetworkError, RetryAfter, TimedOut
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    filters,
    ContextTypes,
)
from telegram.helpers import escape_markdown

import config
from config import (
    ADMIN_ID,
    CAPTION_LIMIT,
    TELEGRAM_BOT_TOKEN,
    is_monitored_channel,
    add_monitored_channel,
    remove_monitored_channel,
    get_monitored_channels,
)
from attribution import (
    APPLY_GRACE_SECONDS,
    FALLBACKS,
    MAX_JOB_CRASHES,
    PERMANENT_OUTCOME_REASONS,
    TRUSTED_EVIDENCE,
    AttributionPipeline,
    AttributionStore,
    Outcome,
    credit_names,
    decode_candidate,
    is_publishable,
    perceptual_hash,
    source_dict,
    split_post_id,
)
from image_search import ImageSearcher
from providers import Candidate, Providers, artist_names, safe_url
from utils import ImageDownloadError, download_image, utf16_len
from logger import error_details, logger, post_context

# Retry loop pacing. The startup delay lets Telegram's update backlog (owner edits made while
# the bot was down) be processed before any stored caption is edited.
RETRY_INTERVAL_SECONDS = 60
RETRY_STARTUP_DELAY_SECONDS = 30
RETRY_CRASH_POSTPONE_SECONDS = 900
PRUNE_INTERVAL_SECONDS = 86400
# Temporary skips push a due job back instead of leaving it at the head of the queue.
SUSPENDED_POSTPONE_SECONDS = 300
PERMISSION_RETRY_SECONDS = 300
NO_PERMISSION_POSTPONE_SECONDS = 6 * 3600
# Shutdown budget; compose.yaml gives the container 60 s before SIGKILL.
SHUTDOWN_GRACE_SECONDS = 20
SHUTDOWN_CANCEL_SECONDS = 5
# Telegram keeps undelivered updates for 24 h. After a longer outage an owner's caption edit
# may never arrive, so caption snapshots taken before such an outage are not used for edits.
OUTAGE_GAP_SECONDS = 23 * 3600
# Time of the last confirmed Telegram contact (a successful API call), not mere process liveness.
HEARTBEAT_KEY = "bot_last_seen"
# Bound for the cheap getMe call that confirms Telegram is reachable in each retry round.
HEARTBEAT_TIMEOUT_SECONDS = 15
SNAPSHOT_VALID_AFTER_KEY = "snapshot_valid_after"
REVIEW_MESSAGE_CACHE = 1000
LIST_CHUNK_CHARACTERS = 3900

CHANNEL_ID_PATTERN = re.compile(r"-100\d{5,}")
POST_ID_PATTERN = re.compile(r"-100\d{5,}:\d+")
# Reasons why a post may not be edited right now. Permanent ones end the work for the post;
# suspended ones (/pause, /stop) keep the job for after resume.
PERMANENT_BLOCKS = frozenset({"channel", "edited"})
SUSPENDED_BLOCKS = frozenset({"paused", "stopped"})
SLOW_ADMIN_COMMANDS = frozenset({"add_channel", "list_channels", "verify_source"})

_SNAPSHOT_PROBLEMS = {
    "no_snapshot": "the bot has no stored copy of the post caption (the post was queued by an older "
                   "release or before a restart)",
    "stale_snapshot": "the stored caption predates a long bot outage, so an owner edit may have been missed",
    "bad_snapshot": "the stored caption could not be read",
}


@dataclasses.dataclass(frozen=True)
class EditTarget:
    """Everything editMessageCaption needs, from the live message or the stored snapshot."""
    chat_id: int
    message_id: int
    caption: str
    entities: tuple
    reply_markup: InlineKeyboardMarkup | None
    show_caption_above_media: bool | None


def classify_telegram_error(error):
    """Map a Telegram edit failure to (kind, retry_after); kind is a store edit-failure kind or not_modified."""
    if isinstance(error, RetryAfter):
        return "retry", error.retry_after
    # BadRequest subclasses NetworkError, so it must be checked first.
    if isinstance(error, BadRequest):
        # The text is compared only, never logged.
        text = str(getattr(error, "message", "") or "").lower()
        if "message is not modified" in text:
            return "not_modified", None
        if "message to edit not found" in text or "message_id_invalid" in text or "message not found" in text:
            return "gone", None
        if "caption_too_long" in text or "caption is too long" in text:
            return "too_long", None
        if ("not enough rights" in text or "chat_admin_required" in text or "chat not found" in text
                or "need administrator rights" in text):
            return "forbidden", None
        return "failed", None
    if isinstance(error, (Forbidden, ChatMigrated)):
        return "forbidden", None
    if isinstance(error, (TimedOut, NetworkError, TimeoutError, OSError)):
        # Timeouts, connection errors and Telegram 5xx responses.
        return "retry", None
    return "failed", None


def auto_publishable(candidate, reason=None):
    """Defence in depth: auto-apply only an admin choice, a trusted artist credit or a confirmed link."""
    if candidate is None:
        return False
    if candidate.provider == "admin":
        return True
    if not is_publishable(candidate):
        return False
    if candidate.evidence in TRUSTED_EVIDENCE:
        return candidate.match == "exact" and bool(credit_names(candidate.artists))
    if candidate.evidence == "source_link":
        return candidate.match == "exact" or reason == "corroborated_link"
    return False


def credit_text(source):
    author = source.get("author_nickname")
    if author:
        return f"by {author}"
    return f"on {source.get('source_name') or 'Source'}"


def compose_caption(original, entities, source):
    """Return (caption, entities) with the credit appended, or None if it exceeds the UTF-16 limit."""
    credit = credit_text(source)
    original = original or ""
    prefix = original + "\n\n" if original else ""
    caption = prefix + credit
    if utf16_len(caption) > CAPTION_LIMIT:
        return None
    # Telegram entity offsets and lengths are measured in UTF-16 code units.
    offset = utf16_len(prefix)
    length = utf16_len(credit)
    return caption, [
        *(entities or ()),
        MessageEntity(MessageEntity.BOLD, offset, length),
        MessageEntity(MessageEntity.TEXT_LINK, offset, length, url=source["source_url"]),
    ]


class SourceBot:
    def __init__(self, *, attributions=None, image_searcher=None, providers=None, search_pipeline=None):
        self.image_searcher = ImageSearcher() if image_searcher is None else image_searcher
        self.providers = Providers() if providers is None else providers
        self.attributions = AttributionStore() if attributions is None else attributions
        self.search_pipeline = (AttributionPipeline(self.image_searcher, self.providers, self.attributions)
                                if search_pipeline is None else search_pipeline)
        self.retry_task = None
        self.shutdown_task = None
        self.shutting_down = False
        self.inflight_tasks = set()
        self.last_prune = None
        self.review_chat = os.getenv("PICSOURCER_REVIEW_CHAT_ID", "")
        # Fast path only: the stored snapshot is the durable copy of each post's caption.
        self.review_messages = {}
        self.active_posts = set()
        self.post_locks = WeakValueDictionary()
        self.channel_revisions = {}
        self.application = None
        self.start_time = None
        control = self.attributions.get_control()
        self.is_paused = control["paused"]
        self.stopped_channels = set(control["stopped_channels"])
        valid_after = self.attributions.get_setting(SNAPSHOT_VALID_AFTER_KEY, 0)
        self.snapshot_valid_after = (float(valid_after) if isinstance(valid_after, (int, float))
                                     and not isinstance(valid_after, bool) else 0.0)

        logger.info("Bot initialized paused=%s stopped_channels=%s", self.is_paused, len(self.stopped_channels))

    def post_lock(self, post_id):
        lock = self.post_locks.get(post_id)
        if lock is None:
            lock = asyncio.Lock()
            self.post_locks[post_id] = lock
        return lock

    def post_block(self, post_id, revision):
        """Return None if the post may be edited now, else why not (see PERMANENT/SUSPENDED_BLOCKS)."""
        channel_id, _ = split_post_id(post_id)
        if revision != self.channel_revisions.get(channel_id, 0) or not is_monitored_channel(channel_id):
            return "channel"
        if self.attributions.is_edited(post_id):
            return "edited"
        if self.is_paused:
            return "paused"
        if channel_id in self.stopped_channels:
            return "stopped"
        return None

    def can_update_post(self, post_id, revision):
        return self.post_block(post_id, revision) is None

    @staticmethod
    def attachment(message):
        if message.photo:
            return message.photo[-1]
        document = message.document
        if document and (document.mime_type or "").startswith("image/"):
            return document
        return None

    @staticmethod
    def snapshot_fields(message):
        """The caption state that a later edit must reproduce, in the form store.begin() takes."""
        return {
            "caption": message.caption,
            "caption_entities": [entity.to_dict() for entity in message.caption_entities or ()],
            "reply_markup": message.reply_markup.to_dict() if message.reply_markup else None,
            "show_caption_above_media": getattr(message, "show_caption_above_media", None),
        }

    def remember_message(self, post_id, message):
        if message is None:
            return
        self.review_messages.pop(post_id, None)
        if len(self.review_messages) >= REVIEW_MESSAGE_CACHE:
            self.review_messages.pop(next(iter(self.review_messages)))
        self.review_messages[post_id] = message

    def edit_target(self, post_id, bot, message=None):
        """Return (EditTarget, None), or (None, reason) when no trustworthy caption copy exists."""
        if message is None and self.review_messages.get(post_id) is not None:
            # A cached copy is only as fresh as our contact with Telegram (an edit may be missed).
            if self.telegram_contact_lost():
                return None, "stale_snapshot"
            message = self.review_messages[post_id]
        if message is not None:
            markup = message.reply_markup if isinstance(message.reply_markup, InlineKeyboardMarkup) else None
            return EditTarget(message.chat_id, message.message_id, message.caption or "",
                              tuple(message.caption_entities or ()), markup,
                              getattr(message, "show_caption_above_media", None)), None
        snapshot = self.attributions.snapshot(post_id)
        if snapshot is None:
            return None, "no_snapshot"
        if (snapshot.get("taken_at") or 0) < self.snapshot_valid_after or self.telegram_contact_lost():
            return None, "stale_snapshot"
        try:
            entities = tuple(MessageEntity.de_json(item, bot) for item in snapshot["caption_entities"])
            markup = (InlineKeyboardMarkup.de_json(snapshot["reply_markup"], bot)
                      if snapshot["reply_markup"] else None)
        except (TypeError, ValueError, KeyError, AttributeError) as error:
            logger.warning("Stored caption snapshot could not be decoded (%s)", error_details(error))
            return None, "bad_snapshot"
        if any(entity is None for entity in entities):
            return None, "bad_snapshot"
        return EditTarget(snapshot["chat_id"], snapshot["message_id"], snapshot["caption"] or "",
                          entities, markup, snapshot["show_caption_above_media"]), None

    def tracked(self, callback):
        """Wrap a non-blocking handler so shutdown can wait for (and, if needed, cancel) it."""
        @functools.wraps(callback)
        async def run(update, context):
            task = asyncio.current_task()
            if task is not None:
                self.inflight_tasks.add(task)
            try:
                return await callback(update, context)
            finally:
                if task is not None:
                    self.inflight_tasks.discard(task)
        return run

    # ------------------------------------------------------------------ lifecycle

    def prepare_startup(self):
        """Recover interrupted searches and detect an outage longer than Telegram's update buffer."""
        now = time.time()
        try:
            self.attributions.recover_interrupted()
        except sqlite3.Error as error:
            logger.error("Could not recover interrupted searches (%s)", error_details(error))
        try:
            last_seen = self.attributions.get_setting(HEARTBEAT_KEY)
            if (isinstance(last_seen, (int, float)) and not isinstance(last_seen, bool)
                    and now - last_seen >= OUTAGE_GAP_SECONDS):
                self.attributions.set_setting(SNAPSHOT_VALID_AFTER_KEY, now)
                self.snapshot_valid_after = now
                logger.warning("The bot was offline for %.1f hours, longer than Telegram keeps updates. "
                               "Captions stored before this start are not used for edits; those posts "
                               "go to review instead.", (now - last_seen) / 3600)
            # Application.initialize() has just called getMe successfully: Telegram is reachable.
            self.attributions.set_setting(HEARTBEAT_KEY, now)
        except sqlite3.Error as error:
            logger.error("Could not check the outage gap (%s)", error_details(error))

    async def start_retries(self, application):
        self.prepare_startup()
        self.launch_retry_task(application, RETRY_STARTUP_DELAY_SECONDS)

    def launch_retry_task(self, application, initial_delay):
        task = asyncio.get_running_loop().create_task(self.retry_pending(application, initial_delay),
                                                      name="picsourcer-retries")
        task.add_done_callback(functools.partial(self._retry_task_done, application))
        self.retry_task = task
        return task

    def _retry_task_done(self, application, task):
        if self.shutting_down or task is not self.retry_task:
            return
        if task.cancelled():
            logger.error("Retry loop was cancelled unexpectedly; restarting it")
        elif task.exception() is not None:
            logger.error("Retry loop stopped unexpectedly; restarting it (%s)", error_details(task.exception()))
        else:
            logger.error("Retry loop exited unexpectedly; restarting it")
        self.launch_retry_task(application, RETRY_INTERVAL_SECONDS)

    async def stop_retries(self):
        task = self.retry_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.wait({task}, timeout=SHUTDOWN_CANCEL_SECONDS)

    async def drain_inflight(self, timeout):
        """Wait for in-flight handlers up to `timeout`, then cancel the rest.

        A cancelled post keeps its `searching` job, which is recovered at the next start.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            current = asyncio.current_task()
            pending = {task for task in self.inflight_tasks if not task.done() and task is not current}
            if not pending:
                return
            remaining = deadline - loop.time()
            if remaining <= 0:
                logger.warning("Cancelling in-flight work at shutdown count=%s; interrupted posts are "
                               "recovered at the next start", len(pending))
                for task in pending:
                    task.cancel()
                await asyncio.wait(pending, timeout=SHUTDOWN_CANCEL_SECONDS)
                return
            await asyncio.wait(pending, timeout=remaining)

    def request_shutdown(self):
        """Signal handler: a bounded graceful stop on the first signal, an immediate stop on the second."""
        if self.shutdown_task is None:
            logger.info("Stop signal received; finishing in-flight posts for up to %s seconds",
                        SHUTDOWN_GRACE_SECONDS)
            self.shutting_down = True
            self.shutdown_task = asyncio.get_running_loop().create_task(self.graceful_shutdown())
            return
        logger.warning("Second stop signal received; stopping now")
        for task in list(self.inflight_tasks):
            task.cancel()
        self.stop_application()

    async def graceful_shutdown(self):
        self.shutting_down = True
        try:
            await self.stop_retries()
            await self.drain_inflight(SHUTDOWN_GRACE_SECONDS)
            # stop_running() is ignored between post_init and Application.start(); wait briefly for it.
            loop = asyncio.get_running_loop()
            deadline = loop.time() + SHUTDOWN_CANCEL_SECONDS
            while (self.application is not None and not getattr(self.application, "running", True)
                   and loop.time() < deadline):
                await asyncio.sleep(0.1)
        finally:
            self.stop_application()

    def stop_application(self):
        if self.application is not None:
            self.application.stop_running()

    async def on_post_stop(self, application):
        """PTB post_stop hook: make sure no retry or post task outlives the application."""
        self.shutting_down = True
        await self.stop_retries()
        await self.drain_inflight(SHUTDOWN_GRACE_SECONDS)

    def install_signal_handlers(self, loop):
        try:
            for stop_signal in (signal.SIGINT, signal.SIGTERM):
                loop.add_signal_handler(stop_signal, self.request_shutdown)
        except (NotImplementedError, RuntimeError, ValueError):
            return False
        return True

    async def cleanup(self):
        """Cleanup resources before shutdown"""
        logger.info("Starting cleanup process...")
        self.shutting_down = True
        await self.stop_retries()
        if self.shutdown_task is not None and not self.shutdown_task.done():
            self.shutdown_task.cancel()
            await asyncio.wait({self.shutdown_task}, timeout=SHUTDOWN_CANCEL_SECONDS)
        await self.providers.close()
        await self.image_searcher.cleanup()
        self.attributions.db.close()
        logger.info("Cleanup completed")

    # ------------------------------------------------------------- admin commands

    async def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        await update.message.reply_text(
            "PicSourcer finds artist sources for images posted in your channels.\n"
            "Use /add_channel to add a channel, /list_channels to see monitored channels, "
            "or /help for all commands."
        )

    @staticmethod
    def channel_argument(context):
        return context.args[0].strip() if context.args else ""

    async def add_channel(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle the /add_channel command"""
        if not context.args:
            await update.message.reply_text(
                "Please provide the channel ID.\n"
                "Forward a message from your channel to @userinfobot to get the ID."
            )
            return

        channel_id = self.channel_argument(context)
        if not CHANNEL_ID_PATTERN.fullmatch(channel_id):
            await update.message.reply_text(
                "Invalid channel ID format. The ID should start with '-100' followed by digits."
            )
            return

        try:
            bot_member = await context.bot.get_chat_member(chat_id=channel_id, user_id=context.bot.id)
        except Exception as error:
            kind, _ = classify_telegram_error(error)
            if kind == "retry":
                await update.message.reply_text("Telegram could not be reached. Please try again in a minute.")
            elif isinstance(error, BadRequest) and "chat not found" in str(error).lower():
                await update.message.reply_text(
                    "Channel not found. Please make sure:\n"
                    "1. The channel ID is correct\n"
                    "2. The bot is a member of the channel\n"
                    "3. The bot is an admin in the channel"
                )
            else:
                await update.message.reply_text(
                    "Failed to add channel. Please make sure:\n"
                    "1. The bot is a member of the channel\n"
                    "2. The bot is an admin in the channel\n"
                    "3. The channel ID is correct"
                )
            logger.error("Error adding channel %s (%s)", channel_id, error_details(error))
            return

        # Plain members have no can_edit_messages attribute at all.
        if not getattr(bot_member, "can_edit_messages", False):
            await update.message.reply_text(
                "The bot is not an admin in this channel or lacks editing permissions.\n"
                "Please add the bot as an admin with the following permissions:\n"
                "- Edit messages\n"
                "Then try adding the channel again."
            )
            return

        try:
            add_monitored_channel(channel_id)
        except OSError:
            logger.exception("Could not save channel %s", channel_id)
            await update.message.reply_text("Could not save the channel. Monitoring was not changed.")
            return
        await update.message.reply_text(
            f"Channel {channel_id} has been added to the monitoring list.\n"
            "The bot will now automatically add source links to new image posts."
        )
        logger.info("Added channel %s to monitoring list", channel_id)

    async def list_channels(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle the /list_channels command"""
        channels = get_monitored_channels()
        problem = config.channel_state_error()
        if problem:
            await update.message.reply_text(
                f"The saved channel list could not be loaded (reason: {problem}). No channel is monitored, "
                "and /add_channel and /delete_channel are refused until the file monitored_channels.json "
                "in the data directory is fixed by hand."
            )
            return
        if not channels:
            await update.message.reply_text("No channels are currently being monitored.")
            return

        entries = []
        for channel in channels:
            status = "🔴 Stopped" if channel in self.stopped_channels else "🟢 Active"
            try:
                chat = await context.bot.get_chat(channel)
                channel_name = chat.title or "Unknown Channel"
            except Exception as error:
                logger.error("Failed to get info for channel %s (%s)", channel, error_details(error))
                channel_name = "Unknown Channel"
            markdown = (f"📺 *{escape_markdown(channel_name, version=2)}*\n"
                        f"   ID: `{escape_markdown(channel, version=2, entity_type='code')}`\n"
                        f"   Status: {status}\n\n")
            plain = f"📺 {channel_name}\n   ID: {channel}\n   Status: {status}\n\n"
            entries.append((markdown, plain))

        chunks = []
        markdown, plain = "📋 *Currently monitored channels:*\n\n", "📋 Currently monitored channels:\n\n"
        for entry_markdown, entry_plain in entries:
            if len(markdown) + len(entry_markdown) > LIST_CHUNK_CHARACTERS and markdown.strip():
                chunks.append((markdown, plain))
                markdown, plain = "", ""
            markdown += entry_markdown
            plain += entry_plain
        chunks.append((markdown, plain))
        for chunk_markdown, chunk_plain in chunks:
            try:
                await update.message.reply_text(chunk_markdown.rstrip(), parse_mode="MarkdownV2")
            except BadRequest as error:
                logger.warning("Channel list could not be sent as MarkdownV2 (%s)", error_details(error))
                await update.message.reply_text(chunk_plain.rstrip()[:4096])

    async def review_source(self, update, context):
        post_id = context.args[0] if context.args else ""
        if not post_id:
            rows = self.attributions.pending_reviews()
            listing = "\n".join(row["post_id"] + (" (caption too long)" if row["state"] == "too_long" else "")
                                for row in rows)
            await update.message.reply_text(listing or "No pending source reviews.")
            return
        job = self.attributions.review(post_id)
        record = self.attributions.post_image(post_id)
        if not job and not record:
            await update.message.reply_text("No pending evidence or known image for that post.")
            return
        lines = [post_id]
        if record:
            lines.append(f"Image ID: {record['unique_id']}")
        if not job:
            await update.message.reply_text("\n".join(lines))
            return
        lines.append(f"State: {job['state']}")
        try:
            evidence = json.loads(job["evidence"])
        except (TypeError, ValueError):
            evidence = {}
        if not isinstance(evidence, dict):
            evidence = {}
        source = evidence.get("source")
        if isinstance(source, dict) and source.get("url"):
            lines.append("Suggested source: " + str(source["url"]))
        if evidence.get("reason"):
            lines.append(f"Reason: {evidence['reason']}")
        for candidate in (evidence.get("candidates") or [])[:12]:
            if not isinstance(candidate, dict):
                continue
            artists = ", ".join(str(name) for name in candidate.get("artists") or ()) or "artist unknown"
            lines.append(f"{candidate.get('provider')} ({candidate.get('match')}): {candidate.get('url')}"
                         f" | {artists}")
        lines.extend(str(lead) for lead in (evidence.get("leads") or [])[:5])
        await update.message.reply_text("\n".join(lines)[:3800], disable_web_page_preview=True)

    async def verify_source(self, update, context):
        args = context.args or []
        if len(args) < 4 or not safe_url(args[2]) or not POST_ID_PATTERN.fullmatch(args[0]):
            await update.message.reply_text("Usage: /verify_source POST_ID IMAGE_ID HTTPS_URL Artist Name")
            return
        post_id, unique_id, url = args[:3]
        names = artist_names([" ".join(args[3:])])
        channel_id, _ = split_post_id(post_id)
        async with self.post_lock(post_id):
            revision = self.channel_revisions.get(channel_id, 0)
            record = self.attributions.post_image(post_id)
            if not record or not names or not is_monitored_channel(channel_id):
                await update.message.reply_text("A known image in a monitored channel and an artist name are required.")
                return
            if record["unique_id"] != unique_id:
                await update.message.reply_text("The image ID changed. Use /review_source for the current image ID.")
                return
            try:
                image = await download_image(record["file_id"], context.bot)
                fingerprint = await asyncio.to_thread(perceptual_hash, image)
            except (ImageDownloadError, OSError, ValueError, MemoryError, Image.DecompressionBombError):
                await update.message.reply_text("The post image could not be downloaded or fingerprinted.")
                return
            current = self.attributions.post_image(post_id)
            if (current is None or current["unique_id"] != unique_id
                    or revision != self.channel_revisions.get(channel_id, 0)):
                await update.message.reply_text("The image or channel changed while you were verifying it.")
                return

            candidate = Candidate("admin", url, "Source", "exact", names, "verified_original")
            self.attributions.remember(hashlib.sha256(image).hexdigest(), fingerprint, candidate, unique_id)
            reply = await self.apply_verified(context.bot, post_id, candidate, revision)
        await update.message.reply_text(reply)

    async def apply_verified(self, bot, post_id, candidate, revision):
        """Apply an admin-verified source (post lock held) and return a reply that says what really happened."""
        job = self.attributions.get_job(post_id)
        if job is None:
            return "Verified source saved for this image. The caption was left as it was."
        if job["state"] == "gone":
            return "Verified source saved. The post was deleted, so there is no caption to update."
        block = self.post_block(post_id, revision)
        if block in PERMANENT_BLOCKS:
            return "Verified source saved for this image. The post was edited, so the caption was left as it was."
        target, problem = self.edit_target(post_id, bot)
        if target is None:
            # Keep the admin's choice with the job, but never promise an edit that cannot happen.
            self.attributions.save_review(job, Outcome(candidate, [], {}, [], "admin"))
            return ("Verified source saved. The caption was NOT updated: "
                    f"{_SNAPSHOT_PROBLEMS.get(problem, problem)}. Edit the post by hand if needed.")
        self.attributions.set_pending(post_id, candidate)
        if block == "paused":
            return "Verified source saved. The caption will be updated after /pause off."
        if block == "stopped":
            return f"Verified source saved. The caption will be updated after /resume {split_post_id(post_id)[0]}."
        permission = await self.edit_permission(bot, split_post_id(post_id)[0])
        if permission is None:
            return ("Verified source saved. Telegram could not be reached; the retry queue will update "
                    "the caption automatically.")
        if permission is False:
            self.attributions.mark_edit_failed(post_id, "forbidden")
            return "Verified source saved. The caption was NOT updated: the bot cannot edit messages in this channel."
        result, _ = await self.apply_source(bot, post_id, candidate, revision, target)
        return {
            "updated": "Verified source saved and caption updated.",
            "too_long": "Verified source saved. The caption was NOT updated: the original caption has no room "
                        "for the credit.",
            "retry": "Verified source saved. Telegram refused the edit for now; the retry queue will update "
                     "the caption automatically.",
            "gone": "Verified source saved. The post was deleted, so there is no caption to update.",
            "forbidden": "Verified source saved. The caption was NOT updated: the bot is not allowed to edit "
                         "this post.",
            "blocked": "Verified source saved. The caption was NOT updated: the post or its channel changed "
                       "meanwhile.",
        }.get(result, "Verified source saved. The caption was NOT updated: Telegram rejected the edit. "
                      "It stays in /review_source.")

    async def register_artist(self, update, context):
        parts = " ".join(context.args).split("|")
        if len(parts) != 3:
            await update.message.reply_text("Usage: /artist_account Artist Name | Alias | HTTPS_ACCOUNT_URL")
            return
        name, alias, account = (part.strip() for part in parts)
        if not name or not alias or not safe_url(account):
            await update.message.reply_text("Provide a name, alias and a valid HTTPS account URL.")
            return
        self.attributions.register_artist(name, alias, account)
        await update.message.reply_text("Artist account saved.")

    async def pause_bot(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /pause (toggle) and /pause on|off; the state survives restarts."""
        argument = context.args[0].strip().lower() if context.args else ""
        if not argument:
            paused = not self.is_paused
        elif argument in {"on", "yes", "true", "1"}:
            paused = True
        elif argument in {"off", "no", "false", "0"}:
            paused = False
        else:
            await update.message.reply_text("Usage: /pause, /pause on or /pause off")
            return
        try:
            self.attributions.set_paused(paused)
        except sqlite3.Error as error:
            logger.error("Could not save the pause state (%s)", error_details(error))
            await update.message.reply_text("Could not save the pause state. Nothing was changed.")
            return
        self.is_paused = paused
        status = "paused" if paused else "resumed"
        await update.message.reply_text(
            f"Bot has been {status}. "
            f"{'No new posts will be processed.' if paused else 'Now processing new posts.'}"
        )
        logger.info("Bot %s by admin command", status)

    async def stop_channel(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle the /stop command to disable updates for a specific channel"""
        if not context.args:
            await update.message.reply_text(
                "Please provide the channel ID.\n"
                "Usage: /stop <channel_id>"
            )
            return

        channel_id = self.channel_argument(context)
        if not CHANNEL_ID_PATTERN.fullmatch(channel_id):
            await update.message.reply_text(
                "Invalid channel ID format. The ID should start with '-100' followed by digits."
            )
            return

        if not is_monitored_channel(channel_id):
            await update.message.reply_text(
                "This channel is not in the monitored list.\n"
                "Use /list_channels to see monitored channels."
            )
            return

        try:
            self.attributions.set_channel_stopped(channel_id, True)
        except sqlite3.Error as error:
            logger.error("Could not save the stop state of channel %s (%s)", channel_id, error_details(error))
            await update.message.reply_text("Could not save the channel state. Nothing was changed.")
            return
        self.stopped_channels.add(channel_id)
        await update.message.reply_text(
            f"Updates for channel {channel_id} have been stopped.\n"
            "The bot will no longer modify posts in this channel.\n"
            "Use /resume <channel_id> to resume updates."
        )
        logger.info("Updates stopped for channel %s", channel_id)

    async def resume_channel(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle the /resume command to re-enable updates for a specific channel"""
        if not context.args:
            await update.message.reply_text(
                "Please provide the channel ID.\n"
                "Usage: /resume <channel_id>"
            )
            return

        channel_id = self.channel_argument(context)
        if channel_id not in self.stopped_channels:
            await update.message.reply_text(
                "This channel is not stopped.\n"
                "Use /list_channels to see monitored channels."
            )
            return

        try:
            self.attributions.set_channel_stopped(channel_id, False)
        except sqlite3.Error as error:
            logger.error("Could not save the stop state of channel %s (%s)", channel_id, error_details(error))
            await update.message.reply_text("Could not save the channel state. Nothing was changed.")
            return
        self.stopped_channels.discard(channel_id)
        await update.message.reply_text(
            f"Updates for channel {channel_id} have been resumed.\n"
            "The bot will now process new posts in this channel."
        )
        logger.info("Updates resumed for channel %s", channel_id)

    async def delete_channel(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle the /delete_channel command"""
        if not context.args:
            await update.message.reply_text(
                "Please provide the channel ID.\n"
                "Usage: /delete_channel <channel_id>"
            )
            return

        channel_id = self.channel_argument(context)
        if not CHANNEL_ID_PATTERN.fullmatch(channel_id):
            await update.message.reply_text(
                "Invalid channel ID format. The ID should start with '-100' followed by digits."
            )
            return

        if not is_monitored_channel(channel_id):
            await update.message.reply_text(
                "This channel is not in the monitored list.\n"
                "Use /list_channels to see monitored channels."
            )
            return

        try:
            remove_monitored_channel(channel_id)
        except OSError:
            logger.exception("Could not save removal of channel %s", channel_id)
            await update.message.reply_text("Could not save the removal. Monitoring was not changed.")
            return

        self.channel_revisions[channel_id] = self.channel_revisions.get(channel_id, 0) + 1
        note = ""
        try:
            self.attributions.set_channel_stopped(channel_id, False)
            self.stopped_channels.discard(channel_id)
        except sqlite3.Error as error:
            logger.error("Could not clear the stop state of channel %s (%s)", channel_id, error_details(error))
            note = "\nNote: its saved stop state could not be cleared; it stays stopped if you add it again."
        try:
            self.attributions.clear_channel_posts(channel_id)
        except sqlite3.Error as error:
            # Jobs of unmonitored channels are never selected, so leftovers are harmless.
            logger.error("Could not clear stored posts of channel %s (%s)", channel_id, error_details(error))
        for post_id in list(self.review_messages):
            if post_id.startswith(f"{channel_id}:"):
                self.review_messages.pop(post_id)
        await update.message.reply_text(
            f"Channel {channel_id} has been removed from the monitoring list.\n"
            "The bot will no longer process posts from this channel." + note
        )
        logger.info("Removed channel %s from monitoring list", channel_id)

    async def help_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        await update.message.reply_text(
            "PicSourcer commands\n\n"
            "/add_channel <channel_id> — monitor a channel\n"
            "/delete_channel <channel_id> — remove a channel\n"
            "/list_channels — list monitored channels\n"
            "/stop <channel_id> — pause a channel\n"
            "/resume <channel_id> — resume a channel\n"
            "/pause [on|off] — pause or resume processing for all channels (no argument toggles)\n"
            "/review_source [post_id] — show pending attribution reviews\n"
            "/verify_source <post_id> <image_id> <url> <artist> — save a verified attribution\n"
            "/artist_account <name> | <alias> | <url> — register a verified artist account"
        )

    async def error_handler(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Handle errors in the telegram-python-bot library"""
        logger.error("Exception while handling an update (%s)", error_details(context.error))

    # --------------------------------------------------------------- channel posts

    async def handle_channel_post(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle new channel posts"""
        active_post = None
        message = update.channel_post
        if not message:
            return

        channel_id = str(message.chat_id)
        post_id = f"{channel_id}:{message.message_id}"
        log_context = post_context.set(post_id)
        started = time.monotonic()
        notify = False
        try:
            if self.is_paused:
                logger.debug("Skipping post processing - bot is paused")
                return

            if channel_id in self.stopped_channels:
                logger.debug("Skipping post processing - channel is stopped")
                return

            if self.start_time and message.date and message.date.timestamp() < self.start_time:
                logger.debug("Skipping old message from before bot start")
                return

            if not is_monitored_channel(channel_id):
                logger.debug("Channel %s is not in monitored list", channel_id)
                return

            if post_id in self.active_posts or self.attributions.is_edited(post_id):
                logger.debug("Skipping already edited or in-progress post")
                return

            attachment = self.attachment(message)
            if attachment is None:
                logger.debug("Skipping post without a supported image attachment")
                return
            self.active_posts.add(post_id)
            active_post = post_id
            logger.debug("Processing attachment type=%s reported_bytes=%s",
                         "photo" if message.photo else "document", attachment.file_size)
            revision = self.channel_revisions.get(channel_id, 0)
            file_id, unique_id = attachment.file_id, attachment.file_unique_id

            # Durable intake record before any slow work: a killed process leaves a retry behind.
            if not self.attributions.begin(post_id, file_id, unique_id, **self.snapshot_fields(message)):
                logger.debug("A finished job already exists for this post")
                return
            # Every later write is conditional on this row: an owner edit (mark_edited), an admin
            # decision or /delete_channel while the slow work runs must win over this intake.
            intake_job = self.attributions.job(post_id)
            if self.shutting_down:
                logger.info("Shutting down; the post is searched after the next start")
                return

            permission = await self.edit_permission(context.bot, channel_id)
            if permission is None:
                # Transient: keep the job and let the retry loop check again soon.
                self.attributions.queue(post_id, file_id, unique_id,
                                        Outcome(None, [], {"Telegram": "permission_check_failed"}, []),
                                        create=False)
                return
            if permission is False:
                self.attributions.record_skip(post_id, "no_edit_permission", expect=intake_job)
                return
            if self.post_block(post_id, revision) in PERMANENT_BLOCKS:
                return

            candidate = self.attributions.known(unique_id=unique_id)
            outcome = Outcome(candidate, [], {}, [], "verified_cache" if candidate else None)
            if candidate:
                logger.debug("Verified attribution cache hit by Telegram file identity")
            else:
                try:
                    image = await download_image(file_id, context.bot)
                except ImageDownloadError as error:
                    logger.warning("Download failed code=%s retryable=%s", error.code, error.retryable)
                    if not error.retryable:
                        self.attributions.record_skip(post_id, error.code, expect=intake_job)
                        return
                    outcome = Outcome(None, [], {"Telegram": error.code}, [])
                else:
                    outcome = await self.search_pipeline.search(image, unique_id)
                    self.log_search(post_id, outcome)
                    permanent = self.permanent_reason(outcome)
                    if permanent:
                        self.attributions.record_skip(post_id, permanent, expect=intake_job)
                        return

            async with self.post_lock(post_id):
                notify = await self.finish_intake(context.bot, message, post_id, attachment, outcome, revision)
            if notify:
                await self.notify_review(context.bot, post_id)

        except Exception as error:
            logger.error("Error handling channel post (%s)", error_details(error))
        finally:
            if active_post:
                self.active_posts.discard(active_post)
            logger.debug("Post processing finished elapsed_seconds=%.3f", time.monotonic() - started)
            post_context.reset(log_context)

    async def finish_intake(self, bot, message, post_id, attachment, outcome, revision):
        """Apply or queue the intake result while the post lock is held; returns whether to notify."""
        block = self.post_block(post_id, revision)
        if block in PERMANENT_BLOCKS:
            logger.debug("Post can no longer be updated reason=%s", block)
            return False
        approved = self.attributions.known(unique_id=attachment.file_unique_id)
        candidate = approved or outcome.source
        reason = "verified_cache" if approved else outcome.reason
        if candidate is not None and not auto_publishable(candidate, reason):
            logger.info("Source held for review reason=not_auto_publishable")
            outcome = dataclasses.replace(outcome, source=candidate)
            candidate = None
        if candidate is None:
            self.remember_message(post_id, message)
            return self.attributions.queue(post_id, attachment.file_id, attachment.file_unique_id, outcome,
                                           create=False)
        if not self.attributions.set_pending(post_id, candidate):
            return False
        if block in SUSPENDED_BLOCKS:
            # /pause or /stop arrived during the search: the decision waits for resume.
            logger.info("Attribution saved; caption edit waits for resume reason=%s", block)
            self.remember_message(post_id, message)
            return False
        target, _ = self.edit_target(post_id, bot, message)
        result, notify = await self.apply_source(bot, post_id, candidate, revision, target)
        if result not in {"updated", "gone", "blocked"}:
            self.remember_message(post_id, message)
        return notify

    @staticmethod
    def permanent_reason(outcome):
        if outcome.reason in PERMANENT_OUTCOME_REASONS:
            return outcome.reason
        image_failure = outcome.failures.get("image")
        return image_failure if image_failure in PERMANENT_OUTCOME_REASONS else None

    async def edit_permission(self, bot, channel_id):
        """True/False when Telegram answered, None when the check failed transiently."""
        started = time.monotonic()
        try:
            member = await bot.get_chat_member(chat_id=channel_id, user_id=bot.id)
        except Exception as error:
            kind, _ = classify_telegram_error(error)
            if kind == "retry":
                logger.warning("Could not check bot permissions in %s; will retry (%s)",
                               channel_id, error_details(error))
                return None
            logger.warning("Bot cannot access channel %s (%s)", channel_id, error_details(error))
            return False
        allowed = bool(getattr(member, "can_edit_messages", False))
        logger.debug("Telegram edit permission channel=%s allowed=%s elapsed_seconds=%.3f",
                     channel_id, allowed, time.monotonic() - started)
        if not allowed:
            logger.warning("Bot lacks the edit-messages right in channel %s", channel_id)
        return allowed

    async def apply_source(self, bot, post_id, candidate, revision, target):
        """Apply one caption change while the caller holds the post lock; returns (result, notify).

        The caller has already recorded the decision with set_pending(); this method moves the
        job to its next state (mark_applied or mark_edit_failed).
        """
        source = source_dict(candidate)
        composed = compose_caption(target.caption, target.entities, source)
        if composed is None:
            logger.info("No room to append attribution (caption limit in UTF-16 units)")
            return "too_long", self.attributions.mark_edit_failed(post_id, "too_long")
        caption, entities = composed

        # An edit observed before submission invalidates this caption. Telegram has
        # no conditional edit endpoint for changes that arrive in flight.
        if not self.can_update_post(post_id, revision):
            return "blocked", False

        started = time.monotonic()
        logger.debug("Submitting Telegram caption edit characters=%s entities=%s keyboard=%s",
                     utf16_len(caption), len(entities), target.reply_markup is not None)
        try:
            await bot.edit_message_caption(
                chat_id=target.chat_id, message_id=target.message_id,
                caption=caption, caption_entities=entities,
                # Omitting reply_markup would remove the post's inline keyboard.
                reply_markup=target.reply_markup,
                show_caption_above_media=target.show_caption_above_media,
            )
        except Exception as error:
            kind, retry_after = classify_telegram_error(error)
            if kind != "not_modified":
                logger.warning("Caption update failed kind=%s after %.3fs (%s)",
                               kind, time.monotonic() - started, error_details(error))
                notify = self.attributions.mark_edit_failed(post_id, kind, retry_after)
                if kind == "gone":
                    self.review_messages.pop(post_id, None)
                return kind, notify

        self.attributions.mark_applied(post_id)
        self.review_messages.pop(post_id, None)
        logger.info("Updated attribution for %s edit_seconds=%.3f", post_id, time.monotonic() - started)
        return "updated", False

    async def remember_manual_edit(self, update, context):
        message = update.edited_channel_post
        if message is None:
            return
        channel_id = str(message.chat_id)
        if not is_monitored_channel(channel_id):
            return
        post_id = f"{channel_id}:{message.message_id}"
        attachment = self.attachment(message)
        if (attachment is None and post_id not in self.active_posts
                and self.attributions.post_image(post_id) is None and self.attributions.job(post_id) is None):
            # Text posts can never be attributed; remembering them only grows the table.
            return
        logger.debug("Observed Telegram edit for %s; invalidating pending caption changes", post_id)
        # Record the observed revision first, including during a pending API call.
        self.attributions.mark_edited(post_id)
        self.review_messages.pop(post_id, None)
        self.attributions.refresh_post_image(post_id, attachment)

    @staticmethod
    def log_search(post_id, outcome):
        for provider, reason in outcome.failures.items():
            logger.warning("%s search failed for %s (%s)", provider, post_id, reason)
        if outcome.source is None:
            logger.info("No usable source for %s (%s candidates)", post_id, len(outcome.candidates))
        elif outcome.source.evidence == "source_link":
            logger.info("Selected a %s source link without an artist credit for %s",
                        outcome.source.platform, post_id)

    def review_notification_problem(self):
        """Why review notifications are disabled, or None when they are enabled."""
        if ADMIN_ID is None:
            return "ADMIN_ID is not set"
        if not self.review_chat:
            return "PICSOURCER_REVIEW_CHAT_ID is not set"
        if self.review_chat != str(ADMIN_ID):
            if self.review_chat.strip() == str(ADMIN_ID):
                return "PICSOURCER_REVIEW_CHAT_ID contains whitespace"
            return "PICSOURCER_REVIEW_CHAT_ID differs from ADMIN_ID (only the admin's private chat is supported)"
        return None

    async def notify_review(self, bot, post_id):
        if ADMIN_ID is None or self.review_chat != str(ADMIN_ID):
            logger.debug("Review notification skipped reason=review_chat_not_configured_for_admin")
            return
        try:
            await bot.send_message(ADMIN_ID,
                                   f"PicSourcer review available. Use /review_source {post_id}")
        except Exception as error:
            logger.warning("Could not notify the review chat (%s)", type(error).__name__)

    # ------------------------------------------------------------------ retries

    async def retry_pending(self, application, initial_delay=0):
        """Supervised retry loop: a failing poll or job is logged and never stops the loop."""
        if initial_delay:
            await asyncio.sleep(initial_delay)
        while not self.shutting_down:
            try:
                await self.retry_round(application.bot)
            except Exception as error:
                logger.error("Retry poll failed (%s)", error_details(error))
            await asyncio.sleep(RETRY_INTERVAL_SECONDS)

    def last_telegram_contact(self):
        value = self.attributions.get_setting(HEARTBEAT_KEY)
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    def telegram_contact_lost(self, now=None):
        """True when Telegram has not been reached for longer than it keeps undelivered updates.

        An owner edit made during such a gap may never arrive, so stored snapshots must not be
        used for edits (checked at apply time, not only at startup).
        """
        try:
            last = self.last_telegram_contact()
        except sqlite3.Error as error:
            logger.warning("Could not read the last Telegram contact (%s)", error_details(error))
            return True
        return last is not None and (time.time() if now is None else now) - last > OUTAGE_GAP_SECONDS

    async def heartbeat(self, bot):
        """Confirm Telegram is reachable with a cheap getMe call, then record the contact time.

        If contact comes back after a gap longer than Telegram keeps updates, snapshots taken
        before now are no longer used for edits (same rule as at startup).
        """
        try:
            async with asyncio.timeout(HEARTBEAT_TIMEOUT_SECONDS):
                await bot.get_me()
        except Exception as error:
            logger.warning("Telegram is not reachable; contact time not updated (%s)", error_details(error))
            return False
        now = time.time()
        try:
            last = self.last_telegram_contact()
            if last is not None and now - last > OUTAGE_GAP_SECONDS:
                self.attributions.set_setting(SNAPSHOT_VALID_AFTER_KEY, now)
                self.snapshot_valid_after = now
                self.review_messages.clear()  # cached messages are as old as the snapshots
                logger.warning("Telegram was unreachable for %.1f hours, longer than it keeps updates. "
                               "Captions stored before now are not used for edits; those posts go to "
                               "review instead.", (now - last) / 3600)
            self.attributions.set_setting(HEARTBEAT_KEY, now)
        except sqlite3.Error as error:
            logger.warning("Could not record the Telegram contact time (%s)", error_details(error))
            return False
        return True

    def maybe_prune(self):
        now = time.monotonic()
        if self.last_prune is not None and now - self.last_prune < PRUNE_INTERVAL_SECONDS:
            return
        try:
            removed = self.attributions.prune_edited()
        except sqlite3.Error as error:
            logger.warning("Could not prune edited-post markers (%s)", error_details(error))
            return
        self.last_prune = now
        logger.debug("Pruned edited-post markers count=%s", removed)

    async def retry_round(self, bot):
        await self.heartbeat(bot)
        self.maybe_prune()
        eligible = [] if self.is_paused else [
            channel for channel in get_monitored_channels() if channel not in self.stopped_channels
        ]
        jobs = self.attributions.due_jobs(eligible, exclude=self.active_posts)
        permissions = {}
        for job in jobs:
            if self.shutting_down:
                return
            log_context = post_context.set(job["post_id"])
            try:
                await self.retry_job(bot, job, permissions)
            except Exception as error:
                logger.error("Retry job failed (%s)", error_details(error))
                try:
                    await self.handle_job_crash(bot, job)
                except Exception as crash_error:
                    logger.warning("Could not record the job crash (%s)", error_details(crash_error))
            finally:
                post_context.reset(log_context)

    async def handle_job_crash(self, bot, job):
        """Postpone a crashed job; after MAX_JOB_CRASHES crashes close it instead of retrying forever."""
        post_id = job["post_id"]
        # Never let one crashing job occupy the head of the queue.
        crashes = self.attributions.record_crash(post_id, RETRY_CRASH_POSTPONE_SECONDS)
        if crashes < MAX_JOB_CRASHES:
            return
        async with self.post_lock(post_id):
            current = self.attributions.job(post_id)
            if current is None or current["due"] is None:
                return
            logger.warning("Job crashed %s times; closing it state=%s", crashes, current["state"])
            if current["state"] == "apply_pending":
                notify = self.attributions.mark_edit_failed(post_id, "failed")
            else:
                notify = self.attributions.record_skip(post_id, "internal_error", expect=current)
        if notify:
            await self.notify_review(bot, post_id)

    async def retry_job(self, bot, job, permissions=None):
        permissions = {} if permissions is None else permissions
        post_id = job["post_id"]
        channel_id, _ = split_post_id(post_id)
        revision = self.channel_revisions.get(channel_id, 0)
        block = self.post_block(post_id, revision)
        if block == "edited":
            self.attributions.mark_edited(post_id)
            return
        if block is not None or post_id in self.active_posts:
            # Temporary (paused, stopped or busy) or the channel just went away: do not block the queue.
            self.attributions.postpone(post_id, SUSPENDED_POSTPONE_SECONDS)
            return
        if channel_id not in permissions:
            permissions[channel_id] = await self.edit_permission(bot, channel_id)
        permission = permissions[channel_id]
        if permission is None:
            self.attributions.postpone(post_id, PERMISSION_RETRY_SECONDS)
            return
        if permission is False:
            self.attributions.postpone(post_id, NO_PERMISSION_POSTPONE_SECONDS)
            return

        self.active_posts.add(post_id)
        try:
            if job["state"] == "apply_pending":
                notify = await self.retry_apply(bot, job, revision)
            else:
                notify = await self.retry_search(bot, job, revision)
        finally:
            self.active_posts.discard(post_id)
        if notify:
            await self.notify_review(bot, post_id)

    async def retry_apply(self, bot, job, revision):
        """Apply a decided attribution (apply_pending) from the stored snapshot; no search."""
        post_id = job["post_id"]
        async with self.post_lock(post_id):
            if self.attributions.job(post_id) != job or self.shutting_down:
                return False
            if not self.can_update_post(post_id, revision):
                return False
            candidate = decode_candidate(job["pending_source"])
            if candidate is None:
                logger.warning("Pending attribution could not be decoded; sending to review")
                return self.attributions.mark_edit_failed(post_id, "failed")
            target, problem = self.edit_target(post_id, bot)
            if target is None:
                logger.info("Caption edit not possible reason=%s; sending to review", problem)
                return self.attributions.mark_edit_failed(post_id, "failed")
            _, notify = await self.apply_source(bot, post_id, candidate, revision, target)
            return notify

    async def retry_skip(self, job, reason):
        """Record a permanent skip found by a retry, only if the job is unchanged (post lock held).

        The download and search run without the lock, so an admin decision (/verify_source), an
        owner edit or /delete_channel may have changed or deleted the row meanwhile.
        """
        post_id = job["post_id"]
        async with self.post_lock(post_id):
            if self.attributions.job(post_id) != job:
                logger.debug("Job changed during the retry; skip not recorded reason=%s", reason)
                return False
            return self.attributions.record_skip(post_id, reason, expect=job)

    async def retry_search(self, bot, job, revision):
        """Search again for a `retry` job or an interrupted `searching` job, then apply or record it."""
        post_id = job["post_id"]
        logger.debug("Starting delayed retry state=%s attempt=%s", job["state"], job["attempt"] + 1)
        try:
            image = await download_image(job["file_id"], bot)
        except ImageDownloadError as error:
            logger.warning("Retry download failed code=%s retryable=%s", error.code, error.retryable)
            if not error.retryable:
                return await self.retry_skip(job, error.code)
            outcome = Outcome(None, [], {"Telegram": error.code}, [])
        else:
            try:
                outcome = await self.search_pipeline.search(image, job["unique_id"])
            except Exception as error:
                logger.error("Retry search failed for %s (%s)", post_id, error_details(error))
                outcome = Outcome(None, [], {"retry": "failed"}, [])
        permanent = self.permanent_reason(outcome)
        if permanent:
            return await self.retry_skip(job, permanent)
        self.log_search(post_id, outcome)
        if self.shutting_down:
            # Never record an attempt that the shutdown may have spoiled.
            return False

        async with self.post_lock(post_id):
            if self.attributions.job(post_id) != job:
                return False
            block = self.post_block(post_id, revision)
            if block in PERMANENT_BLOCKS:
                return False
            approved = self.attributions.known(unique_id=job["unique_id"])
            candidate = approved or outcome.source
            reason = "verified_cache" if approved else outcome.reason
            if candidate is not None and not auto_publishable(candidate, reason):
                logger.info("Source held for review reason=not_auto_publishable")
                outcome = dataclasses.replace(outcome, source=candidate)
                candidate = None
            if candidate is None:
                return self.attributions.finish_attempt(job, outcome)
            if block in SUSPENDED_BLOCKS:
                self.attributions.set_pending(post_id, candidate)
                return False
            target, problem = self.edit_target(post_id, bot)
            if target is None:
                logger.info("Found a source but cannot edit reason=%s; sending to review", problem)
                return self.attributions.finish_attempt(job, dataclasses.replace(outcome, source=candidate))
            self.attributions.set_pending(post_id, candidate, delay=APPLY_GRACE_SECONDS)
            _, notify = await self.apply_source(bot, post_id, candidate, revision, target)
            return notify

    # ------------------------------------------------------------------- startup

    def register_admin_commands(self, application):
        if ADMIN_ID is None:
            logger.warning("Set ADMIN_ID to a valid Telegram user ID to enable private commands")
            return

        admin_dm = filters.ChatType.PRIVATE & filters.User(user_id=ADMIN_ID) & filters.UpdateType.MESSAGE
        commands = {
            "start": self.start,
            "help": self.help_command,
            "add_channel": self.add_channel,
            "delete_channel": self.delete_channel,
            "list_channels": self.list_channels,
            "pause": self.pause_bot,
            "stop": self.stop_channel,
            "resume": self.resume_channel,
            "review_source": self.review_source,
            "verify_source": self.verify_source,
            "artist_account": self.register_artist,
        }
        for command, callback in commands.items():
            # Slow commands (network calls, downloads) must not stall update dispatch, which
            # would delay edited_channel_post handling (WR-05). They take the post lock as needed.
            slow = command in SLOW_ADMIN_COMMANDS
            application.add_handler(CommandHandler(command, self.tracked(callback) if slow else callback,
                                                   filters=admin_dm, block=not slow))

    def register_handlers(self, application):
        self.register_admin_commands(application)
        application.add_handler(MessageHandler(
            filters.ChatType.CHANNEL & filters.UpdateType.EDITED_CHANNEL_POST,
            self.remember_manual_edit,
        ))
        application.add_handler(MessageHandler(
            filters.ChatType.CHANNEL & filters.UpdateType.CHANNEL_POST &
            (filters.PHOTO | filters.Document.IMAGE),
            self.tracked(self.handle_channel_post), block=False,
        ))
        application.add_error_handler(self.error_handler)

    def log_startup_warnings(self):
        problem = self.review_notification_problem()
        if problem:
            logger.warning("Review notifications are disabled: %s. Set PICSOURCER_REVIEW_CHAT_ID to the "
                           "ADMIN_ID value to receive them.", problem)

    def run(self):
        """Run the bot with service support"""
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            self.application = (Application.builder().token(TELEGRAM_BOT_TOKEN)
                                .post_init(self.start_retries).post_stop(self.on_post_stop).build())
            self.start_time = time.time()
            enabled = [name for name in (*FALLBACKS, "e621 metadata")
                       if name.casefold() in self.providers.enabled]
            logger.info("Bot starting at timestamp: %s; providers=%s OCR=%s admin_configured=%s "
                        "review_notifications=%s monitored_channels=%s paused=%s stopped_channels=%s",
                        self.start_time, ", ".join(["Fluffle", *enabled]),
                        config.OCR_ENABLED, ADMIN_ID is not None,
                        self.review_notification_problem() is None,
                        len(get_monitored_channels()), self.is_paused, len(self.stopped_channels))
            self.log_startup_warnings()

            self.register_handlers(self.application)

            loop.run_until_complete(self.image_searcher.start())
            logger.info("Image searcher (Fluffle) initialized")

            # Our own handlers give in-flight posts a bounded grace period (CR-04); fall back to
            # PTB's immediate stop where the loop cannot install signal handlers.
            stop_signals = None if self.install_signal_handlers(loop) else (signal.SIGINT, signal.SIGTERM)
            self.application.run_polling(
                allowed_updates=Update.ALL_TYPES,
                stop_signals=stop_signals,
                close_loop=False,
            )

        except Exception as e:
            logger.error("Critical startup error (%s)", error_details(e))
            sys.exit(1)
        finally:
            try:
                loop.run_until_complete(self.cleanup())
                loop.run_until_complete(loop.shutdown_asyncgens())
                loop.run_until_complete(loop.shutdown_default_executor())
            finally:
                asyncio.set_event_loop(None)
                loop.close()
            logger.info("Bot shutdown complete")


if __name__ == "__main__":
    SourceBot().run()
