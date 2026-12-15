"""Selection rules: what may be published automatically and what must go to review."""
import json

import pytest

import attribution
import config
from attribution import (AttributionPipeline, AttributionStore, candidate_from_dict, credit_names, identity,
                         post_identity, publishable_url, source_dict)
from providers import Candidate


@pytest.fixture(autouse=True)
def default_tiers(monkeypatch):
    # Tests must not depend on FLUFFLE_ACCEPTED_MATCHES from the environment.
    monkeypatch.setattr(attribution, "ACCEPTED_MATCHES", {"exact", "tossup"})


@pytest.fixture
def store(tmp_path):
    store = AttributionStore(path=tmp_path / "db.sqlite3")
    yield store
    store.db.close()


def pipeline(store=None):
    return AttributionPipeline(None, None, store)


def fluffle(url, platform, match, artists=(), evidence="uploader", score=0.9):
    return Candidate("Fluffle", url, platform, match, tuple(artists), evidence, score=score)


# ----------------------------------------------------------------------- CR-01


def test_tossup_alone_is_not_a_source_link():
    candidates = [fluffle("https://e621.net/posts/1", "e621", "tossup")]
    decision = AttributionPipeline.link_decision(candidates)
    assert decision.source is None and decision.reason == "uncorroborated_link"
    assert AttributionPipeline.select_source_link(candidates) is None


def test_tossup_corroborated_by_independent_provider_on_same_post():
    candidates = [
        fluffle("https://e621.net/posts/1", "e621", "tossup"),
        Candidate("SauceNAO", "https://e621.net/post/show/1", "e621.net", "high_similarity", ("x",), "uploader"),
    ]
    decision = AttributionPipeline.link_decision(candidates)
    assert decision.reason == "corroborated_link"
    assert decision.source.url == "https://e621.net/posts/1" and decision.source.artists == ()


def test_tossup_not_corroborated_by_a_different_post_or_a_weak_match():
    candidates = [
        fluffle("https://e621.net/posts/1", "e621", "tossup"),
        Candidate("SauceNAO", "https://e621.net/posts/2", "e621.net", "high_similarity"),
        Candidate("SauceNAO", "https://e621.net/posts/1", "e621.net", "similar"),
    ]
    assert AttributionPipeline.link_decision(candidates).reason == "uncorroborated_link"


def test_exact_link_still_auto_applies_and_beats_tossup():
    candidates = [fluffle("https://e621.net/posts/1", "e621", "tossup"),
                  fluffle("https://www.furaffinity.net/view/5/", "furAffinity", "exact")]
    source = AttributionPipeline.select_source_link(candidates)
    assert source.url == "https://www.furaffinity.net/view/5/" and source.platform == "Fur Affinity"
    assert source.evidence == "source_link"


def test_tier_outside_accepted_matches_is_never_a_link(monkeypatch):
    monkeypatch.setattr(attribution, "ACCEPTED_MATCHES", {"exact"})
    candidates = [fluffle("https://e621.net/posts/1", "e621", "tossup"),
                  Candidate("SauceNAO", "https://e621.net/posts/1", "e621.net", "high_similarity")]
    assert AttributionPipeline.select_source_link(candidates) is None


# ----------------------------------------------------------------------- CR-02


@pytest.mark.parametrize("tag", ["conditional_dnp", "unknown_artist_signature", "unknown_artist",
                                 "Unknown Artist", "unknown artist signature", "jumpscare_warning",
                                 "avoid_posting", "sound_warning", "anonymous_artist", "ai_generated",
                                 "third-party_edit", "Unknown"])
def test_pseudo_artist_tags_are_never_credited(tag):
    assert credit_names(["some_artist", tag]) == ("some_artist",)
    assert tag.casefold() in config.META_ARTIST_TAGS or tag.casefold().replace(" ", "_") in config.META_ARTIST_TAGS \
        or attribution._META_PATTERN.fullmatch(tag.casefold().replace(" ", "_"))


def test_config_meta_tags_cover_space_spelling_for_providers():
    # providers.artist_names compares name.casefold() directly against META_ARTIST_TAGS.
    assert {"conditional_dnp", "unknown_artist_signature", "unknown artist signature"} <= config.META_ARTIST_TAGS


def test_pseudo_artists_never_reach_a_caption():
    candidate = Candidate("e621 IQDB", "https://e621.net/posts/1", "e621", "exact",
                          ("some_artist", "conditional_dnp"), "artist_tags")
    selected = pipeline().select([candidate])
    assert source_dict(selected)["author_nickname"] == "some_artist"
    only_meta = Candidate("e621 IQDB", "https://e621.net/posts/1", "e621", "exact",
                          ("unknown_artist_signature",), "artist_tags")
    assert pipeline().select([only_meta]) is None


# ------------------------------------------------------------------ CR-03 / WR-05


class FakeProviders:
    def __init__(self, post=None, error=None):
        self.enabled = set()
        self.post = post
        self.error = error
        self.calls = []

    async def e621_post(self, post_id):
        self.calls.append(post_id)
        if self.error:
            raise self.error
        return self.post


async def test_enrich_live_no_artist_wins_over_stale_cache(monkeypatch):
    monkeypatch.setattr(config, "E621_METADATA_ENABLED", True)
    providers = FakeProviders({"tags": {"artist": ["unknown_artist"]}, "sources": []})
    cached = fluffle("https://e621.net/posts/9", "e621", "exact", ("wrong_artist",), "indexed_tags")
    enriched = await AttributionPipeline(None, providers, None).enrich(cached)
    assert providers.calls == ["9"]
    assert enriched.artists == () and enriched.evidence == "unknown"
    assert pipeline().select([enriched]) is None


async def test_enrich_accepts_legacy_post_show_url(monkeypatch):
    monkeypatch.setattr(config, "E621_METADATA_ENABLED", True)
    providers = FakeProviders({"tags": {"artist": ["real_artist", "conditional_dnp"]},
                               "sources": ["https://x.com/real/status/1", "javascript:alert(1)"]})
    cached = Candidate("FuzzySearch", "https://e621.net/post/show/9", "e621", "exact", ("x",), "indexed_tags")
    enriched = await AttributionPipeline(None, providers, None).enrich(cached)
    assert enriched.artists == ("real_artist",) and enriched.evidence == "artist_tags"
    assert enriched.original_urls == ("https://x.com/real/status/1",)


def test_indexed_fluffle_credit_is_not_trusted_without_live_metadata():
    labelled = AttributionPipeline._label(fluffle("https://e621.net/posts/1", "e621", "exact",
                                                  ("artist",), "artist_tags"))
    assert labelled.evidence == "indexed_tags"
    assert pipeline().select([labelled]) is None
    # IQDB data comes from e621 itself and keeps its trust.
    iqdb = Candidate("e621 IQDB", "https://e621.net/posts/1", "e621", "exact", ("artist",), "artist_tags")
    assert AttributionPipeline._label(iqdb).evidence == "artist_tags"


# ----------------------------------------------------------------------- WR-02


def test_uploader_names_do_not_veto_trusted_credit():
    trusted = Candidate("e621 IQDB", "https://e621.net/posts/1", "e621", "exact", ("some_artist",), "artist_tags")
    twitter = fluffle("https://x.com/SomeArtist/status/1", "twitter", "exact", ("Some Artist 🦊",))
    selected = pipeline().select([twitter, trusted])
    assert selected.artists == ("some_artist",)


def test_conflicting_trusted_credits_defer():
    first = Candidate("e621 IQDB", "https://e621.net/posts/1", "e621", "exact", ("artist_a",), "artist_tags")
    second = Candidate("e621 IQDB", "https://e621.net/posts/2", "e621", "exact", ("artist_b",), "artist_tags")
    decision = pipeline().decide([first, second])
    assert decision.source is None and decision.reason == "conflicting_artist_sets"


def test_identity_normalisation():
    assert identity("some_artist") == identity("Some-Artist") == identity("@some.artist") == "some artist"
    assert identity("ＳｏｍｅＡｒｔｉｓｔ") == identity("someartist")
    assert identity("artist_") == "artist"


# ----------------------------------------------------------------------- WR-03


@pytest.mark.parametrize("account, url", [
    ("https://x.com/ArtistName", "https://x.com/artistname/status/1"),
    ("https://twitter.com/artist", "https://x.com/artist/status/1"),
    ("https://x.com/artist", "https://twitter.com/artist/status/1/photo/1"),
    ("https://x.com/artist", "https://mobile.twitter.com/Artist/status/1"),
    ("https://x.com/artist", "https://fxtwitter.com/artist/status/1"),
    ("https://bsky.app/profile/Artist.bsky.social", "https://bsky.app/profile/artist.bsky.social/post/3kabc"),
])
def test_verified_original_matches_real_urls(store, account, url):
    store.register_artist("Artist", "artist", account)
    assert store.verified_original(url, ("Artist",))


def test_verified_original_publishes_a_canonical_url(store):
    store.register_artist("Artist", "artist", "https://twitter.com/Artist")
    assert store.verified_original_url("https://fxtwitter.com/artist/status/77/photo/2", ("artist",)) == \
        "https://x.com/Artist/status/77"


@pytest.mark.parametrize("url", ["https://x.com/someoneelse/status/1", "https://x.com/artist",
                                 "https://x.com/artist/likes", "https://example.org/artist/status/1"])
def test_verified_original_rejects_other_urls(store, url):
    store.register_artist("Artist", "artist", "https://x.com/artist")
    assert not store.verified_original(url, ("Artist",))


def test_verified_original_upgrades_an_uploader_credit(store):
    store.register_artist("Artist", "artist", "https://x.com/artist")
    twitter = fluffle("https://twitter.com/Artist/status/5/photo/1", "twitter", "exact", ("artist",))
    selected = pipeline(store).select([twitter])
    assert selected.evidence == "verified_original" and selected.url == "https://x.com/artist/status/5"


# ----------------------------------------------------------------------- WR-04


@pytest.mark.parametrize("url, key", [
    ("https://e621.net/posts/123", ("e621", "123")),
    ("https://e621.net/post/show/123", ("e621", "123")),
    ("https://e621.net/posts/123?q=1", ("e621", "123")),
    ("https://www.furaffinity.net/view/5/", ("furaffinity", "5")),
    ("https://www.furaffinity.net/full/5", ("furaffinity", "5")),
    ("https://twitter.com/a/status/9/photo/1", ("x", "9")),
    ("https://inkbunny.net/s/77", ("inkbunny", "77")),
    ("https://inkbunny.net/submissionview.php?id=77", ("inkbunny", "77")),
    ("https://www.weasyl.com/~artist/submissions/42/title", ("weasyl", "42")),
])
def test_post_identity(url, key):
    assert post_identity(url) == key


def test_fuzzysearch_sauce_corroboration_by_post_identity():
    fuzzy = Candidate("FuzzySearch", "https://e621.net/posts/123", "e621", "hash_match", ("artist",), "artist_tags")
    sauce = Candidate("SauceNAO", "https://e621.net/post/show/123", "e621.net", "high_similarity",
                      ("Artist Display Name",), "uploader")
    selected = pipeline().select([fuzzy, sauce])
    assert selected is not None and selected.artists == ("artist",)
    # Unconfirmed (indexed) tags or a different post are not enough.
    assert pipeline().select([fuzzy.__class__(**{**fuzzy.__dict__, "evidence": "indexed_tags"}), sauce]) is None
    other = Candidate("SauceNAO", "https://e621.net/posts/124", "e621.net", "high_similarity", ("artist",))
    assert pipeline().select([fuzzy, other]) is None


# ----------------------------------------------------------------------- WR-10


def test_candidate_from_dict_tolerates_schema_drift():
    data = {"provider": "admin", "url": "https://x.com/a/status/1", "platform": "Source", "match": "exact",
            "artists": ["A", 3], "evidence": "verified_original", "original_urls": None, "removed_field": 1}
    candidate = candidate_from_dict(data)
    assert candidate.artists == ("A",) and candidate.original_urls == ()
    hash(candidate)
    assert candidate_from_dict({"provider": "x"}) is None
    assert candidate_from_dict(["not", "a", "dict"]) is None


def test_known_survives_a_corrupt_cache_row(store):
    with store.db:
        store.db.execute("INSERT INTO verified VALUES ('d', '0', ?)", (json.dumps({"bogus": 1}),))
        store.db.execute("INSERT INTO verified VALUES ('e', '0', 'not json')")
    assert store.known(digest="d") is None and store.known(digest="e") is None


# ----------------------------------------------------------------------- WR-16


@pytest.mark.parametrize("url, platform", [
    ("https://e621.net/posts/1", "e621"),
    ("https://www.furaffinity.net/view/1/", "furAffinity"),
    ("https://x.com/a/status/1", "Twitter"),
    ("https://twitter.com/a/status/1", "twitter"),
    ("https://bsky.app/profile/a/post/1", "bluesky"),
    ("https://www.deviantart.com/a/art/b-1", "deviantArt"),
    ("https://artist.deviantart.com/art/b-1", "DeviantArt"),
    ("https://inkbunny.net/s/1", "inkbunny"),
    ("https://www.weasyl.com/submission/1", "weasyl"),
    ("https://furrynetwork.com/artwork/1", "furryNetwork"),
    ("https://www.pixiv.net/artworks/1", "pixiv.net"),
    ("https://www.sofurry.com/view/1", "Source"),
])
def test_publishable_hosts(url, platform):
    assert publishable_url(url, platform)


@pytest.mark.parametrize("url, platform", [
    ("https://127.0.0.1/a", "e621"),
    ("https://e621.net:8443/posts/1", "e621"),
    ("https://evil.example/posts/1", "e621"),
    ("https://e621.net.evil.example/posts/1", "Source"),
    ("https://x.com/a/status/1", "e621"),            # host does not match the claimed platform
    ("https://xn--621-5cd.net/posts/1", "Source"),   # IDN look-alike
    ("http://e621.net/posts/1", "e621"),
    ("https://user@e621.net/posts/1", "e621"),
])
def test_unpublishable_hosts(url, platform):
    assert not publishable_url(url, platform)


def test_link_on_disallowed_host_goes_to_review():
    decision = AttributionPipeline.link_decision([fluffle("https://evil.example/p/1", "e621", "exact")])
    assert decision.source is None and decision.reason == "host_not_allowed"


def test_config_allowlist_covers_supported_platforms():
    for platform in config.PLATFORM_DISPLAY_NAMES:
        assert platform in config.PLATFORM_HOSTS
