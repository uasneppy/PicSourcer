"""Compare opted-in providers on a labeled manifest, without Telegram access.

Every finished image is appended (and fsynced) to a JSONL checkpoint, so a crash never loses paid
provider calls; rerun with --resume to continue. The report and checkpoint may not live inside the
bot's DATA_DIR, and logging goes to stderr only (PICSOURCER_LOG_FILE=none) unless set otherwise.
This process has its own rate limiter: do not run it with the production API keys while the bot
is live, or both share one provider quota and the bot starts getting HTTP 429s.
"""

import os

# Must run before the project modules are imported: logger.py opens its file handler at import,
# and a second RotatingFileHandler on the live bot's bot.log corrupts its rotation.
os.environ.setdefault("PICSOURCER_LOG_FILE", "none")

import argparse  # noqa: E402
import asyncio  # noqa: E402
import csv  # noqa: E402
import json  # noqa: E402
import math  # noqa: E402
import time  # noqa: E402
from dataclasses import asdict  # noqa: E402
from pathlib import Path  # noqa: E402

from attribution import AttributionPipeline, AttributionStore, FALLBACKS, canonical_url, identity  # noqa: E402
from config import DATA_DIR  # noqa: E402
from image_search import ImageSearcher  # noqa: E402
from providers import Candidate, Providers, safe_url  # noqa: E402

MIN_SAMPLES = 200
MIN_PREVIOUS_MISSES = 100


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


def validate_manifest(rows, manifest_dir, *, min_samples=MIN_SAMPLES, min_misses=MIN_PREVIOUS_MISSES):
    """Return an error message for an unusable manifest, or None. Checks every row up front."""
    if not isinstance(rows, list):
        return "The manifest must be a JSON list of rows."
    paths = set()
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            return f"Manifest row {index} is not an object."
        if not isinstance(row.get("image"), str) or not row["image"].strip():
            return f"Manifest row {index} has no 'image' path."
        if not isinstance(row.get("previous_miss"), bool):
            return f"Manifest row {index} needs a true/false 'previous_miss'."
        for field in ("artists", "original_urls"):
            if field in row and not isinstance(row[field], list):
                return f"Manifest row {index} field '{field}' must be a list."
        path = (manifest_dir / row["image"]).resolve()
        if not path.is_file():
            return f"Manifest row {index} image file does not exist: {row['image']}"
        paths.add(path)
    if (len(rows) < min_samples or sum(row["previous_miss"] for row in rows) < min_misses
            or len(paths) != len(rows)):
        return (f"Provide at least {min_samples} distinct sample paths, "
                f"including {min_misses} previous misses.")
    return None


def load_local_sources(csv_path):
    """Read ``path,links`` rows; relative image paths are resolved against the CSV's directory."""
    sources = {}
    with csv_path.open(newline="") as file:
        for line_number, columns in enumerate(csv.reader(file), 1):
            if not columns:
                continue
            if len(columns) != 2:
                raise ValueError(f"{csv_path}: line {line_number} must have exactly 2 columns")
            path, links = columns
            sources[str((csv_path.parent / path).resolve())] = links.split()
    return sources


def inside_data_dir(path):
    return Path(path).resolve().is_relative_to(DATA_DIR.resolve())


def load_checkpoint(path, names):
    """Return ``{manifest image: {provider: record}}`` from a JSONL checkpoint (missing file = empty)."""
    done = {}
    if not path.exists():
        return done
    with path.open(encoding="utf-8") as file:
        for line in file:
            try:
                entry = json.loads(line)
            except ValueError:
                continue  # A line torn by a crash mid-write; that image is simply run again.
            if not isinstance(entry, dict) or not isinstance(entry.get("records"), dict):
                continue
            if entry.get("names") != names:
                raise ValueError("The checkpoint was written with a different provider selection.")
            done[entry["image"]] = entry["records"]
    return done


def write_report(path, report):
    """Write the report atomically (temporary file + fsync + rename)."""
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as file:
            file.write(json.dumps(report, indent=2) + "\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def append_checkpoint(path, entry):
    torn = False
    if path.exists() and path.stat().st_size:
        with path.open("rb") as file:
            file.seek(-1, os.SEEK_END)
            torn = file.read(1) != b"\n"  # A crash cut the last line; start a fresh one.
    with path.open("a", encoding="utf-8") as file:
        file.write(("\n" if torn else "") + json.dumps(entry) + "\n")
        file.flush()
        os.fsync(file.fileno())


async def benchmark(args, rows, *, checkpoint=None, done=None):
    done = {} if done is None else done
    providers, fluffle = Providers(), ImageSearcher()
    providers.enabled.intersection_update({"e621 metadata"})
    providers.enabled.update(name.casefold() for name in args.provider)
    names = ["Fluffle", *args.provider]
    if args.local_fuzzy_csv:
        names.append("FuzzySearch local")
        local_sources = load_local_sources(args.local_fuzzy_csv)
    else:
        local_sources = {}
    all_names = [*names, "Staged pipeline"]
    store = AttributionStore(read_only=True) if (DATA_DIR / "attribution.sqlite3").exists() else None
    pipeline = AttributionPipeline(fluffle, providers, store)
    try:
        for row in rows:
            if row["image"] in done:
                continue
            path = (args.manifest.parent / row["image"]).resolve()
            image = path.read_bytes()
            evidence = {}
            entry = {}

            async def collect(name, original, prepared):
                start = time.monotonic()
                candidates, failures = await pipeline.collect(name, original, prepared)
                evidence[name] = candidates, failures, time.monotonic() - start
                return candidates, failures

            started = time.monotonic()
            staged = await pipeline.search(image, dry_run=True, collect=collect)
            entry["Staged pipeline"] = record(
                row, staged.source, staged.candidates, format_failures(staged.failures),
                time.monotonic() - started,
            )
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
                entry[name] = record(row, selected, candidates, format_failures(failures), elapsed)
            if checkpoint is not None:
                append_checkpoint(checkpoint, {"image": row["image"], "names": all_names, "records": entry})
            done[row["image"]] = entry
    finally:
        if store:
            store.db.close()
        await providers.close()
        await fluffle.cleanup()
    records = {name: [done[row["image"]][name] for row in rows] for name in all_names}
    prices = {name: (float(cost), int(free)) for name, cost, free in args.price}
    return {
        "summary": {name: summarize(entries, args.monthly_images, records["Fluffle"], prices.get(name))
                    for name, entries in records.items()},
        "results": records,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--provider", action="append", choices=FALLBACKS, default=[],
                        help="Explicitly allow sending this sample to this provider")
    parser.add_argument("--local-fuzzy-csv", type=Path)
    parser.add_argument("--price", nargs=3, action="append", default=[],
                        metavar=("PROVIDER", "USD_PER_REQUEST", "FREE_MONTHLY_REQUESTS"))
    parser.add_argument("--monthly-images", type=int, default=3000)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--checkpoint", type=Path,
                        help="JSONL file holding finished images (default: REPORT.partial.jsonl)")
    parser.add_argument("--resume", action="store_true",
                        help="Skip images already recorded in the checkpoint")
    args = parser.parse_args()
    try:
        rows = json.loads(args.manifest.read_text())
    except (OSError, ValueError):
        parser.error("The manifest could not be read as JSON.")
    if error := validate_manifest(rows, args.manifest.parent):
        parser.error(error)
    args.provider = list(dict.fromkeys(args.provider))
    checkpoint = args.checkpoint or args.report.with_name(args.report.name + ".partial.jsonl")
    for path in (args.report, checkpoint):
        if inside_data_dir(path):
            parser.error(f"Refusing to write {path} inside the bot's DATA_DIR; choose another location.")
    if args.local_fuzzy_csv:
        try:
            load_local_sources(args.local_fuzzy_csv)
        except (OSError, ValueError, csv.Error) as error:
            parser.error(str(error))
    names = ["Fluffle", *args.provider, *(["FuzzySearch local"] if args.local_fuzzy_csv else []),
             "Staged pipeline"]
    if checkpoint.exists() and checkpoint.stat().st_size and not args.resume:
        parser.error(f"{checkpoint} already holds results; pass --resume or move it away.")
    try:
        done = load_checkpoint(checkpoint, names) if args.resume else {}
    except (OSError, ValueError) as error:
        parser.error(str(error))
    report = asyncio.run(benchmark(args, rows, checkpoint=checkpoint, done=done))
    write_report(args.report, report)


if __name__ == "__main__":
    main()
