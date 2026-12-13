import asyncio
import hashlib
import json
import os
import signal
import sys
import time
from pathlib import Path
from weakref import WeakValueDictionary

from PIL import Image
from telegram import MessageEntity, Update
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    filters,
    ContextTypes,
)
from config import (
    ADMIN_ID,
    DATA_DIR,
    TELEGRAM_BOT_TOKEN,
    is_monitored_channel,
    add_monitored_channel,
    remove_monitored_channel,
    get_monitored_channels,
    write_json_atomic,
)
from attribution import FALLBACKS, AttributionPipeline, AttributionStore, Outcome, perceptual_hash, source_dict
from image_search import ImageSearcher
from providers import Candidate, Providers, artist_names, safe_url
from utils import ImageDownloadError, download_image
from logger import error_details, logger, post_context

EDITED_POSTS_FILE = DATA_DIR / 'edited_posts.json'

class SourceBot:
    def __init__(self):
        self.image_searcher = ImageSearcher()
        self.providers = Providers()
        self.attributions = AttributionStore()
        self.search_pipeline = AttributionPipeline(self.image_searcher, self.providers, self.attributions)
        self.retry_task = None
        self.review_chat = os.getenv("PICSOURCER_REVIEW_CHAT_ID", "")
        self.review_messages = {}
        self.active_posts = set()
        self.post_locks = WeakValueDictionary()
        self.channel_revisions = {}
        self.application = None
        self.start_time = None
        self.is_paused = False
        self.stopped_channels = set()
        self.edited_posts = self._load_edited_posts()  # Track posts that have been edited with source info

        logger.info("Bot initialized")

    def _load_edited_posts(self) -> set:
        path = EDITED_POSTS_FILE
        if not path.exists():
            # Older foreground deployments stored this file in the working directory.
            path = Path("edited_posts.json")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return set(data)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError):
            logger.exception("Could not load edited-post state")
        return set()

    def _mark_edited(self, post_id):
        self.edited_posts.add(post_id)
        try:
            write_json_atomic(EDITED_POSTS_FILE, sorted(self.edited_posts))
        except OSError:
            logger.exception("Could not persist edited post %s", post_id)

    def post_lock(self, post_id):
        lock = self.post_locks.get(post_id)
        if lock is None:
            lock = asyncio.Lock()
            self.post_locks[post_id] = lock
        return lock

    def can_update_post(self, post_id, revision):
        channel_id = post_id.split(":", 1)[0]
        return (post_id not in self.edited_posts and not self.is_paused
                and channel_id not in self.stopped_channels and is_monitored_channel(channel_id)
                and revision == self.channel_revisions.get(channel_id, 0))

    @staticmethod
    def attachment(message):
        if message.photo:
            return message.photo[-1]
        document = message.document
        if document and (document.mime_type or "").startswith("image/"):
            return document
        return None

    async def cleanup(self):
        """Cleanup resources before shutdown"""
        logger.info("Starting cleanup process...")
        if self.retry_task:
            self.retry_task.cancel()
            await asyncio.gather(self.retry_task, return_exceptions=True)
        await self.providers.close()
        await self.image_searcher.cleanup()
        self.attributions.db.close()
        logger.info("Cleanup completed")

    async def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        await update.message.reply_text(
            "PicSourcer finds artist sources for images posted in your channels.\n"
            "Use /add_channel to add a channel, /list_channels to see monitored channels, "
            "or /help for all commands."
        )

    async def add_channel(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle the /add_channel command"""
        if not context.args:
            await update.message.reply_text(
                "Please provide the channel ID.\n"
                "Forward a message from your channel to @userinfobot to get the ID."
            )
            return

        channel_id = context.args[0]
        if not channel_id.startswith('-100'):
            await update.message.reply_text(
                "Invalid channel ID format. The ID should start with '-100'."
            )
            return

        try:
            bot_member = await context.bot.get_chat_member(
                chat_id=channel_id,
                user_id=context.bot.id
            )

            if not bot_member.can_edit_messages:
                await update.message.reply_text(
                    "The bot is not an admin in this channel or lacks editing permissions.\n"
                    "Please add the bot as an admin with the following permissions:\n"
                    "- Edit messages\n"
                    "Then try adding the channel again."
                )
                return

            add_monitored_channel(channel_id)
            await update.message.reply_text(
                f"Channel {channel_id} has been added to the monitoring list.\n"
                "The bot will now automatically add source links to new image posts."
            )
            logger.info(f"Added channel {channel_id} to monitoring list")

        except OSError:
            logger.exception("Could not save channel %s", channel_id)
            await update.message.reply_text("Could not save the channel. Monitoring was not changed.")
        except Exception as e:
            if "chat not found" in str(e).lower():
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
            logger.error("Error adding channel %s (%s)", channel_id, error_details(e))

    async def list_channels(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle the /list_channels command"""
        channels = get_monitored_channels()
        if not channels:
            await update.message.reply_text("No channels are currently being monitored.")
            return

        message = "📋 *Currently monitored channels:*\n\n"
        for channel in channels:
            try:
                chat = await context.bot.get_chat(channel)
                channel_name = chat.title or "Unknown Channel"
                status = "🔴 Stopped" if channel in self.stopped_channels else "🟢 Active"
                channel_name = self.escape_markdown_v2(channel_name)
                message += f"📺 *{channel_name}*\n   ID: `{channel}`\n   Status: {status}\n\n"
            except Exception as e:
                logger.error("Failed to get info for channel %s (%s)", channel, error_details(e))
                status = "🔴 Stopped" if channel in self.stopped_channels else "🟢 Active"
                message += f"📺 *Unknown Channel*\n   ID: `{channel}`\n   Status: {status}\n\n"

        await update.message.reply_text(message, parse_mode='MarkdownV2')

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
        try:
            if self.is_paused:
                logger.debug("Skipping post processing - bot is paused")
                return

            if channel_id in self.stopped_channels:
                logger.debug("Skipping post processing - channel is stopped")
                return

            if self.start_time and message.date and message.date.timestamp() < self.start_time:
                logger.debug(f"Skipping old message from before bot start: {message.message_id}")
                return

            if not is_monitored_channel(channel_id):
                logger.debug(f"Channel {channel_id} is not in monitored list")
                return

            if post_id in self.edited_posts or post_id in self.active_posts:
                logger.debug("Skipping already edited or in-progress post")
                return
            self.active_posts.add(post_id)
            active_post = post_id

            attachment = self.attachment(message)
            if attachment is None:
                logger.debug("Skipping post without a supported image attachment")
                return
            logger.debug("Processing attachment type=%s reported_bytes=%s",
                         "photo" if message.photo else "document", attachment.file_size)
            revision = self.channel_revisions.get(channel_id, 0)

            if not await self.has_edit_permission(context.bot, channel_id):
                return
            if not self.can_update_post(post_id, revision):
                return

            self.attributions.record_post(post_id, attachment.file_id, attachment.file_unique_id)
            candidate = self.attributions.known(unique_id=attachment.file_unique_id)
            if candidate:
                logger.debug("Verified attribution cache hit by Telegram file identity")
            outcome = Outcome(candidate, [], {}, [])
            if candidate is None:
                try:
                    image = await download_image(attachment.file_id, context.bot)
                except ImageDownloadError as error:
                    logger.warning("Download failed for %s (%s)", post_id, error)
                    if not error.retryable:
                        return
                    outcome = Outcome(None, [], {"Telegram": str(error)}, [])
                else:
                    outcome = await self.search_pipeline.search(image, attachment.file_unique_id)
                    self.log_search(post_id, outcome)
                    if outcome.failures.get("image") == "invalid_image":
                        return

            async with self.post_lock(post_id):
                if not self.can_update_post(post_id, revision):
                    return
                approved = self.attributions.known(unique_id=attachment.file_unique_id)
                candidate = approved or outcome.source
                if candidate and await self.apply_source(message, context.bot, source_dict(candidate),
                                                         post_id, revision) == "updated":
                    return
                if not self.can_update_post(post_id, revision):
                    return
                if len(self.review_messages) >= 1000:
                    self.review_messages.pop(next(iter(self.review_messages)))
                self.review_messages[post_id] = message
                if candidate:
                    outcome.source = candidate
                notify = self.attributions.queue(post_id, attachment.file_id,
                                                 attachment.file_unique_id, outcome)
            if notify:
                await self.notify_review(context.bot, post_id)

        except Exception as error:
            logger.error("Error handling channel post (%s)", error_details(error))
        finally:
            if active_post:
                self.active_posts.discard(active_post)
            logger.debug("Post processing finished elapsed_seconds=%.3f", time.monotonic() - started)
            post_context.reset(log_context)

    @staticmethod
    async def has_edit_permission(bot, channel_id):
        started = time.monotonic()
        try:
            member = await bot.get_chat_member(chat_id=channel_id, user_id=bot.id)
            allowed = bool(getattr(member, "can_edit_messages", False))
            logger.debug("Telegram edit permission channel=%s allowed=%s elapsed_seconds=%.3f",
                         channel_id, allowed, time.monotonic() - started)
            return allowed
        except Exception as error:
            logger.warning("Could not check bot permissions in %s (%s)", channel_id, error_details(error))
            return False

    async def apply_source(self, message, bot, source, post_id, revision):
        """Apply one serialized caption change while the caller holds the post lock."""
        author = source.get("author_nickname")
        if author == "BLUESKY_GENERIC_ATTRIBUTION":
            credit = "Автор на Bluesky 💎"
        elif author:
            credit = f"by {author}"
        else:
            credit = f"on {source.get('source_name') or 'Source'}"

        original = message.caption or ""
        prefix = original + "\n\n" if original else ""
        caption = prefix + credit
        # Telegram entity offsets are measured in UTF-16 code units.
        offset = len(prefix.encode("utf-16-le")) // 2
        length = len(credit.encode("utf-16-le")) // 2
        if len(caption) > 1024:
            logger.info("No room to append attribution to %s", post_id)
            return "too_long"
        entities = [
            *(message.caption_entities or ()),
            MessageEntity(MessageEntity.BOLD, offset, length),
            MessageEntity(MessageEntity.TEXT_LINK, offset, length, url=source["source_url"]),
        ]

        # An edit observed before submission invalidates this caption. Telegram has
        # no conditional edit endpoint for changes that arrive in flight.
        if not self.can_update_post(post_id, revision):
            return "blocked"

        started = time.monotonic()
        logger.debug("Submitting Telegram caption edit characters=%s entities=%s", len(caption), len(entities))
        try:
            await bot.edit_message_caption(
                chat_id=message.chat_id, message_id=message.message_id,
                caption=caption, caption_entities=entities,
                show_caption_above_media=getattr(message, "show_caption_above_media", None),
            )
        except BadRequest as error:
            if "message is not modified" not in str(error).lower():
                logger.warning("Telegram rejected caption update for %s after %.3fs (%s)",
                               post_id, time.monotonic() - started, error_details(error))
                return "failed"
        except Exception as error:
            logger.warning("Caption update failed for %s after %.3fs (%s)",
                           post_id, time.monotonic() - started, error_details(error))
            return "failed"

        self._mark_edited(post_id)
        self.attributions.remove(post_id)
        self.review_messages.pop(post_id, None)
        logger.info("Updated attribution for %s edit_seconds=%.3f", post_id, time.monotonic() - started)
        return "updated"

    async def remember_manual_edit(self, update, context):
        message = update.edited_channel_post
        channel_id = str(message.chat_id)
        if not is_monitored_channel(channel_id):
            return
        post_id = f"{channel_id}:{message.message_id}"
        logger.debug("Observed Telegram edit for %s; invalidating pending caption changes", post_id)
        # Record the observed revision immediately, including during a pending API call.
        self.edited_posts.add(post_id)
        self.attributions.refresh_post_image(post_id, self.attachment(message))
        self.attributions.remove(post_id)
        self.review_messages.pop(post_id, None)
        self._mark_edited(post_id)

    @staticmethod
    def log_search(post_id, outcome):
        for provider, reason in outcome.failures.items():
            logger.warning("%s search failed for %s (%s)", provider, post_id, reason)
        if outcome.source is None:
            logger.info("No usable source for %s (%s candidates)", post_id, len(outcome.candidates))
        elif outcome.source.evidence == "source_link":
            logger.info("Selected a %s source link without an artist credit for %s",
                        outcome.source.platform, post_id)

    async def notify_review(self, bot, post_id):
        if ADMIN_ID is None or self.review_chat != str(ADMIN_ID):
            logger.debug("Review notification skipped reason=review_chat_not_configured_for_admin")
            return
        try:
            await bot.send_message(ADMIN_ID,
                                   f"PicSourcer review available. Use /review_source {post_id}")
        except Exception as error:
            logger.warning("Could not notify the review chat (%s)", type(error).__name__)

    async def review_source(self, update, context):
        post_id = context.args[0] if context.args else ""
        if not post_id:
            posts = self.attributions.db.execute(
                "SELECT post_id FROM jobs WHERE evidence IS NOT NULL ORDER BY created DESC LIMIT 20"
            ).fetchall()
            listing = "\n".join(row["post_id"] for row in posts)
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
        evidence = json.loads(job["evidence"])
        if evidence["source"]:
            lines.append("Suggested source: " + evidence["source"]["url"])
        for candidate in evidence["candidates"][:12]:
            lines.append(f"{candidate['provider']} ({candidate['match']}): {candidate['url']}"
                         f" | {', '.join(candidate['artists']) or 'artist unknown'}")
        lines.extend(evidence["leads"][:5])
        await update.message.reply_text("\n".join(lines)[:3800], disable_web_page_preview=True)

    async def verify_source(self, update, context):
        if len(context.args) < 4 or not safe_url(context.args[2]):
            await update.message.reply_text("Usage: /verify_source POST_ID IMAGE_ID HTTPS_URL Artist Name")
            return
        post_id, unique_id, url = context.args[:3]
        names = artist_names([" ".join(context.args[3:])])
        channel_id = post_id.split(":", 1)[0]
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
            except (ImageDownloadError, OSError, ValueError, Image.DecompressionBombError):
                await update.message.reply_text("The post image could not be downloaded or fingerprinted.")
                return
            current = self.attributions.post_image(post_id)
            if (current is None or current["unique_id"] != unique_id
                    or revision != self.channel_revisions.get(channel_id, 0)):
                await update.message.reply_text("The image or channel changed while you were verifying it.")
                return

            candidate = Candidate("admin", url, "Source", "exact", names, "verified_original")
            self.attributions.remember(hashlib.sha256(image).hexdigest(), fingerprint, candidate, unique_id)
            job = self.attributions.job(post_id)
            if job:
                # Persist the admin's choice before any network request. Future retries
                # must never replace it with their previously computed outcome.
                self.attributions.save_review(job, Outcome(candidate, [], {}, []))
            message = self.review_messages.get(post_id)
            result = "blocked"
            if (message and self.can_update_post(post_id, revision)
                    and await self.has_edit_permission(context.bot, channel_id)):
                result = await self.apply_source(message, context.bot, source_dict(candidate), post_id, revision)

        if result == "updated":
            reply = "Verified source saved and caption updated."
        elif result == "too_long":
            reply = "Verified source saved. The original caption has no room for the credit."
        elif self.attributions.review(post_id):
            reply = "Verified source saved. Caption update is still pending."
        else:
            reply = "Verified source saved for this image. The caption was left as it was."
        await update.message.reply_text(reply)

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

    async def retry_pending(self, application):
        while True:
            eligible = [] if self.is_paused else [
                channel for channel in get_monitored_channels() if channel not in self.stopped_channels
            ]
            for job in self.attributions.due_jobs(eligible):
                log_context = post_context.set(job["post_id"])
                try:
                    await self.retry_job(application.bot, job)
                finally:
                    post_context.reset(log_context)
            await asyncio.sleep(60)

    async def retry_job(self, bot, job):
        post_id = job["post_id"]
        channel_id = post_id.split(":", 1)[0]
        revision = self.channel_revisions.get(channel_id, 0)
        if (not self.can_update_post(post_id, revision) or post_id in self.active_posts
                or self.attributions.job(post_id) != job):
            return
        retryable = True
        logger.debug("Starting delayed retry attempt=%s", job["attempt"] + 1)
        try:
            image = await download_image(job["file_id"], bot)
            outcome = await self.search_pipeline.search(image, job["unique_id"])
            retryable = outcome.failures.get("image") != "invalid_image"
        except ImageDownloadError as error:
            outcome = Outcome(None, [], {"Telegram": str(error)}, [])
            retryable = error.retryable
        except Exception as error:
            logger.error("Retry failed for %s (%s)", post_id, error_details(error))
            outcome = Outcome(None, [], {"retry": "failed"}, [])
        self.log_search(post_id, outcome)

        async with self.post_lock(post_id):
            current = self.attributions.job(post_id)
            if current != job or not self.can_update_post(post_id, revision):
                return
            retained = self.review_messages.get(post_id)
            if outcome.source and retained and await self.has_edit_permission(bot, channel_id):
                result = await self.apply_source(retained, bot, source_dict(outcome.source), post_id, revision)
                if result == "updated":
                    return
            if not self.can_update_post(post_id, revision):
                return
            notify = self.attributions.finish_attempt(job, outcome, retryable=retryable)
        if notify:
            await self.notify_review(bot, post_id)

    async def start_retries(self, application):
        self.retry_task = asyncio.create_task(self.retry_pending(application))

    async def pause_bot(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle the /pause command to toggle bot's processing state"""
        self.is_paused = not self.is_paused
        status = "paused" if self.is_paused else "resumed"
        await update.message.reply_text(f"Bot has been {status}. {'No new posts will be processed.' if self.is_paused else 'Now processing new posts.'}")
        logger.info(f"Bot {status} by user command")

    async def stop_channel(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle the /stop command to disable updates for a specific channel"""
        if not context.args:
            await update.message.reply_text(
                "Please provide the channel ID.\n"
                "Usage: /stop <channel_id>"
            )
            return

        channel_id = context.args[0]
        if not channel_id.startswith('-100'):
            await update.message.reply_text(
                "Invalid channel ID format. The ID should start with '-100'."
            )
            return

        if not is_monitored_channel(channel_id):
            await update.message.reply_text(
                "This channel is not in the monitored list.\n"
                "Use /list_channels to see monitored channels."
            )
            return

        self.stopped_channels.add(channel_id)
        await update.message.reply_text(
            f"Updates for channel {channel_id} have been stopped.\n"
            "The bot will no longer modify posts in this channel.\n"
            "Use /resume <channel_id> to resume updates."
        )
        logger.info(f"Updates stopped for channel {channel_id}")

    async def resume_channel(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle the /resume command to re-enable updates for a specific channel"""
        if not context.args:
            await update.message.reply_text(
                "Please provide the channel ID.\n"
                "Usage: /resume <channel_id>"
            )
            return

        channel_id = context.args[0]
        if channel_id not in self.stopped_channels:
            await update.message.reply_text(
                "This channel is not stopped.\n"
                "Use /list_channels to see monitored channels."
            )
            return

        self.stopped_channels.remove(channel_id)
        await update.message.reply_text(
            f"Updates for channel {channel_id} have been resumed.\n"
            "The bot will now process new posts in this channel."
        )
        logger.info(f"Updates resumed for channel {channel_id}")

    async def delete_channel(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle the /delete_channel command"""
        if not context.args:
            await update.message.reply_text(
                "Please provide the channel ID.\n"
                "Usage: /delete_channel <channel_id>"
            )
            return

        channel_id = context.args[0]
        if not channel_id.startswith('-100'):
            await update.message.reply_text(
                "Invalid channel ID format. The ID should start with '-100'."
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

        self.stopped_channels.discard(channel_id)
        self.channel_revisions[channel_id] = self.channel_revisions.get(channel_id, 0) + 1
        self.attributions.clear_channel_posts(channel_id)
        for post_id in list(self.review_messages):
            if post_id.startswith(f"{channel_id}:"):
                self.review_messages.pop(post_id)
        await update.message.reply_text(
            f"Channel {channel_id} has been removed from the monitoring list.\n"
            "The bot will no longer process posts from this channel."
        )
        logger.info(f"Removed channel {channel_id} from monitoring list")

    async def help_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        await update.message.reply_text(
            "PicSourcer commands\n\n"
            "/add_channel <channel_id> — monitor a channel\n"
            "/delete_channel <channel_id> — remove a channel\n"
            "/list_channels — list monitored channels\n"
            "/stop <channel_id> — pause a channel\n"
            "/resume <channel_id> — resume a channel\n"
            "/pause — toggle processing for all channels\n"
            "/review_source [post_id] — show pending attribution reviews\n"
            "/verify_source <post_id> <image_id> <url> <artist> — save a verified attribution\n"
            "/artist_account <name> | <alias> | <url> — register a verified artist account"
        )

    async def error_handler(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Handle errors in the telegram-python-bot library"""
        logger.error("Exception while handling an update (%s)", error_details(context.error))


    def escape_markdown_v2(self, text):
        """Escape special characters for MarkdownV2 format"""
        special_chars = ['_', '*', '[', ']', '(', ')', '~', '`', '>', '#', '+', '-', '=', '|', '{', '}', '.', '!']
        escaped_text = text
        for char in special_chars:
            escaped_text = escaped_text.replace(char, f'\\{char}')
        return escaped_text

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
            application.add_handler(CommandHandler(command, callback, filters=admin_dm))

    def run(self):
        """Run the bot with service support"""
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            self.application = Application.builder().token(TELEGRAM_BOT_TOKEN).post_init(self.start_retries).build()
            self.start_time = time.time()
            enabled = [name for name in (*FALLBACKS, "e621 metadata")
                       if name.casefold() in self.providers.enabled]
            logger.info("Bot starting at timestamp: %s; providers=%s OCR=%s admin_configured=%s "
                        "review_notifications=%s monitored_channels=%s",
                        self.start_time, ", ".join(["Fluffle", *enabled]),
                        os.getenv("PICSOURCER_OCR") == "1", ADMIN_ID is not None,
                        ADMIN_ID is not None and self.review_chat == str(ADMIN_ID),
                        len(get_monitored_channels()))

            self.register_admin_commands(self.application)
            self.application.add_handler(MessageHandler(
                filters.ChatType.CHANNEL & filters.UpdateType.EDITED_CHANNEL_POST,
                self.remember_manual_edit,
            ))
            self.application.add_handler(MessageHandler(
                filters.ChatType.CHANNEL & filters.UpdateType.CHANNEL_POST &
                (filters.PHOTO | filters.Document.IMAGE),
                self.handle_channel_post, block=False,
            ))

            self.application.add_error_handler(self.error_handler)

            loop.run_until_complete(self.image_searcher.start())
            logger.info("Image searcher (Fluffle) initialized")

            self.application.run_polling(
                allowed_updates=Update.ALL_TYPES,
                stop_signals=(signal.SIGINT, signal.SIGTERM),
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
