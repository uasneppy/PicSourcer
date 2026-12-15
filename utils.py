import asyncio
import io

import aiohttp
from PIL import Image, UnidentifiedImageError
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError

from config import MAX_FILE_SIZE, MAX_IMAGE_PIXELS
from logger import error_details, logger


def utf16_len(text) -> int:
    """Return the length of text in UTF-16 code units, the unit Telegram uses for limits and offsets."""
    return len((text or "").encode("utf-16-le")) // 2


class ImageDownloadError(Exception):
    """A download failure with a safe, author-written message and a short machine code."""

    def __init__(self, reason: str, *, retryable: bool = False, code: str = "download_failed"):
        super().__init__(reason)
        self.retryable = retryable
        self.code = code


def check_image_size(data: bytes) -> None:
    """Reject images whose header declares too many pixels, without decoding pixel data.

    Unrecognised data passes through; the search pipeline reports it as invalid_image.
    """
    try:
        with Image.open(io.BytesIO(data)) as image:
            width, height = image.size
    except Image.DecompressionBombError as error:
        raise ImageDownloadError("image dimensions exceed maximum allowed size",
                                 code="too_many_pixels") from error
    except (UnidentifiedImageError, OSError, ValueError):
        return
    if width * height > MAX_IMAGE_PIXELS:
        raise ImageDownloadError("image dimensions exceed maximum allowed size", code="too_many_pixels")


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
            raise ImageDownloadError("image exceeds maximum allowed size", code="too_large")

        if not file.file_path:
            raise ImageDownloadError("Telegram did not return an image file path", retryable=True,
                                     code="network_error")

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
                                             retryable=retryable, code=f"http_{response.status}")

                image = bytearray()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    image.extend(chunk)
                    if len(image) > MAX_FILE_SIZE:
                        raise ImageDownloadError("image exceeds maximum allowed size", code="too_large")

                if not image:
                    raise ImageDownloadError("Telegram returned an empty image", retryable=True,
                                             code="network_error")
                stage = "inspect"
                image = bytes(image)
                check_image_size(image)
                logger.debug("Telegram image downloaded bytes=%s total_seconds=%.3f",
                             len(image), loop.time() - started)
                return image
    except ImageDownloadError as error:
        logger.debug("Telegram image request failed stage=%s retryable=%s code=%s (%s)",
                     stage, error.retryable, error.code, error)
        raise
    except (BadRequest, aiohttp.InvalidURL) as error:
        # python-telegram-bot BadRequest inherits from NetworkError.
        logger.debug("Telegram image request failed stage=%s (%s)", stage, error_details(error))
        raise ImageDownloadError(type(error).__name__, code="bad_request") from error
    except RetryAfter as error:
        logger.debug("Telegram image request failed stage=%s (%s)", stage, error_details(error))
        raise ImageDownloadError(type(error).__name__, retryable=True, code="rate_limited") from error
    except (asyncio.TimeoutError, aiohttp.ServerTimeoutError) as error:
        logger.debug("Telegram image request failed stage=%s (%s)", stage, error_details(error))
        raise ImageDownloadError(type(error).__name__, retryable=True, code="timeout") from error
    except (NetworkError, aiohttp.ClientError) as error:
        logger.debug("Telegram image request failed stage=%s (%s)", stage, error_details(error))
        raise ImageDownloadError(type(error).__name__, retryable=True, code="network_error") from error
    except TelegramError as error:
        logger.debug("Telegram image request failed stage=%s (%s)", stage, error_details(error))
        raise ImageDownloadError(type(error).__name__, code="telegram_error") from error
    except Exception as error:  # noqa: BLE001 - e.g. a malformed getFile result inside PTB
        # Retryable: the transient retry cap and the retry schedule bound how often it is tried.
        logger.warning("Telegram image request failed unexpectedly stage=%s code=internal_error (%s)",
                       stage, error_details(error))
        raise ImageDownloadError(type(error).__name__, retryable=True, code="internal_error") from error
