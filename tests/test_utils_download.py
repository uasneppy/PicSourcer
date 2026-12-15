"""utf16_len (WR-13) and the 20 MB / pixel-capped download path (WR-14) with fakes only."""
import io
from types import SimpleNamespace

import pytest
from PIL import Image

import utils
from utils import ImageDownloadError, check_image_size, utf16_len


@pytest.mark.parametrize("text, expected", [("", 0), (None, 0), ("abc", 3), ("🦊", 2), ("а🦊b", 4),
                                           ("é", 1), ("👩‍💻", 5)])
def test_utf16_len(text, expected):
    assert utf16_len(text) == expected


def test_caption_with_emoji_exceeds_limit_in_utf16_only():
    caption = "🦊" * 520
    assert len(caption) <= 1024 < utf16_len(caption)


def png(width, height):
    buffer = io.BytesIO()
    Image.new("L", (width, height)).save(buffer, format="PNG")
    return buffer.getvalue()


def test_check_image_size_rejects_huge_dimensions_from_the_header(monkeypatch):
    monkeypatch.setattr(utils, "MAX_IMAGE_PIXELS", 1000)
    check_image_size(png(30, 30))
    with pytest.raises(ImageDownloadError) as error:
        check_image_size(png(40, 40))
    assert error.value.code == "too_many_pixels" and not error.value.retryable


def test_check_image_size_lets_unknown_data_through():
    check_image_size(b"not an image")


class FakeContent:
    def __init__(self, data):
        self.data = data

    async def iter_chunked(self, size):
        for start in range(0, len(self.data), size):
            yield self.data[start:start + size]


class FakeResponse:
    def __init__(self, data, status=200):
        self.status = status
        self.content_length = len(data)
        self.content = FakeContent(data)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    response = None

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url):
        return FakeSession.response


class FakeBot:
    def __init__(self, size):
        self.size = size

    async def get_file(self, file_id):
        return SimpleNamespace(file_size=self.size, file_path="https://files.invalid/file")


@pytest.fixture
def fake_http(monkeypatch):
    monkeypatch.setattr(utils.aiohttp, "ClientSession", FakeSession)
    return FakeSession


async def test_ten_megabyte_image_downloads(fake_http):
    data = png(10, 10) + b"\0" * (10 * 1024 * 1024)
    fake_http.response = FakeResponse(data)
    assert await utils.download_image("id", FakeBot(len(data))) == data


async def test_over_limit_is_non_retryable_with_code(fake_http):
    fake_http.response = FakeResponse(b"x")
    with pytest.raises(ImageDownloadError) as error:
        await utils.download_image("id", FakeBot(21 * 1024 * 1024))
    assert error.value.code == "too_large" and not error.value.retryable


async def test_http_503_is_retryable_with_transient_code(fake_http):
    fake_http.response = FakeResponse(b"", status=503)
    with pytest.raises(ImageDownloadError) as error:
        await utils.download_image("id", FakeBot(10))
    assert error.value.retryable and error.value.code == "http_503"


class BrokenBot:
    async def get_file(self, file_id):
        # e.g. PTB failing to parse a malformed getFile result
        raise AttributeError("'bool' object has no attribute 'get'")


async def test_unexpected_exception_becomes_retryable_internal_error():
    # WR-08: never an unclassified exception that the retry loop can only postpone forever.
    with pytest.raises(ImageDownloadError) as error:
        await utils.download_image("id", BrokenBot())
    assert error.value.code == "internal_error" and error.value.retryable
    assert isinstance(error.value.__cause__, AttributeError)
