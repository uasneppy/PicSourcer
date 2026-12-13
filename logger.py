import logging
from contextvars import ContextVar
from logging.handlers import RotatingFileHandler
from pathlib import Path
from traceback import extract_tb

from config import LOG_LEVEL, LOG_FORMAT, LOGS_DIR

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


def setup_logger():
    logger = logging.getLogger("SourceBot")
    logger.setLevel(LOG_LEVEL)
    logger.propagate = False

    formatter = PostFormatter(LOG_FORMAT)
    handlers = (
        logging.StreamHandler(),
        RotatingFileHandler(LOGS_DIR / "bot.log", maxBytes=1024 * 1024, backupCount=5),
    )
    for handler in handlers:
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    return logger


logger = setup_logger()
