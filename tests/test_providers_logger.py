"""logger.py: LOG_LEVEL parsing (WR-09), 10 MB rotation and the optional file handler."""
import logging
from logging.handlers import RotatingFileHandler

import pytest

import logger as logger_module
from logger import resolve_level, setup_logger


@pytest.mark.parametrize("value, expected", [
    ("DEBUG", (logging.DEBUG, True)), ("info", (logging.INFO, True)), (" Warning ", (logging.WARNING, True)),
    ("warn", (logging.WARNING, True)), ("20", (20, True)), ("verbose", (logging.INFO, False)),
    ("", (logging.INFO, False)), (None, (logging.INFO, False)),
])
def test_resolve_level(value, expected):
    assert resolve_level(value) == expected


def test_lowercase_level_does_not_crash_and_invalid_falls_back(tmp_path):
    test_logger = setup_logger("SourceBotTest", level="info", log_file=None)
    assert test_logger.level == logging.INFO
    test_logger = setup_logger("SourceBotTest", level="loud", log_file=None)
    assert test_logger.level == logging.INFO


def test_rotation_is_ten_megabytes_by_five(tmp_path):
    test_logger = setup_logger("SourceBotTest", level="DEBUG", log_file=tmp_path / "bot.log")
    [rotating] = [handler for handler in test_logger.handlers if isinstance(handler, RotatingFileHandler)]
    assert rotating.maxBytes == 10 * 1024 * 1024 and rotating.backupCount == 5
    # Re-running setup replaces handlers instead of duplicating them.
    test_logger = setup_logger("SourceBotTest", level="DEBUG", log_file=tmp_path / "bot.log")
    assert len(test_logger.handlers) == 2
    for handler in list(test_logger.handlers):
        test_logger.removeHandler(handler)
        handler.close()


def test_log_file_env(monkeypatch, tmp_path):
    monkeypatch.delenv("PICSOURCER_LOG_FILE", raising=False)
    assert logger_module.log_file_path() == logger_module.LOGS_DIR / "bot.log"
    monkeypatch.setenv("PICSOURCER_LOG_FILE", "none")
    assert logger_module.log_file_path() is None
    monkeypatch.setenv("PICSOURCER_LOG_FILE", str(tmp_path / "x.log"))
    assert logger_module.log_file_path() == tmp_path / "x.log"
    test_logger = setup_logger("SourceBotTest", level="DEBUG", log_file=None)
    assert not any(isinstance(handler, RotatingFileHandler) for handler in test_logger.handlers)
