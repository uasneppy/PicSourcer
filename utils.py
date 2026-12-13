import asyncio

import aiohttp
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError

from config import MAX_FILE_SIZE
from logger import error_details, logger


class ImageDownloadError(Exception):
    def __init__(self, reason: str, *, retryable: bool = False):
        super().__init__(reason)
        self.retryable = retryable


async def download_image(file_id: str, bot) -> bytes:
    """Download the original image within the configured size limit."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    stage = "getFile"
    try:
        file = await bot.get_file(file_id)
        logger.debug("Telegram getFile completed seconds=%.3f reported_bytes=%s",
                     loop.time() - started, file.file_size)
        if file.file_size is not None and file.file_size > MAX_FILE_SIZE:
            raise ImageDownloadError("image exceeds maximum allowed size")

        if not file.file_path:
            raise ImageDownloadError("Telegram did not return an image file path", retryable=True)

        stage = "download"
        download_start = loop.time()
        timeout = aiohttp.ClientTimeout(total=30)
        async with aiohttp.ClientSession(trust_env=True, timeout=timeout) as session:
            async with session.get(file.file_path) as response:
                logger.debug("Telegram file response status=%s headers_seconds=%.3f content_length=%s",
                             response.status, loop.time() - download_start, response.content_length)
                if response.status != 200:
                    retryable = response.status in {408, 429} or 500 <= response.status < 600
                    raise ImageDownloadError(f"Telegram download returned HTTP {response.status}",
                                             retryable=retryable)

                image = bytearray()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    image.extend(chunk)
                    if len(image) > MAX_FILE_SIZE:
                        raise ImageDownloadError("image exceeds maximum allowed size")

                if not image:
                    raise ImageDownloadError("Telegram returned an empty image", retryable=True)
                logger.debug("Telegram image downloaded bytes=%s total_seconds=%.3f",
                             len(image), loop.time() - started)
                return bytes(image)
    except ImageDownloadError as error:
        logger.debug("Telegram image request failed stage=%s retryable=%s (%s)", stage, error.retryable, error)
        raise
    except (BadRequest, aiohttp.InvalidURL) as error:
        # python-telegram-bot BadRequest inherits from NetworkError.
        logger.debug("Telegram image request failed stage=%s (%s)", stage, error_details(error))
        raise ImageDownloadError(type(error).__name__) from error
    except (NetworkError, RetryAfter, aiohttp.ClientError, asyncio.TimeoutError) as error:
        logger.debug("Telegram image request failed stage=%s (%s)", stage, error_details(error))
        raise ImageDownloadError(type(error).__name__, retryable=True) from error
    except TelegramError as error:
        logger.debug("Telegram image request failed stage=%s (%s)", stage, error_details(error))
        raise ImageDownloadError(type(error).__name__) from error
