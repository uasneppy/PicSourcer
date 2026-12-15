"""Provider parser tests against hand-written fixtures in the recorded live response shapes (no network)."""
import json
from pathlib import Path

import pytest

import providers
from providers import Candidate, ProviderError, Providers, artist_names, canonical_post_url

FIXTURES = Path(__file__).parent / "fixtures" / "providers"


def fixture(name):
    return json.loads((FIXTURES / name).read_text())


def fake_json(monkeypatch, payload):
    calls = []

    async def json_call(self, provider, method, url, **kwargs):
        calls.append(provider)
        return payload

    monkeypatch.setattr(Providers, "json", json_call)
    return calls


@pytest.fixture(autouse=True)
def keys(monkeypatch):
    monkeypatch.setenv("FUZZYSEARCH_API_KEY", "test")
    monkeypatch.setenv("SAUCENAO_API_KEY", "test")
    monkeypatch.setenv("GOOGLE_VISION_API_KEY", "test")


# ------------------------------------------------------------------ CR-01 e621 IQDB


async def test_iqdb_parses_live_v2_shape(monkeypatch):
    data = fixture("iqdb_v2.json")
    fake_json(monkeypatch, data["rows"])
    results = await Providers().iqdb(data["original"].encode(), b"prepared")
    by_url = {item.url: item for item in results}
    assert set(by_url) == {"https://e621.net/posts/1000000", "https://e621.net/posts/1000001",
                           "https://e621.net/posts/1000002", "https://e621.net/posts/1000004"}
    # md5 at post.files.meta.md5 (case-insensitive) gives an exact match.
    assert by_url["https://e621.net/posts/1000000"].match == "exact"
    assert by_url["https://e621.net/posts/1000001"].match == "iqdb_review"
    assert by_url["https://e621.net/posts/1000002"].match == "similar"
    assert by_url["https://e621.net/posts/1000002"].score == 60.25
    # The deleted post is never linked, even though its md5 matches.
    assert "https://e621.net/posts/1000003" not in by_url
    for item in results:
        # Flat IQDB tags carry no categories: no artist is claimed; enrich() supplies them.
        assert item.artists == ()
        assert item.platform == "e621" and item.evidence == "artist_tags" and item.provider == "e621 IQDB"


async def test_iqdb_exact_without_enrichment_is_never_creditable(monkeypatch):
    data = fixture("iqdb_v2.json")
    fake_json(monkeypatch, data["rows"][:1])
    [exact] = await Providers().iqdb(data["original"].encode(), b"prepared")
    from attribution import AttributionPipeline
    pipeline = AttributionPipeline(None, Providers(), None)
    assert exact.match == "exact" and pipeline.select([exact]) is None


async def test_iqdb_exact_flows_into_live_metadata_enrichment(monkeypatch):
    data = fixture("iqdb_v2.json")
    fake_json(monkeypatch, data["rows"][:1])
    instance = Providers()
    [exact] = await instance.iqdb(data["original"].encode(), b"prepared")
    instance.enabled = {"e621 metadata", "e621 iqdb"}

    async def e621_post(post_id):
        assert post_id == "1000000"
        return {"tags": {"artist": ["foo_(artist)"]}, "sources": []}

    monkeypatch.setattr(instance, "e621_post", e621_post)
    from attribution import AttributionPipeline
    enriched = await AttributionPipeline(None, instance, None).enrich(exact)
    assert enriched.artists == ("foo",) and enriched.evidence == "artist_tags"


@pytest.mark.parametrize("payload, reason", [
    ({"success": False, "reason": "invalid file"}, "provider_rejected_search"),
    ({"unexpected": True}, "missing_or_invalid_results_array"),
    ("nope", "missing_or_invalid_results_array"),
    (["junk", 3], "invalid_response"),
])
async def test_iqdb_error_envelopes(monkeypatch, payload, reason):
    fake_json(monkeypatch, payload)
    with pytest.raises(ProviderError) as error:
        await Providers().iqdb(b"x", b"y")
    assert str(error.value) == reason


async def test_iqdb_legacy_posts_wrapper_and_empty(monkeypatch):
    fake_json(monkeypatch, {"posts": [{"post_id": 5, "score": 92, "post": {"id": 5, "file": {"md5": "z"}}}]})
    [item] = await Providers().iqdb(b"x", b"y")
    assert item.url == "https://e621.net/posts/5" and item.match == "iqdb_review"
    fake_json(monkeypatch, [])
    assert await Providers().iqdb(b"x", b"y") == []


# ------------------------------------------------------------------ CR-02 artist_names


def test_artist_names_filters_meta_tags_from_config():
    assert artist_names(["foo_(artist)", "unknown_artist", "Anonymous Artist", "foo"]) == ("foo",)
    assert artist_names("foo") == ()
    assert artist_names([None, 3, " bar "]) == ("bar",)


def test_artist_names_honours_whatever_meta_set_config_provides(monkeypatch):
    monkeypatch.setattr(providers, "META_ARTIST_TAGS", {"conditional_dnp", "Unknown_Artist_Signature"})
    assert artist_names(["conditional_dnp", "foo_(artist)"]) == ("foo",)
    assert artist_names(["unknown artist signature", "Conditional_DNP", "bar"]) == ("bar",)


# ------------------------------------------------------------------ WR-03 canonical URLs


@pytest.mark.parametrize("url, expected", [
    ("https://e621.net/post/show/123", ("https://e621.net/posts/123", "e621")),
    ("http://www.e621.net/posts/123/?q=a", ("https://e621.net/posts/123", "e621")),
    ("https://e926.net/posts/123#x", ("https://e621.net/posts/123", "e621")),
    ("https://www.furaffinity.net/full/55", ("https://www.furaffinity.net/view/55/", "FurAffinity")),
    ("https://furaffinity.net/view/55/", ("https://www.furaffinity.net/view/55/", "FurAffinity")),
    ("https://e621.net/posts/0", ("https://e621.net/posts/0", None)),
    ("https://e621.net/posts?tags=x", ("https://e621.net/posts?tags=x", None)),
    (None, (None, None)),
])
def test_canonical_post_url(url, expected):
    assert canonical_post_url(url) == expected


# ------------------------------------------------------------------ WR-01 FuzzySearch


async def test_fuzzysearch_skips_malformed_rows(monkeypatch):
    fake_json(monkeypatch, fixture("fuzzysearch_mixed.json"))
    results = await Providers().fuzzy(b"original-image-bytes", b"prepared")
    by_url = {item.url: item for item in results}
    assert list(by_url) == ["https://e621.net/posts/4321", "https://www.furaffinity.net/view/777/",
                            "https://www.weasyl.com/~foo/submissions/5/x"]
    e621 = by_url["https://e621.net/posts/4321"]
    assert e621.match == "exact" and e621.artists == ("foo",) and e621.evidence == "artist_tags"
    assert e621.original_urls == ("https://twitter.com/foo/status/1", "https://e621.net/posts/4321")
    assert by_url["https://www.furaffinity.net/view/777/"].original_urls == ()
    assert by_url["https://www.furaffinity.net/view/777/"].match == "similar"


async def test_fuzzysearch_overflowing_site_id_is_skipped_not_fatal(monkeypatch):
    fake_json(monkeypatch, [{"site": "e621", "site_id": float("inf")},
                            {"site": "e621", "site_id": 9, "distance": 0, "artists": ["a"]},
                            {"site": "e621", "site_id": True}, {"site": "e621", "site_id": 12.5}])
    [item] = await Providers().fuzzy(b"x", b"y")
    assert item.url == "https://e621.net/posts/9" and item.match == "hash_match" and item.score == 0


async def test_fuzzysearch_all_rows_malformed_is_invalid_response(monkeypatch):
    fake_json(monkeypatch, [{"site": None}, "x"])
    with pytest.raises(ProviderError, match="invalid_response"):
        await Providers().fuzzy(b"x", b"y")


async def test_fuzzysearch_false_distance_is_not_a_hash_match(monkeypatch):
    fake_json(monkeypatch, [{"site": "e621", "site_id": 9, "distance": False}])
    [item] = await Providers().fuzzy(b"x", b"y")
    assert item.match == "similar" and item.score is None


# ------------------------------------------------------------------ WR-02 / WR-03 SauceNAO


async def test_saucenao_partial_success_normalizes_and_filters(monkeypatch):
    fake_json(monkeypatch, fixture("saucenao_partial.json"))
    results = await Providers().sauce(b"x", b"y")
    assert [(item.url, item.platform, item.match) for item in results] == [
        ("https://e621.net/posts/1234", "e621", "high_similarity"),
        ("https://www.furaffinity.net/view/555/", "FurAffinity", "similar"),
    ]
    assert results[0].artists == ("foo",) and results[0].score == pytest.approx(97.12)
    assert results[1].artists == ("Foo",)


async def test_saucenao_negative_status_and_bad_header(monkeypatch):
    fake_json(monkeypatch, {"header": {"status": -1}, "results": None})
    with pytest.raises(ProviderError, match="provider_rejected_search"):
        await Providers().sauce(b"x", b"y")
    fake_json(monkeypatch, {"error": "nope"})
    with pytest.raises(ProviderError, match="invalid_response"):
        await Providers().sauce(b"x", b"y")


async def test_saucenao_null_results_is_a_miss(monkeypatch):
    fake_json(monkeypatch, {"header": {"status": 0, "minimum_similarity": 50}, "results": None})
    assert await Providers().sauce(b"x", b"y") == []


async def test_saucenao_default_floor_when_header_has_none(monkeypatch):
    fake_json(monkeypatch, {"header": {"status": "0"}, "results": [
        {"header": {"similarity": "49.9"}, "data": {"ext_urls": ["https://example.com/a"]}},
        {"header": {"similarity": "50.1"}, "data": {"ext_urls": ["https://example.com/b"]}},
    ]})
    assert [item.url for item in await Providers().sauce(b"x", b"y")] == ["https://example.com/b"]


async def test_saucenao_and_fuzzysearch_now_corroborate(monkeypatch):
    """WR-03: after normalization the FuzzySearch hash_match + SauceNAO 95%+ path can fire."""
    from attribution import AttributionPipeline
    fake_json(monkeypatch, [{"site": "e621", "site_id": 1234, "distance": 0, "artists": ["foo_(artist)"]}])
    fuzzy = await Providers().fuzzy(b"x", b"y")
    fake_json(monkeypatch, fixture("saucenao_partial.json"))
    sauce = await Providers().sauce(b"x", b"y")
    selected = AttributionPipeline(None, Providers(), None).select([*fuzzy, *sauce])
    assert selected is not None and selected.url == "https://e621.net/posts/1234"
    assert selected.artists == ("foo",)


# ------------------------------------------------------------------ WR-01 Google


async def test_google_skips_bad_rows_and_dedupes(monkeypatch):
    fake_json(monkeypatch, fixture("google_mixed.json"))
    results = await Providers().google(b"x", b"y")
    assert results == [
        Candidate("Google", "https://e621.net/posts/42", "e621.net", "full_image"),
        Candidate("Google", "https://example.org/gallery", "example.org", "similar"),
    ]


@pytest.mark.parametrize("payload, reason", [
    ({"responses": []}, "invalid_response"),
    ({"responses": ["x"]}, "invalid_response"),
    ({}, "invalid_response"),
    ({"responses": [{"error": {"code": 7}}]}, "provider_rejected_search"),
    ({"responses": [{"webDetection": {"pagesWithMatchingImages": "x"}}]}, "invalid_response"),
])
async def test_google_error_shapes(monkeypatch, payload, reason):
    fake_json(monkeypatch, payload)
    with pytest.raises(ProviderError) as error:
        await Providers().google(b"x", b"y")
    assert str(error.value) == reason


async def test_google_no_web_detection_is_a_miss(monkeypatch):
    fake_json(monkeypatch, {"responses": [{}]})
    assert await Providers().google(b"x", b"y") == []
