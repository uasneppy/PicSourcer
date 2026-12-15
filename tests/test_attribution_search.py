"""End-to-end search() decisions with fake providers (no network)."""
import io
import sqlite3

import pytest
from PIL import Image

import attribution
import config
from attribution import AttributionPipeline, AttributionStore, Outcome, signature_leads
from image_search import SearchResult
from providers import Candidate


@pytest.fixture(autouse=True)
def fixed_config(monkeypatch):
    monkeypatch.setattr(attribution, "ACCEPTED_MATCHES", {"exact", "tossup"})
    monkeypatch.setattr(config, "E621_METADATA_ENABLED", True)
    monkeypatch.setattr(config, "OCR_ENABLED", False)


def image_bytes(seed=0):
    image = Image.new("RGB", (64, 48))
    image.putdata([((x * 4 + seed) % 256, (y * 5) % 256, (x * y + seed) % 256)
                   for y in range(48) for x in range(64)])
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


class FakeFluffle:
    def __init__(self, results=(), failure=None, prepare_error=None):
        self.results = list(results)
        self.failure = failure
        self.prepare_error = prepare_error

    async def prepare(self, data):
        if self.prepare_error:
            raise self.prepare_error
        return b"prepared"

    async def search(self, data, *, prepared=None):
        return SearchResult("Fluffle", self.results, failure_reason=self.failure)


class FakeProviders:
    def __init__(self, post=None, metadata_error=None, results=None):
        self.enabled = set()
        self.post = post
        self.metadata_error = metadata_error
        self.results = results or {}

    async def e621_post(self, post_id):
        if self.metadata_error:
            raise self.metadata_error
        return self.post

    async def run(self, name, original, prepared):
        return SearchResult(name, self.results.get(name, []))


def row(location, platform, match, credits=()):
    return {"location": location, "platform": platform, "match": match, "score": 0.9,
            "credits": [{"name": name} for name in credits]}


async def test_fluffle_e621_exact_is_credited_after_live_confirmation():
    fluffle = FakeFluffle([row("https://e621.net/posts/5", "e621", "exact", ["cached_name"])])
    providers = FakeProviders({"tags": {"artist": ["live_name"]}, "sources": []})
    outcome = await AttributionPipeline(fluffle, providers, None).search(image_bytes(), dry_run=True)
    assert outcome.source.artists == ("live_name",) and outcome.source.evidence == "artist_tags"


async def test_live_no_artist_falls_back_to_bare_link_not_stale_credit():
    fluffle = FakeFluffle([row("https://e621.net/posts/5", "e621", "exact", ["wrong_artist"])])
    providers = FakeProviders({"tags": {"artist": ["unknown_artist"]}, "sources": []})
    outcome = await AttributionPipeline(fluffle, providers, None).search(image_bytes(), dry_run=True)
    assert outcome.source.evidence == "source_link" and outcome.source.artists == ()


async def test_transient_metadata_failure_defers_instead_of_bare_link():
    import aiohttp
    fluffle = FakeFluffle([row("https://e621.net/posts/5", "e621", "exact", ["artist"])])
    providers = FakeProviders(metadata_error=aiohttp.ClientConnectionError())
    outcome = await AttributionPipeline(fluffle, providers, None).search(image_bytes(), dry_run=True)
    assert outcome.source is None and outcome.reason == "metadata_pending"
    assert outcome.failures["e621 metadata"] == "network_error"


async def test_tossup_only_goes_to_review():
    fluffle = FakeFluffle([row("https://e621.net/posts/5", "e621", "tossUp", ["artist"])])
    outcome = await AttributionPipeline(fluffle, FakeProviders(), None).search(image_bytes(), dry_run=True)
    assert outcome.source is None and outcome.reason == "uncorroborated_link"
    assert attribution.evidence_strength(outcome) == "strong"


async def test_conflict_goes_to_review_without_bare_link(tmp_path):
    # Two live-confirmed e621 credits disagree (IQDB results carry no artists until enrich()).
    fluffle = FakeFluffle([row("https://e621.net/posts/5", "e621", "exact", ["a"])])
    providers = FakeProviders({"tags": {"artist": ["artist_a"]}, "sources": []})
    pipeline = AttributionPipeline(fluffle, providers, None)
    first = Candidate("e621 IQDB", "https://e621.net/posts/6", "e621", "exact", ("artist_b",), "artist_tags")

    async def collect(name, original, prepared):
        found, failures = await pipeline.collect(name, original, prepared)
        return [*found, first], failures

    outcome = await pipeline.search(image_bytes(), dry_run=True, collect=collect)
    assert outcome.source is None and outcome.reason == "conflicting_artist_sets"
    assert outcome.leads == ["Artist decision deferred: conflicting_artist_sets"]


async def test_oversize_image_is_a_permanent_outcome(tmp_path):
    fluffle = FakeFluffle(prepare_error=Image.DecompressionBombError("big"))
    outcome = await AttributionPipeline(fluffle, FakeProviders(), None).search(image_bytes(), dry_run=True)
    assert outcome.reason == "image_too_large" and outcome.failures == {"image": "image_too_large"}
    store = AttributionStore(path=tmp_path / "db.sqlite3")
    store.queue("-1001234567890:1", "f", "u", outcome)
    assert store.job("-1001234567890:1")["state"] == "done"
    store.db.close()


class LockedStore:
    """A store whose every query fails as if another process held the database lock."""

    def __getattr__(self, name):
        def fail(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")
        return fail


async def test_store_errors_do_not_escape_search():
    fluffle = FakeFluffle([row("https://x.com/a/status/1", "twitter", "exact", ["a"])])
    pipeline = AttributionPipeline(fluffle, FakeProviders(), LockedStore())
    outcome = await pipeline.search(image_bytes())
    assert outcome.source is None and outcome.reason == "store_error"
    assert attribution.outcome_is_transient(outcome)


async def test_cache_hit_survives_a_failing_cache_refresh(tmp_path, monkeypatch):
    store = AttributionStore(path=tmp_path / "db.sqlite3")
    data = image_bytes()
    import hashlib
    admin = Candidate("admin", "https://example.org/art", "Source", "exact", ("A",), "verified_original")
    store.remember(hashlib.sha256(data).hexdigest(), "0f0f0f0f0f0f0f0f", admin, None)

    def broken_remember(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "remember", broken_remember)
    outcome = await AttributionPipeline(FakeFluffle(), FakeProviders(), store).search(data, "uid")
    assert outcome.source == admin and outcome.reason == "verified_cache"
    store.db.close()


async def test_disallowed_host_from_trusted_provider_goes_to_review():
    poisoned = Candidate("e621 IQDB", "https://evil.example/posts/1", "e621", "exact", ("artist",), "artist_tags")
    providers = FakeProviders({"tags": {"artist": ["artist"]}, "sources": []},
                              results={"e621 IQDB": [poisoned]})
    providers.enabled = {"e621 iqdb"}
    outcome = await AttributionPipeline(FakeFluffle(), providers, None).search(image_bytes(), dry_run=True)
    # enrich() finds no e621 post id on a foreign host, so the candidate keeps its trusted label;
    # the publish gate still refuses to auto-apply the link.
    assert outcome.source is None
    assert outcome.reason == "host_not_allowed"


def test_ocr_leads_drop_emails_and_short_handles():
    text = "contact foo@gmail.com or @ae, art by @RealArtist. https://x.com/RealArtist"
    assert signature_leads(text) == ["https://x.com/RealArtist", "@RealArtist"]


async def test_similar_skips_flat_images(tmp_path):
    store = AttributionStore(path=tmp_path / "db.sqlite3")
    admin = Candidate("admin", "https://example.org/art", "Source", "exact", ("A",), "verified_original")
    store.remember("d1", "0000000000000000", admin, None)
    store.remember("d2", "0f0f0f0f0f0f0f0f", admin, None)
    assert store.similar("0000000000000001") == []
    assert store.similar("0f0f0f0f0f0f0f0e") == [admin]
    store.db.close()


def test_outcome_positional_construction_is_backwards_compatible():
    outcome = Outcome(None, [], {}, [])
    assert outcome.reason is None


async def test_search_records_which_providers_it_queried():
    # WR-03: lets the store tell a self-imposed rate limit after completed providers from a total miss.
    fluffle = FakeFluffle([])
    providers = FakeProviders()
    providers.enabled = {"fuzzysearch", "e621 iqdb"}
    outcome = await AttributionPipeline(fluffle, providers, None).search(image_bytes(), dry_run=True)
    assert outcome.searched == ("Fluffle", "FuzzySearch", "e621 IQDB")
    assert not attribution.outcome_is_transient(outcome)
    limited = attribution.Outcome(None, [], {"e621 IQDB": "rate_limited"}, [], None, outcome.searched)
    assert not attribution.outcome_is_transient(limited)


async def test_rate_limited_metadata_still_defers_the_credit():
    from providers import ProviderError
    fluffle = FakeFluffle([row("https://e621.net/posts/5", "e621", "exact", ["artist"])])
    providers = FakeProviders(metadata_error=ProviderError("rate_limited"))
    outcome = await AttributionPipeline(fluffle, providers, None).search(image_bytes(), dry_run=True)
    assert outcome.source is None and outcome.reason == "metadata_pending"
    assert attribution.outcome_is_transient(outcome)


def big_jpeg(width=3000, height=2000):
    image = Image.new("RGB", (width, height))
    image.paste((200, 30, 30), (0, 0, width // 2, height))
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=80)
    return buffer.getvalue()


def test_analysis_decodes_are_bounded_and_downscaled(monkeypatch):
    # WR-10: perceptual_hash and edge_image share the decode bound and never convert full size.
    import image_search
    entered = []

    class Slots:
        def __enter__(self):
            entered.append(1)

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(image_search, "_DECODE_SLOTS", Slots())
    converted = []
    original_convert = Image.Image.convert

    def convert(self, *args, **kwargs):
        converted.append(self.size)
        return original_convert(self, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "convert", convert)
    data = big_jpeg()
    fingerprint = attribution.perceptual_hash(data)
    assert len(fingerprint) == 16
    edge = attribution.edge_image(data)
    assert edge.startswith(b"\x89PNG")
    assert len(entered) == 2
    assert converted and max(max(size) for size in converted) <= attribution.OCR_DECODE_SIDE
    assert max(converted[0]) <= attribution.PERCEPTUAL_DECODE_SIDE


def test_analysis_rejects_oversize_images_from_the_header(monkeypatch):
    monkeypatch.setattr(config, "MAX_IMAGE_PIXELS", 1_000_000)
    data = big_jpeg(1200, 1000)
    with pytest.raises(Image.DecompressionBombError):
        attribution.perceptual_hash(data)
    with pytest.raises(Image.DecompressionBombError):
        attribution.edge_image(data)


def test_perceptual_hash_of_small_images_is_unchanged():
    # Images within PERCEPTUAL_DECODE_SIDE are hashed exactly as before (stored hashes stay comparable).
    data = image_bytes(3)
    with Image.open(io.BytesIO(data)) as original:
        pixels = list(original.convert("L").resize((9, 8), Image.Resampling.LANCZOS).getdata())
    expected = f"{int(''.join(str(int(pixels[i] > pixels[i + 1])) for i in range(72) if i % 9 != 8), 2):016x}"
    assert attribution.perceptual_hash(data) == expected
