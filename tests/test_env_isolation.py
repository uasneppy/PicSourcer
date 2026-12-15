"""The suite never reads a .env file and never inherits behaviour-changing settings (WR-11)."""
import os

import dotenv

import config
import providers


def test_dotenv_is_neutralised_before_config_import(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("PICSOURCER_OCR=1\nGOOGLE_VISION_API_KEY=from-dotenv\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert dotenv.load_dotenv(env_file) is False
    assert config.load_dotenv(env_file) is False
    assert "GOOGLE_VISION_API_KEY" not in os.environ


def test_behaviour_changing_settings_have_test_values():
    for name in ("PICSOURCER_PROVIDERS", "PICSOURCER_OCR", "PICSOURCER_E621_METADATA", "FLUFFLE_INCLUDE_NSFW",
                 "FLUFFLE_ACCEPTED_MATCHES", "LOG_LEVEL", "FUZZYSEARCH_API_KEY", "SAUCENAO_API_KEY",
                 "GOOGLE_VISION_API_KEY", "MONITORED_CHANNELS", "PICSOURCER_REVIEW_CHAT_ID"):
        assert name not in os.environ, name
    assert os.environ["TELEGRAM_BOT_TOKEN"] == "123456:TEST-TOKEN-NOT-REAL"
    assert config.ADMIN_ID == 1
    assert providers.Providers().enabled == set()
    assert config.OCR_ENABLED is False and config.LOG_LEVEL == "DEBUG"
    assert config.ACCEPTED_MATCHES == {"exact", "tossup"}
