"""Compare opted-in providers on a labeled manifest, without Telegram access."""

import argparse
import asyncio
import csv
import json
import math
import time
from dataclasses import asdict
from pathlib import Path

from attribution import AttributionPipeline, AttributionStore, FALLBACKS, canonical_url, identity
from config import DATA_DIR
from image_search import ImageSearcher
from providers import Candidate, Providers, safe_url


def evaluate(candidate, row):
    if candidate is None:
        return "unresolved", False
    original = {canonical_url(url) for url in row.get("original_urls", []) if safe_url(url)}
    is_original = canonical_url(candidate.url) in original
    if candidate.evidence == "source_link":
        return "source_link", is_original
    if not row.get("artists"):
        return "unlabeled", is_original
    correct = {identity(name) for name in candidate.artists} == {identity(name) for name in row["artists"]}
    return ("correct" if correct else "incorrect"), is_original


def summarize(records, monthly_images, base, price):
    outcomes = [record["outcome"] for record in records]
    correct, incorrect = outcomes.count("correct"), outcomes.count("incorrect")
    adjudicated = correct + incorrect
    unlabeled = outcomes.count("unlabeled")
    precision = correct / adjudicated if adjudicated else None
    # An unjudged credit could be incorrect. Use a one-sided 95% Wilson lower
    # bound with unjudged credits counted conservatively, and withhold the
    # threshold judgment until every issued credit has been reviewed.
    total_credits = adjudicated + unlabeled
    lower_bound = None
    if total_credits:
        z = 1.644854
        rate = correct / total_credits
        scale = 1 + z**2 / total_credits
        margin = z * math.sqrt((rate * (1 - rate) + z**2 / (4 * total_credits)) / total_credits)
        lower_bound = max(0, (rate + z**2 / (2 * total_credits) - margin) / scale)
    coverage = sum(record["any_correct_artist_candidate"] for record in records)

    def found(record):
        return record["any_correct_artist_candidate"] or record["any_verified_original_candidate"]

    recovery = sum(found(row) and not found(baseline) for row, baseline in zip(records, base))
    return {
        "images": len(records), "correct_automatic_credits": correct,
        "incorrect_automatic_credits": incorrect, "unlabeled_automatic_credits": unlabeled,
        "adjudicated_automatic_credits": adjudicated,
        "unresolved": outcomes.count("unresolved"),
        "automatic_source_links_without_artist": outcomes.count("source_link"),
        "automatic_source_link_rate": (len(records) - outcomes.count("unresolved")) / len(records),
        "correct_automatic_attribution_rate": correct / len(records),
        "images_with_correct_artist_candidate_rate": coverage / len(records),
        "verified_original_rate": sum(record["verified_original"] for record in records) / len(records),
        "images_with_verified_original_candidate_rate": sum(
            record["any_verified_original_candidate"] for record in records
        ) / len(records),
        "images_recovered_over_fluffle": recovery,
        "previous_misses_recovered_over_fluffle": sum(
            row["previous_miss"] and found(row) and not found(baseline)
            for row, baseline in zip(records, base)
        ),
        "automatic_precision": precision,
        "precision_lower_bound_95_percent": lower_bound,
        "meets_99_percent_precision": (
            lower_bound >= .99 if lower_bound is not None and adjudicated >= 100 and not unlabeled else None
        ),
        "api_failures": sum(bool(record["failure"]) for record in records),
        "mean_seconds": sum(record["seconds"] for record in records) / len(records),
        "estimated_monthly_usd": max(0, monthly_images - price[1]) * price[0] if price else None,
    }


def record(row, candidate, candidates, failure, elapsed):
    outcome, is_original = evaluate(candidate, row)
    originals = {canonical_url(url) for url in row.get("original_urls", []) if safe_url(url)}
    return {
        "image": row["image"], "previous_miss": row["previous_miss"],
        "seconds": elapsed, "failure": failure, "outcome": outcome, "verified_original": is_original,
        "any_correct_artist_candidate": any(evaluate(item, row)[0] == "correct" for item in candidates),
        "any_verified_original_candidate": any(canonical_url(item.url) in originals for item in candidates),
        "automatic_credit": asdict(candidate) if candidate and outcome != "source_link" else None,
        "source_link": asdict(candidate) if outcome == "source_link" else None,
        "candidates": [asdict(item) for item in candidates],
    }


def format_failures(failures):
    return "; ".join(f"{name}: {reason}" for name, reason in failures.items()) or None


async def benchmark(args, rows):
    providers, fluffle = Providers(), ImageSearcher()
    providers.enabled.intersection_update({"e621 metadata"})
    providers.enabled.update(name.casefold() for name in args.provider)
    names = ["Fluffle", *args.provider]
    if args.local_fuzzy_csv:
        names.append("FuzzySearch local")
        with args.local_fuzzy_csv.open(newline="") as file:
            local_sources = {str(Path(path).resolve()): links.split() for path, links in csv.reader(file)}
    else:
        local_sources = {}
    records = {name: [] for name in [*names, "Staged pipeline"]}
    store = AttributionStore(read_only=True) if (DATA_DIR / "attribution.sqlite3").exists() else None
    pipeline = AttributionPipeline(fluffle, providers, store)
    try:
        for row in rows:
            path = (args.manifest.parent / row["image"]).resolve()
            image = path.read_bytes()
            evidence = {}

            async def collect(name, original, prepared):
                start = time.monotonic()
                candidates, failures = await pipeline.collect(name, original, prepared)
                evidence[name] = candidates, failures, time.monotonic() - start
                return candidates, failures

            started = time.monotonic()
            staged = await pipeline.search(image, dry_run=True, collect=collect)
            records["Staged pipeline"].append(record(
                row, staged.source, staged.candidates, format_failures(staged.failures),
                time.monotonic() - started,
            ))
            for name in names:
                if name == "FuzzySearch local":
                    candidates = [Candidate(name, url, "Source", "similar")
                                  for url in local_sources.get(str(path), []) if safe_url(url)]
                    failures, elapsed = {}, 0
                else:
                    if name not in evidence and staged.failures.get("image") == "invalid_image":
                        evidence[name] = [], {name: "invalid_image"}, 0
                    if name not in evidence:
                        await collect(name, image, None)
                    candidates, failures, elapsed = evidence[name]
                selected = pipeline.select(candidates) or pipeline.select_source_link(candidates)
                records[name].append(record(row, selected, candidates, format_failures(failures), elapsed))
    finally:
        if store:
            store.db.close()
        await providers.close()
        await fluffle.cleanup()
    prices = {name: (float(cost), int(free)) for name, cost, free in args.price}
    return {
        "summary": {name: summarize(entries, args.monthly_images, records["Fluffle"], prices.get(name))
                    for name, entries in records.items()},
        "results": records,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--provider", action="append", choices=FALLBACKS, default=[],
                        help="Explicitly allow sending this sample to this provider")
    parser.add_argument("--local-fuzzy-csv", type=Path)
    parser.add_argument("--price", nargs=3, action="append", default=[],
                        metavar=("PROVIDER", "USD_PER_REQUEST", "FREE_MONTHLY_REQUESTS"))
    parser.add_argument("--monthly-images", type=int, default=3000)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    rows = json.loads(args.manifest.read_text())
    if (not isinstance(rows, list) or len(rows) < 200
            or sum(row.get("previous_miss") is True for row in rows) < 100
            or len({(args.manifest.parent / row["image"]).resolve() for row in rows}) != len(rows)):
        parser.error("Provide at least 200 distinct sample paths, including 100 previous misses.")
    args.provider = list(dict.fromkeys(args.provider))
    args.report.write_text(json.dumps(asyncio.run(benchmark(args, rows)), indent=2) + "\n")


if __name__ == "__main__":
    main()
