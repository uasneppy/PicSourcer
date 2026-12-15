"""Shared test setup: full isolation from the developer's or production's environment.

This runs before any project module is imported:
- `dotenv.load_dotenv` is replaced by a no-op, so config.py never reads a `.env` file;
- every environment variable that changes PicSourcer's behaviour is set to a known test value or
  removed, so results never depend on the shell, the container or a mounted `.env`;
- DATA_DIR is a fresh temporary directory.
Tests that need a provider key or a flag set it themselves (monkeypatch.setenv / setattr).
"""
import os
import sys
import tempfile

import dotenv


def _no_dotenv(*args, **kwargs):
    return False


dotenv.load_dotenv = _no_dotenv
try:
    import dotenv.main as _dotenv_main
    _dotenv_main.load_dotenv = _no_dotenv
except ImportError:  # pragma: no cover - dotenv layout differs
    pass

# Exact names read by config.py, providers.py, bot.py, logger.py and benchmark.py.
_CLEARED = (
    "MONITORED_CHANNELS", "LOG_LEVEL", "PICSOURCER_REVIEW_CHAT_ID", "PICSOURCER_PROVIDERS",
    "PICSOURCER_OCR", "PICSOURCER_E621_METADATA", "PICSOURCER_MAX_IMAGE_PIXELS", "PICSOURCER_LOG_FILE",
    "FLUFFLE_API_URL", "FLUFFLE_USER_AGENT", "FLUFFLE_INCLUDE_NSFW", "FLUFFLE_LIMIT", "FLUFFLE_PLATFORMS",
    "FLUFFLE_TIMEOUT", "FLUFFLE_MAX_DIMENSION", "FLUFFLE_ACCEPTED_MATCHES",
    "FUZZYSEARCH_API_KEY", "SAUCENAO_API_KEY", "GOOGLE_VISION_API_KEY", "PTB_TIMEDELTA",
)
for _name in list(os.environ):
    if _name in _CLEARED or _name.startswith(("PICSOURCER_", "FLUFFLE_")):
        del os.environ[_name]

_DATA = tempfile.mkdtemp(prefix="picsourcer-test-")
os.environ["DATA_DIR"] = _DATA
os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TEST-TOKEN-NOT-REAL"
os.environ["ADMIN_ID"] = "1"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
