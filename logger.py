import logging
import os
from contextvars import ContextVar
from logging.handlers import RotatingFileHandler
from pathlib import Path
from traceback import extract_tb

from config import LOG_LEVEL, LOG_FORMAT, LOGS_DIR

# File rotation: 10 MB x 5 backups keeps a useful window even at DEBUG.
LOG_MAX_BYTES = 10 * 1024 * 1024
LOG_BACKUP_COUNT = 5
# PICSOURCER_LOG_FILE: unset -> DATA_DIR/logs/bot.log; "none"/"off"/"0" -> stderr only; else a path.
# benchmark.py sets "none" so it never writes into the live bot's rotating log.
_DISABLED_LOG_FILE = {"none", "off", "0", "false", "-"}

post_context = ContextVar("post_context", default=None)


class PostFormatter(logging.Formatter):
    def format(self, record):
        message = super().format(record)
        post_id = post_context.get()
        return f"{message} [post={post_id}]" if post_id else message


def error_details(error):
    """Describe an exception chain without exception text, URLs or local values."""
    chain = []
    while error is not None and len(chain) < 4:
        frames = extract_tb(error.__traceback__, limit=-2)
        location = ", ".join(f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}"
                             for frame in frames)
        errno = getattr(error, "errno", None)
        details = f"{type(error).__name__} errno={errno}" if isinstance(errno, int) else type(error).__name__
        chain.append(f"{details} at {location}" if location else details)
        error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
    return " <- ".join(chain)


def resolve_level(value):
    """Return ``(level, valid)`` for a LOG_LEVEL value, case-insensitively; invalid means INFO."""
    name = str(value if value is not None else "").strip().upper()
    if name.isdecimal():
        return int(name), True
    level = logging.getLevelNamesMapping().get(name)
    return (level, True) if isinstance(level, int) else (logging.INFO, False)


def log_file_path():
    """Return the log file path chosen by PICSOURCER_LOG_FILE, or None for stderr-only logging."""
    configured = os.getenv("PICSOURCER_LOG_FILE")
    if configured is None or not configured.strip():
        return LOGS_DIR / "bot.log"
    if configured.strip().casefold() in _DISABLED_LOG_FILE:
        return None
    return Path(configured.strip())


def setup_logger(name="SourceBot", *, level=LOG_LEVEL, log_file=...):
    logger = logging.getLogger(name)
    resolved, valid = resolve_level(level)
    logger.setLevel(resolved)
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    path = log_file_path() if log_file is ... else log_file
    formatter = PostFormatter(LOG_FORMAT)
    handlers = [logging.StreamHandler()]
    if path is not None:
        handlers.append(RotatingFileHandler(path, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT,
                                            encoding="utf-8"))
    for handler in handlers:
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    if not valid:
        # Never crash-loop on a LOG_LEVEL typo; the value itself is not logged.
        logger.warning("LOG_LEVEL is not a valid level name; using INFO")
    return logger


logger = setup_logger()
