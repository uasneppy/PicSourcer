import asyncio

import aiohttp
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError

from config import MAX_FILE_SIZE


class ImageDownloadError(Exception):
    def __init__(self, reason: str, *, retryable: bool = False):
        super().__init__(reason)
        self.retryable = retryable


async def download_image(file_id: str, bot) -> bytes:
    """Download the original image within the configured size limit."""
    try:
        file = await bot.get_file(file_id)
        if file.file_size is not None and file.file_size > MAX_FILE_SIZE:
            raise ImageDownloadError("image exceeds maximum allowed size")

        if not file.file_path:
            raise ImageDownloadError("Telegram did not return an image file path", retryable=True)

        timeout = aiohttp.ClientTimeout(total=30)
        async with aiohttp.ClientSession(trust_env=True, timeout=timeout) as session:
            async with session.get(file.file_path) as response:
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
                return bytes(image)
    except ImageDownloadError:
        raise
    except (BadRequest, aiohttp.InvalidURL) as error:
        # python-telegram-bot BadRequest inherits from NetworkError.
        raise ImageDownloadError(type(error).__name__) from error
    except (NetworkError, RetryAfter, aiohttp.ClientError, asyncio.TimeoutError) as error:
        raise ImageDownloadError(type(error).__name__, retryable=True) from error
    except TelegramError as error:
        raise ImageDownloadError(type(error).__name__) from error
