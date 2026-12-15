"""The production database has the schema from git HEAD (bba9590); the new store must open it in place."""
import json
import sqlite3
import time

from attribution import RETRY_DELAYS, AttributionStore, Outcome
from providers import Candidate

# Copied verbatim from attribution.py at git HEAD (bba9590).
OLD_SCHEMA = """
    CREATE TABLE IF NOT EXISTS verified (
        digest TEXT PRIMARY KEY, perceptual TEXT NOT NULL, candidate TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS telegram_files (
        file_id TEXT PRIMARY KEY, digest TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS artists (
        name TEXT NOT NULL, alias TEXT NOT NULL, account TEXT NOT NULL,
        PRIMARY KEY (name, alias, account)
    );
    CREATE TABLE IF NOT EXISTS post_images (
        post_id TEXT PRIMARY KEY, file_id TEXT NOT NULL, unique_id TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS jobs (
        post_id TEXT PRIMARY KEY, file_id TEXT NOT NULL, unique_id TEXT NOT NULL,
        created REAL NOT NULL, due REAL, attempt INTEGER NOT NULL DEFAULT 0,
        evidence TEXT
    );
"""

CHANNEL = "-1001234567890"


def build_old_db(path):
    now = time.time()
    db = sqlite3.connect(path)
    db.executescript(OLD_SCHEMA)
    candidate = {"provider": "admin", "url": "https://x.com/a/status/1", "platform": "Source", "match": "exact",
                 "artists": ["Artist"], "evidence": "verified_original", "original_urls": [], "score": None}
    db.execute("INSERT INTO verified VALUES (?, ?, ?)", ("digest1", "0f0f0f0f0f0f0f0f", json.dumps(candidate)))
    db.execute("INSERT INTO telegram_files VALUES (?, ?)", ("uniq1", "digest1"))
    db.execute("INSERT INTO artists VALUES (?, ?, ?)", ("Artist", "artist", "https://x.com/Artist"))
    db.execute("INSERT INTO post_images VALUES (?, ?, ?)", (f"{CHANNEL}:1", "file1", "uniq1"))
    evidence = json.dumps({"source": None, "candidates": [], "failures": {}, "leads": ["@someone"]})
    rows = [
        (f"{CHANNEL}:1", "file1", "uniq1", now - 100000, now - 10, 0, None),       # retry, due
        (f"{CHANNEL}:2", "file2", "uniq2", now - 1000, None, 0, evidence),        # review
        (f"{CHANNEL}:3", "file3", "uniq3", now - 900000, None, 2, None),          # finished
        (f"{CHANNEL}:4", "file4", "uniq4", now, now + 86400, 0, None),            # retry, not due
    ]
    db.executemany("INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    db.commit()
    db.close()


def test_old_schema_rows_keep_working(tmp_path):
    path = tmp_path / "attribution.sqlite3"
    build_old_db(path)
    store = AttributionStore(path=path)

    columns = {row["name"] for row in store.db.execute("PRAGMA table_info(jobs)")}
    assert {"state", "channel_id", "message_id", "caption", "pending_source", "transient"} <= columns
    states = {row["post_id"]: row["state"] for row in store.db.execute("SELECT post_id, state FROM jobs")}
    assert states == {f"{CHANNEL}:1": "retry", f"{CHANNEL}:2": "review", f"{CHANNEL}:3": "done",
                      f"{CHANNEL}:4": "retry"}

    # Old verified cache and registry rows still work.
    assert store.known(unique_id="uniq1").artists == ("Artist",)
    assert store.known(digest="digest1").url == "https://x.com/a/status/1"
    assert store.aliases("artist") == {"artist"}

    # Only the due old retry row is returned, by channel.
    due = store.due_jobs([CHANNEL])
    assert [row["post_id"] for row in due] == [f"{CHANNEL}:1"]
    assert due[0]["channel_id"] == CHANNEL and due[0]["message_id"] == 1

    # finish_attempt on an old row follows the old schedule: attempt 1 -> created + 7 days.
    job = store.job(f"{CHANNEL}:1")
    assert store.finish_attempt(job, Outcome(None, [], {}, [])) is False
    updated = store.job(f"{CHANNEL}:1")
    assert updated["attempt"] == 1 and updated["due"] == job["created"] + RETRY_DELAYS[1]

    # The old review row is listed and has no snapshot (it was never captured).
    assert store.review(f"{CHANNEL}:2") is not None
    assert [row["post_id"] for row in store.pending_reviews()] == [f"{CHANNEL}:2"]
    assert store.snapshot(f"{CHANNEL}:2") is None
    assert store.get_job(f"{CHANNEL}:2")["evidence_data"]["leads"] == ["@someone"]
    store.db.close()


def test_migration_is_idempotent_and_read_only_open_works(tmp_path):
    path = tmp_path / "attribution.sqlite3"
    build_old_db(path)
    AttributionStore(path=path).db.close()
    store = AttributionStore(path=path)  # second open must not fail on existing columns
    assert store.job(f"{CHANNEL}:4")["state"] == "retry"
    store.db.close()
    read_only = AttributionStore(path=path, read_only=True)
    assert read_only.known(unique_id="uniq1") is not None
    read_only.db.close()


def test_old_bot_flow_still_works_on_new_store(tmp_path):
    store = AttributionStore(path=tmp_path / "db.sqlite3")
    post_id = f"{CHANNEL}:9"
    source = Candidate("Fluffle", "https://e621.net/posts/1", "e621", "exact", ("a",), "artist_tags")
    # Old handle_channel_post: queue() after a failed apply with a source -> review + notify.
    assert store.queue(post_id, "f", "u", Outcome(source, [], {}, [])) is True
    assert store.review(post_id)["state"] == "review"
    assert store.pending_source(post_id) == source
    # Second queue for the same post is ignored, like INSERT OR IGNORE.
    assert store.queue(post_id, "f", "u", Outcome(None, [], {}, [])) is False
    store.remove(post_id)
    assert store.job(post_id) is None
    store.db.close()
