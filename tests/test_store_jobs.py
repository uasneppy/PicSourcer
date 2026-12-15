"""Job lifecycle: intake snapshot, transient vs. miss scheduling, edit failures, control and edited state."""
import json
import time
from datetime import timedelta

import pytest

import attribution
from attribution import (EDIT_RETRY_DELAYS, RETRY_DELAYS, SEARCH_STALE_SECONDS, TRANSIENT_RETRY_DELAYS,
                         AttributionStore, Outcome, is_transient_failure, merge_evidence, outcome_is_transient)
from providers import Candidate

CHANNEL = "-1001234567890"
POST = f"{CHANNEL}:42"
SOURCE = Candidate("Fluffle", "https://e621.net/posts/7", "e621", "exact", ("artist",), "artist_tags")


@pytest.fixture
def store(tmp_path):
    store = AttributionStore(path=tmp_path / "db.sqlite3")
    yield store
    store.db.close()


def begin(store, post_id=POST):
    return store.begin(post_id, "file", "unique", caption="Hello 🦊",
                       caption_entities=[{"type": "bold", "offset": 0, "length": 5}],
                       reply_markup={"inline_keyboard": [[{"text": "Buy", "url": "https://example.org"}]]},
                       show_caption_above_media=True)


def make_due(store, post_id=POST):
    with store.db:
        store.db.execute("UPDATE jobs SET due=? WHERE post_id=?", (time.time() - 1, post_id))
    return store.job(post_id)


# ---------------------------------------------------------------- (a) begin / snapshot


def test_begin_writes_searching_row_with_snapshot(store):
    assert begin(store) is True
    job = store.get_job(POST)
    assert job["state"] == "searching" and job["channel_id"] == CHANNEL and job["message_id"] == 42
    assert job["due"] == pytest.approx(time.time() + SEARCH_STALE_SECONDS, abs=5)
    assert store.post_image(POST)["file_id"] == "file"
    snapshot = store.snapshot(POST)
    assert snapshot == {
        "chat_id": int(CHANNEL), "message_id": 42, "caption": "Hello 🦊",
        "caption_entities": [{"type": "bold", "offset": 0, "length": 5}],
        "reply_markup": {"inline_keyboard": [[{"text": "Buy", "url": "https://example.org"}]]},
        "show_caption_above_media": True, "taken_at": snapshot["taken_at"],
    }


def test_queue_finalises_searching_row_and_keeps_snapshot(store):
    begin(store)
    assert store.queue(POST, "file", "unique", Outcome(None, [], {}, [])) is False
    job = store.job(POST)
    assert job["state"] == "retry"
    assert job["due"] == pytest.approx(job["created"] + RETRY_DELAYS[0], abs=1)
    assert store.snapshot(POST)["caption"] == "Hello 🦊"


def test_begin_does_not_clobber_a_finalised_job(store):
    begin(store)
    store.queue(POST, "file", "unique", Outcome(None, [], {}, []))
    assert store.begin(POST, "other", "other") is False
    assert store.job(POST)["file_id"] == "file"


def test_stale_searching_row_becomes_due_and_recovers(store):
    begin(store)
    assert store.due_jobs([CHANNEL]) == []
    with store.db:
        store.db.execute("UPDATE jobs SET due=? WHERE post_id=?", (time.time() - 1, POST))
    assert [row["post_id"] for row in store.due_jobs([CHANNEL])] == [POST]
    # Startup recovery makes every interrupted search due immediately.
    begin(store, f"{CHANNEL}:43")
    assert store.recover_interrupted() == 2
    assert len(store.due_jobs([CHANNEL])) == 2


def test_recovered_searching_job_is_treated_as_the_intake_search(store):
    begin(store)
    job = make_due(store)
    store.finish_attempt(job, Outcome(None, [], {}, []))
    updated = store.job(POST)
    assert updated["attempt"] == 0 and updated["state"] == "retry"
    assert updated["due"] == pytest.approx(job["created"] + RETRY_DELAYS[0], abs=1)


# ------------------------------------------------------------ (d) transient vs. miss


@pytest.mark.parametrize("reason", ["timeout", "network_error", "http_408", "http_429",
                                    "http_500", "http_503", "HTTP_502"])
def test_transient_reasons(reason):
    assert is_transient_failure(reason)


@pytest.mark.parametrize("reason", ["invalid_response", "http_404", "http_400", "missing_saucenao_api_key",
                                    "invalid_image", "rate_limited", None, ""])
def test_non_transient_reasons(reason):
    # rate_limited is our own limiter (no request was sent), not a remote failure (WR-03).
    assert not is_transient_failure(reason)


# ------------------------------------------------- WR-03 self-imposed rate limits


def test_self_imposed_rate_limit_with_completed_providers_follows_long_schedule(store):
    # Fluffle, FuzzySearch, SauceNAO and Google completed; only our IQDB limiter declined to wait.
    searched = ("Fluffle", "FuzzySearch", "SauceNAO", "e621 IQDB", "Google")
    outcome = Outcome(None, [], {"e621 IQDB": "rate_limited"}, [], "no_candidates", searched)
    assert not outcome_is_transient(outcome)
    begin(store)
    store.queue(POST, "file", "unique", outcome)
    job = store.job(POST)
    assert job["state"] == "retry" and job["transient"] == 0
    assert job["due"] == pytest.approx(job["created"] + RETRY_DELAYS[0], abs=1)


def test_rate_limit_without_any_completed_provider_is_still_a_quick_retry():
    outcome = Outcome(None, [], {"Fluffle": "rate_limited"}, [], "no_candidates", ("Fluffle",))
    assert outcome_is_transient(outcome)
    # Unknown provenance (no `searched`): never a quick full re-search.
    assert not outcome_is_transient(Outcome(None, [], {"e621 IQDB": "rate_limited"}, []))


def test_remote_429_and_telegram_rate_limits_stay_transient():
    searched = ("Fluffle", "SauceNAO")
    assert outcome_is_transient(Outcome(None, [], {"SauceNAO": "http_429"}, [], None, searched))
    assert outcome_is_transient(Outcome(None, [], {"Telegram": "rate_limited"}, []))
    assert outcome_is_transient(Outcome(None, [], {"e621 IQDB": "rate_limited", "Google": "timeout"}, [],
                                        None, ("Fluffle", "e621 IQDB", "Google")))


def test_transient_failure_retries_soon_then_falls_back_to_long_schedule(store):
    begin(store)
    store.queue(POST, "file", "unique", Outcome(None, [], {"Fluffle": "timeout"}, []))
    job = store.job(POST)
    assert job["state"] == "retry" and job["transient"] == 1 and job["attempt"] == 0
    assert job["due"] == pytest.approx(time.time() + TRANSIENT_RETRY_DELAYS[0], abs=5)
    for index in range(1, len(TRANSIENT_RETRY_DELAYS)):
        job = make_due(store)
        store.finish_attempt(job, Outcome(None, [], {"SauceNAO": "http_503"}, []))
        job = store.job(POST)
        assert job["transient"] == index + 1 and job["attempt"] == 0
        assert job["due"] == pytest.approx(time.time() + TRANSIENT_RETRY_DELAYS[index], abs=5)
    # Cap reached: the long schedule takes over without consuming the intake slot.
    job = make_due(store)
    store.finish_attempt(job, Outcome(None, [], {"Fluffle": "timeout"}, []))
    job = store.job(POST)
    assert job["transient"] == 0 and job["attempt"] == 0
    assert job["due"] == pytest.approx(job["created"] + RETRY_DELAYS[0], abs=1)


def test_genuine_miss_after_quick_retry_keeps_the_long_schedule(store):
    begin(store)
    store.queue(POST, "file", "unique", Outcome(None, [], {"Telegram": "NetworkError"}, []))
    job = make_due(store)
    store.finish_attempt(job, Outcome(None, [], {}, []))
    job = store.job(POST)
    assert job["attempt"] == 0 and job["transient"] == 0
    assert job["due"] == pytest.approx(job["created"] + RETRY_DELAYS[0], abs=1)
    # Retry 1 fails transiently, its quick retry is a genuine miss -> retry 2 at created + 7 d.
    job = make_due(store)
    store.finish_attempt(job, Outcome(None, [], {"Fluffle": "network_error"}, []))
    job = store.job(POST)
    assert job["attempt"] == 1 and job["transient"] == 1
    job = make_due(store)
    store.finish_attempt(job, Outcome(None, [], {}, []))
    job = store.job(POST)
    assert job["attempt"] == 1 and job["due"] == pytest.approx(job["created"] + RETRY_DELAYS[1], abs=1)
    job = make_due(store)
    store.finish_attempt(job, Outcome(None, [], {}, []))
    assert store.job(POST)["state"] == "done" and store.job(POST)["due"] is None


def test_genuine_miss_keeps_existing_long_delays(store):
    store.queue(POST, "file", "unique", Outcome(None, [], {"SauceNAO": "missing_saucenao_api_key"}, []))
    job = store.job(POST)
    assert job["transient"] == 0 and job["due"] == pytest.approx(job["created"] + RETRY_DELAYS[0], abs=1)


# ------------------------------------------------------------------ WR-06 weak evidence


def test_ocr_lead_does_not_end_retries_or_notify(store):
    outcome = Outcome(None, [], {"Fluffle": "timeout"}, ["@noise"])
    assert store.queue(POST, "file", "unique", outcome) is False
    job = store.job(POST)
    assert job["state"] == "retry" and job["due"] is not None and job["evidence"] is not None
    assert store.pending_reviews() == []
    # Retries exhausted; the LAST search found nothing at all. The stored lead alone must still
    # end in review with a notification (the final outcome carries no evidence of its own).
    with store.db:
        store.db.execute("UPDATE jobs SET attempt=1, transient=0, due=? WHERE post_id=?", (time.time() - 1, POST))
    assert store.finish_attempt(store.job(POST), Outcome(None, [], {}, [])) is True
    job = store.job(POST)
    assert job["state"] == "review" and json.loads(job["evidence"])["leads"] == ["@noise"]
    assert [row["post_id"] for row in store.pending_reviews()] == [POST]


def test_weak_evidence_survives_empty_retries_and_ends_in_review(store):
    # CR-01: intake weak evidence -> empty retry -> final empty retry => review + notification.
    weak = Candidate("Google", "https://www.furaffinity.net/view/5/", "www.furaffinity.net", "full_image")
    begin(store)
    assert store.queue(POST, "f", "u", Outcome(None, [weak], {}, [], "no_candidates")) is False
    assert store.job(POST)["state"] == "retry"
    job = make_due(store)
    assert store.finish_attempt(job, Outcome(None, [], {"Google": "http_403"}, [])) is False
    job = store.job(POST)
    assert job["state"] == "retry" and job["attempt"] == 1 and job["evidence"] is not None
    job = make_due(store)
    assert store.finish_attempt(job, Outcome(None, [], {"Google": "http_403"}, [])) is True
    job = store.job(POST)
    assert job["state"] == "review" and job["due"] is None
    evidence = json.loads(job["evidence"])
    assert [item["url"] for item in evidence["candidates"]] == [weak.url]
    assert [row["post_id"] for row in store.pending_reviews()] == [POST]


def test_later_weak_evidence_is_merged_not_replaced(store):
    first = Candidate("e621 IQDB", "https://e621.net/posts/1", "e621", "iqdb_review", (), "artist_tags", score=93)
    second = Candidate("Google", "https://www.furaffinity.net/view/5/", "www.furaffinity.net", "full_image")
    begin(store)
    store.queue(POST, "f", "u", Outcome(None, [first], {}, ["@lead1"]))
    store.finish_attempt(make_due(store), Outcome(None, [second], {}, ["@lead2", "@lead1"]))
    evidence = store.get_job(POST)["evidence_data"]
    assert [item["url"] for item in evidence["candidates"]] == [second.url, first.url]
    assert evidence["leads"] == ["@lead2", "@lead1"]
    assert "searched" not in evidence


def test_quick_retry_after_weak_evidence_keeps_it(store):
    weak = Candidate("Google", "https://example.org/page", "example.org", "full_image")
    begin(store)
    store.queue(POST, "f", "u", Outcome(None, [weak], {}, []))
    store.finish_attempt(make_due(store), Outcome(None, [], {"Fluffle": "timeout"}, []))
    job = store.job(POST)
    assert job["state"] == "retry" and job["transient"] == 1 and job["evidence"] is not None


def test_merge_evidence_keeps_a_replaced_source_and_tolerates_junk():
    old = json.dumps({"source": {"provider": "Fluffle", "url": "https://e621.net/posts/1", "match": "tossup"},
                      "candidates": [], "failures": {}, "leads": ["@a"], "reason": "uncorroborated_link"})
    new = json.dumps({"source": {"provider": "admin", "url": "https://x.com/a/status/1", "match": "exact"},
                      "candidates": [], "failures": {}, "leads": [], "reason": "admin"})
    merged = json.loads(merge_evidence(old, new))
    assert merged["source"]["provider"] == "admin"
    assert [item["url"] for item in merged["candidates"]] == ["https://e621.net/posts/1"]
    assert merged["leads"] == ["@a"] and merged["reason"] == "uncorroborated_link"
    assert merge_evidence(None, new) == new and merge_evidence(old, None) == old
    assert merge_evidence("not json", new) == new
    assert json.loads(merge_evidence(json.dumps({"leads": "x", "candidates": {}}), new))["leads"] == []


def test_full_image_and_similar_leads_are_weak(store):
    google = Candidate("Google", "https://example.org/page", "example.org", "full_image")
    assert store.queue(POST, "f", "u", Outcome(None, [google], {}, ["Similar verified image: x"])) is False
    assert store.job(POST)["state"] == "retry"


def test_strong_evidence_goes_to_review(store):
    exact = Candidate("Fluffle", "https://x.com/a/status/1", "twitter", "exact", ("a",), "uploader")
    assert store.queue(POST, "f", "u", Outcome(None, [exact], {"SauceNAO": "timeout"}, [])) is True
    job = store.job(POST)
    assert job["state"] == "review" and job["due"] is None


def test_metadata_pending_retries_soon_even_with_exact_candidates(store):
    exact = Candidate("Fluffle", "https://e621.net/posts/1", "e621", "exact", ("a",), "indexed_tags")
    outcome = Outcome(None, [exact], {"e621 metadata": "timeout"}, [], "metadata_pending")
    assert store.queue(POST, "f", "u", outcome) is False
    assert store.job(POST)["state"] == "retry" and store.job(POST)["transient"] == 1


def test_conflict_reason_is_review(store):
    outcome = Outcome(None, [], {}, ["Artist decision deferred: conflicting_artist_sets"],
                      "conflicting_artist_sets")
    assert store.queue(POST, "f", "u", outcome) is True
    assert store.job(POST)["state"] == "review"


def test_non_retryable_intake_is_done(store):
    assert store.queue(POST, "f", "u", Outcome(None, [], {"image": "invalid_image"}, []), retryable=False) is False
    assert store.job(POST)["state"] == "done"


# --------------------------------------------------- (b)/(c) pending source and edit failures


def test_pending_source_survives_and_edit_retry_honours_retry_after(store):
    begin(store)
    assert store.set_pending(POST, SOURCE) is True
    job = store.get_job(POST)
    assert job["state"] == "apply_pending" and job["pending_candidate"] == SOURCE
    assert store.mark_edit_failed(POST, "retry", retry_after=timedelta(seconds=600)) is False
    job = store.job(POST)
    assert job["state"] == "apply_pending" and job["edit_attempts"] == 1
    assert job["due"] == pytest.approx(time.time() + 601, abs=5)
    assert store.mark_edit_failed(POST, "retry") is False
    assert store.job(POST)["due"] == pytest.approx(time.time() + EDIT_RETRY_DELAYS[1], abs=5)
    assert store.pending_source(POST) == SOURCE


def test_edit_retries_are_capped_then_reviewed(store):
    begin(store)
    store.set_pending(POST, SOURCE)
    for _ in EDIT_RETRY_DELAYS:
        assert store.mark_edit_failed(POST, "retry", retry_after=3) is False
    assert store.mark_edit_failed(POST, "retry") is True
    job = store.job(POST)
    assert job["state"] == "review" and job["due"] is None
    assert json.loads(job["evidence"])["source"]["url"] == SOURCE.url


def test_edit_retry_without_pending_source_searches_again(store):
    begin(store)
    assert store.mark_edit_failed(POST, "retry") is False
    assert store.job(POST)["state"] == "retry"


def test_gone_closes_without_notification(store):
    begin(store)
    store.set_pending(POST, SOURCE)
    assert store.mark_edit_failed(POST, "gone") is False
    job = store.job(POST)
    assert job["state"] == "gone" and job["due"] is None
    assert store.pending_reviews() == []


def test_too_long_reviews_once(store):
    begin(store)
    store.set_pending(POST, SOURCE)
    assert store.mark_edit_failed(POST, "too_long") is True
    assert store.job(POST)["state"] == "too_long"
    assert store.mark_edit_failed(POST, "too_long") is False
    assert [row["post_id"] for row in store.pending_reviews()] == [POST]


@pytest.mark.parametrize("kind", ["forbidden", "failed"])
def test_forbidden_and_failed_go_to_review(store, kind):
    begin(store)
    store.set_pending(POST, SOURCE)
    assert store.mark_edit_failed(POST, kind) is True
    assert store.job(POST)["state"] == "review" and store.job(POST)["last_error"] == kind
    assert store.mark_edit_failed(POST, kind) is False  # already in review: no second notification


def test_unknown_edit_failure_kind_is_rejected(store):
    begin(store)
    with pytest.raises(ValueError):
        store.mark_edit_failed(POST, "weird")


def test_mark_applied_blacklists_and_removes_job(store):
    begin(store)
    store.set_pending(POST, SOURCE)
    store.mark_applied(POST)
    assert store.job(POST) is None and store.is_edited(POST)


def test_record_skip_is_terminal(store):
    begin(store)
    assert store.record_skip(POST, "too_large") is False
    job = store.job(POST)
    assert job["state"] == "skipped" and job["due"] is None and job["last_error"] == "too_large"
    store.record_skip(f"{CHANNEL}:99", "invalid_image")
    assert store.job(f"{CHANNEL}:99")["state"] == "skipped"
    assert store.due_jobs([CHANNEL]) == []


def test_record_skip_never_overwrites_an_admin_decision(store):
    # WR-02 (a): /verify_source set apply_pending while a retry's download was in flight.
    begin(store)
    stale = store.job(POST)
    store.set_pending(POST, SOURCE)
    assert store.record_skip(POST, "bad_request", expect=stale) is False
    assert store.record_skip(POST, "bad_request") is False  # unguarded callers cannot either
    job = store.job(POST)
    assert job["state"] == "apply_pending" and job["due"] is not None and store.pending_source(POST) == SOURCE


def test_record_skip_does_not_recreate_a_deleted_job(store):
    # WR-02 (b): an owner edit dropped the job (mark_edited) during a retry's download.
    begin(store)
    stale = store.job(POST)
    store.mark_edited(POST)
    assert store.record_skip(POST, "bad_request", expect=stale) is False
    assert store.record_skip(POST, "bad_request") is False
    assert store.job(POST) is None
    with store.db:
        store.db.execute("UPDATE edited_posts SET at = 0")
    assert store.prune_edited(1) == 1  # the marker is not kept alive by a resurrected row


def test_record_skip_with_expect_needs_the_same_row(store):
    begin(store)
    stale = store.job(POST)
    store.queue(POST, "f", "u", Outcome(None, [], {}, []))  # the row moved on (retry)
    assert store.record_skip(POST, "bad_request", expect=stale) is False
    assert store.job(POST)["state"] == "retry"
    assert store.record_skip(POST, "bad_request", expect=store.job(POST)) is False
    assert store.job(POST)["state"] == "skipped"


def test_record_skip_with_stored_evidence_goes_to_review(store):
    begin(store)
    store.queue(POST, "f", "u", Outcome(None, [], {}, ["@lead"]))
    assert store.record_skip(POST, "bad_request", expect=store.job(POST)) is True
    job = store.job(POST)
    assert job["state"] == "review" and job["last_error"] == "bad_request"
    assert json.loads(job["evidence"])["leads"] == ["@lead"]


def test_queue_does_not_recreate_a_deleted_or_edited_job(store):
    begin(store)
    store.mark_edited(POST)
    assert store.queue(POST, "f", "u", Outcome(None, [], {"Telegram": "permission_check_failed"}, []),
                       create=False) is False
    assert store.queue(POST, "f", "u", Outcome(SOURCE, [], {}, [])) is False  # edit marker: no insert
    assert store.job(POST) is None
    begin(store, f"{CHANNEL}:7")
    store.clear_channel_posts(CHANNEL)  # /delete_channel during the intake
    assert store.queue(f"{CHANNEL}:7", "f", "u", Outcome(None, [], {}, []), create=False) is False
    assert store.job(f"{CHANNEL}:7") is None


def test_save_review_keeps_provider_evidence(store):
    # WR-01: /verify_source without a usable snapshot must not erase the providers' evidence.
    store.record_post(POST, "f", "u")
    found = Candidate("SauceNAO", "https://e621.net/posts/9", "e621", "high_similarity", ("someone",), "uploader")
    store.queue(POST, "f", "u", Outcome(None, [found], {}, ["@lead"]))
    admin = Candidate("admin", "https://x.com/a/status/1", "Source", "exact", ("A",), "verified_original")
    store.save_review(store.get_job(POST), Outcome(admin, [], {}, [], "admin"))
    job = store.get_job(POST)
    assert job["state"] == "review" and job["pending_candidate"] == admin
    evidence = job["evidence_data"]
    assert evidence["source"]["url"] == admin.url
    assert [item["url"] for item in evidence["candidates"]] == [found.url]
    assert evidence["leads"] == ["@lead"]


def test_record_crash_counts_and_postpones(store):
    begin(store)
    assert store.record_crash(POST, 900) == 1
    job = store.job(POST)
    assert job["crashes"] == 1 and job["due"] == pytest.approx(time.time() + 900, abs=5)
    assert store.record_crash(POST, 900) == 2
    assert store.record_crash(f"{CHANNEL}:404", 900) == 0
    # A completed search resets the count.
    store.finish_attempt(make_due(store), Outcome(None, [], {}, []))
    assert store.job(POST)["crashes"] == 0


# ------------------------------------------------------------------- (g) starvation


def test_due_jobs_skips_excluded_and_edited_posts(store):
    for message in range(1, 16):
        store.queue(f"{CHANNEL}:{message}", "f", "u", Outcome(None, [], {}, []))
    with store.db:
        store.db.execute("UPDATE jobs SET due = ? - 1000 + CAST(message_id AS REAL)", (time.time(),))
    for message in range(1, 6):
        store.mark_edited(f"{CHANNEL}:{message}", drop_job=False)  # e.g. a failed remove() after an edit
    exclude = [f"{CHANNEL}:{message}" for message in range(6, 11)]  # e.g. posts still in flight
    due = [row["post_id"] for row in store.due_jobs([CHANNEL], exclude=exclude)]
    assert due == [f"{CHANNEL}:{message}" for message in range(11, 16)]
    assert store.due_jobs(["-1009999999999"]) == []
    assert store.due_jobs([]) == []


def test_postpone_moves_a_skipped_job_back(store):
    store.queue(POST, "f", "u", Outcome(None, [], {}, []))
    make_due(store)
    assert store.postpone(POST, 600) is True
    assert store.due_jobs([CHANNEL]) == []


# ------------------------------------------------------------- (e) control state


def test_control_state_persists_across_instances(tmp_path):
    path = tmp_path / "db.sqlite3"
    store = AttributionStore(path=path)
    assert store.get_control() == {"paused": False, "stopped_channels": []}
    store.set_paused(True)
    store.set_channel_stopped(CHANNEL, True)
    store.set_channel_stopped("-1001111111111", True)
    store.set_channel_stopped("-1001111111111", False)
    store.db.close()
    reopened = AttributionStore(path=path)
    assert reopened.get_control() == {"paused": True, "stopped_channels": [CHANNEL]}
    reopened.set_paused(False)
    assert reopened.get_control()["paused"] is False
    reopened.db.close()


# --------------------------------------------------------------- (f) edited posts


def test_edited_posts_are_persistent_and_pruned(store):
    store.queue(POST, "f", "u", Outcome(None, [], {}, []))
    store.mark_edited(POST)
    assert store.is_edited(POST) and store.job(POST) is None
    store.mark_edited(f"{CHANNEL}:2", drop_job=False)
    store.queue(f"{CHANNEL}:3", "f", "u", Outcome(None, [], {}, []))
    store.mark_edited(f"{CHANNEL}:3", drop_job=False)
    with store.db:
        store.db.execute("UPDATE edited_posts SET at = ?", (time.time() - 100,))
    assert store.prune_edited(50) == 2  # the marker of a post that still has a job is kept
    assert not store.is_edited(POST) and store.is_edited(f"{CHANNEL}:3")


def test_legacy_edited_posts_json_is_imported_once(tmp_path, store):
    legacy = tmp_path / "edited_posts.json"
    legacy.write_text(json.dumps([POST, f"{CHANNEL}:5", 7, "garbage", None]), encoding="utf-8")
    assert store.import_edited_posts(legacy) == 2
    assert store.is_edited(POST) and store.is_edited(f"{CHANNEL}:5")
    assert store.import_edited_posts(legacy) == 0  # same file version: skipped
    legacy.write_text(json.dumps({"not": "a list"}), encoding="utf-8")
    assert store.import_edited_posts(legacy) == 0


def test_store_import_runs_on_open_from_config_path(tmp_path, monkeypatch):
    legacy = tmp_path / "edited.json"
    legacy.write_text(json.dumps([POST]), encoding="utf-8")
    monkeypatch.setattr(attribution, "EDITED_POSTS_FILE", legacy)
    store = AttributionStore(path=tmp_path / "db.sqlite3")
    assert store.is_edited(POST)
    store.db.close()


def test_busy_timeout_is_set(store):
    assert store.db.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


def test_dismiss_and_pending_reviews_order(store):
    store.queue(f"{CHANNEL}:1", "f", "u", Outcome(SOURCE, [], {}, []))
    begin(store, f"{CHANNEL}:2")
    store.set_pending(f"{CHANNEL}:2", SOURCE)
    store.mark_edit_failed(f"{CHANNEL}:2", "too_long")
    assert [row["state"] for row in store.pending_reviews()] == ["review", "too_long"]
    assert store.dismiss(f"{CHANNEL}:1") is True
    assert [row["post_id"] for row in store.pending_reviews()] == [f"{CHANNEL}:2"]
