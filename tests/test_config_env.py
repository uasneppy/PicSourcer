"""Environment parsing and the monitored-channel file (WR-11, WR-12, WR-14)."""
import json
import logging

import pytest

import config


@pytest.mark.parametrize("raw, expected", [("info", "INFO"), (" Warning ", "WARNING"), ("warn", "WARNING"),
                                           ("", "DEBUG"), ("verbose", "DEBUG"), ("error", "ERROR")])
def test_log_level_is_case_insensitive_with_fallback(raw, expected):
    assert config.parse_log_level(raw, warnings=[]) == expected
    logging.getLogger("picsourcer-test").setLevel(config.parse_log_level(raw, warnings=[]))


@pytest.mark.parametrize("raw, expected", [("", 30), ("  ", 30), ("abc", 30), ("0", 5), ("-3", 5),
                                           ("45", 45), ("9999", 120)])
def test_fluffle_timeout_is_bounded(raw, expected):
    assert config.env_int("FLUFFLE_TIMEOUT", 30, 5, 120, environ={"FLUFFLE_TIMEOUT": raw}, warnings=[]) == expected


@pytest.mark.parametrize("raw, expected", [("0", 256), ("-1", 256), ("2048", 2048), ("", 2048), ("x", 2048)])
def test_max_dimension_is_bounded(raw, expected):
    value = config.env_int("FLUFFLE_MAX_DIMENSION", 2048, 256, 4096,
                           environ={"FLUFFLE_MAX_DIMENSION": raw}, warnings=[])
    assert value == expected


def test_invalid_int_is_reported_without_the_raw_value():
    warnings = []
    config.env_int("FLUFFLE_LIMIT", 32, 8, 32, environ={"FLUFFLE_LIMIT": "s3cr3t"}, warnings=warnings)
    assert warnings and "s3cr3t" not in warnings[0]


@pytest.mark.parametrize("raw, expected", [("1", True), ("TRUE", True), ("yes", True), ("on", True),
                                           ("0", False), ("false", False), ("No", False), ("off", False),
                                           ("", True), ("maybe", True)])
def test_bool_parsing(raw, expected):
    assert config.env_bool("FLUFFLE_INCLUDE_NSFW", True, environ={"FLUFFLE_INCLUDE_NSFW": raw},
                           warnings=[]) is expected


@pytest.mark.parametrize("raw, expected", [
    ("exact,tossUp", {"exact", "tossup"}),
    ("exact;toss-up", {"exact", "tossup"}),
    ("EXACT tossup", {"exact", "tossup"}),
    ("", {"exact"}),
    ("garbage", {"exact"}),
    ("exact,bogus", {"exact"}),
    ("alternative", {"alternative"}),
])
def test_accepted_matches(raw, expected):
    warnings = []
    assert config.parse_accepted_matches(raw, warnings=warnings) == expected
    assert config.parse_accepted_matches(raw, warnings=[]) <= set(config.MATCH_ORDER)


def test_effective_settings_are_logged_once(caplog):
    class Recorder:
        def __init__(self):
            self.lines = []

        def info(self, message, *args):
            self.lines.append(("info", message % args))

        def warning(self, message, *args):
            self.lines.append(("warning", message % args))

        def error(self, message, *args):
            self.lines.append(("error", message % args))

    recorder = Recorder()
    assert config.log_effective_settings(recorder, force=True) is True
    assert recorder.lines[0][0] == "info" and "accepted_matches=" in recorder.lines[0][1]
    assert "max_file_bytes=20971520" in recorder.lines[0][1]
    assert config.log_effective_settings(recorder) is False


def test_max_file_size_is_the_bot_api_limit():
    assert config.MAX_FILE_SIZE == 20 * 1024 * 1024


# --------------------------------------------------------------------- WR-11


def test_missing_file_uses_env(tmp_path):
    channels, error = config.load_channels(tmp_path / "missing.json",
                                           {"MONITORED_CHANNELS": " -1001234567890 , -1001234567890,bad"},
                                           warnings=[])
    assert channels == ["-1001234567890"] and error is None


@pytest.mark.parametrize("content, code", [("{not json", "unreadable"), ("null", "not_a_list"),
                                           ('"-1001234567890"', "not_a_list"), ('{"a": 1}', "not_a_list")])
def test_bad_file_never_falls_back_to_env(tmp_path, content, code):
    path = tmp_path / "monitored_channels.json"
    path.write_text(content, encoding="utf-8")
    channels, error = config.load_channels(path, {"MONITORED_CHANNELS": "-1009999999999"}, warnings=[])
    assert channels == [] and error == code


@pytest.mark.parametrize("content", ["", "\n", "  \n\t \r\n"])
def test_empty_or_whitespace_file_means_no_channels_and_is_writable(tmp_path, monkeypatch, content):
    # WR-06: the repository's own monitored_channels.json is exactly "\n"; a touched file is empty.
    path = tmp_path / "monitored_channels.json"
    path.write_text(content, encoding="utf-8")
    channels, error = config.load_channels(path, {"MONITORED_CHANNELS": "-1009999999999"}, warnings=[])
    assert channels == [] and error is None
    monkeypatch.setattr(config, "CHANNELS_FILE", path)
    monkeypatch.setitem(config._CHANNEL_STATE, "load_error", error)
    monkeypatch.setattr(config, "MONITORED_CHANNELS", channels)
    config.add_monitored_channel("-1001234567890")
    assert json.loads(path.read_text(encoding="utf-8")) == ["-1001234567890"]


def test_non_empty_malformed_file_is_still_refused(tmp_path):
    path = tmp_path / "monitored_channels.json"
    path.write_text("\n[\"-1001234567890\",\n", encoding="utf-8")
    assert config.load_channels(path, {}, warnings=[]) == ([], "unreadable")


def test_file_entries_are_normalised(tmp_path):
    path = tmp_path / "monitored_channels.json"
    path.write_text(json.dumps([" -1001234567890", -1001234567890, "-1005555555555", "@name", None, True]),
                    encoding="utf-8")
    channels, error = config.load_channels(path, {}, warnings=[])
    assert channels == ["-1001234567890", "-1005555555555"] and error is None


def test_channel_writes_are_refused_after_a_load_error(tmp_path, monkeypatch):
    path = tmp_path / "monitored_channels.json"
    path.write_text("null", encoding="utf-8")
    monkeypatch.setattr(config, "CHANNELS_FILE", path)
    monkeypatch.setitem(config._CHANNEL_STATE, "load_error", "not_a_list")
    monkeypatch.setattr(config, "MONITORED_CHANNELS", [])
    with pytest.raises(OSError):
        config.add_monitored_channel("-1001234567890")
    with pytest.raises(config.ChannelStateError):
        config.remove_monitored_channel("-1001234567890")
    assert path.read_text(encoding="utf-8") == "null"


def test_channel_add_and_remove_strip_ids(tmp_path, monkeypatch):
    path = tmp_path / "monitored_channels.json"
    monkeypatch.setattr(config, "CHANNELS_FILE", path)
    monkeypatch.setitem(config._CHANNEL_STATE, "load_error", None)
    monkeypatch.setattr(config, "MONITORED_CHANNELS", [])
    config.add_monitored_channel(" -1001234567890 ")
    assert config.is_monitored_channel("-1001234567890 ")
    assert json.loads(path.read_text(encoding="utf-8")) == ["-1001234567890"]
    config.remove_monitored_channel("-1001234567890")
    assert json.loads(path.read_text(encoding="utf-8")) == []
