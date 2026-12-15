"""benchmark.py (WR-10): up-front validation, incremental checkpoint, resume, DATA_DIR guard (no network)."""
import json
from argparse import Namespace
from types import SimpleNamespace

import pytest

import benchmark
from config import DATA_DIR


def make_manifest(tmp_path, count, misses):
    rows = []
    for index in range(count):
        (tmp_path / f"{index}.jpg").write_bytes(b"x%d" % index)
        rows.append({"image": f"{index}.jpg", "previous_miss": index < misses})
    return rows


def test_validate_manifest_accepts_a_complete_manifest(tmp_path):
    rows = make_manifest(tmp_path, 200, 100)
    assert benchmark.validate_manifest(rows, tmp_path) is None


@pytest.mark.parametrize("mutate, message", [
    (lambda rows: rows.__setitem__(3, "junk"), "row 3 is not an object"),
    (lambda rows: rows[4].pop("image"), "row 4 has no 'image'"),
    (lambda rows: rows[5].pop("previous_miss"), "row 5 needs"),
    (lambda rows: rows[6].update(image="missing.jpg"), "does not exist"),
    (lambda rows: rows[7].update(artists="foo"), "must be a list"),
    (lambda rows: rows.pop(), "at least 200"),
])
def test_validate_manifest_reports_bad_rows(tmp_path, mutate, message):
    rows = make_manifest(tmp_path, 200, 100)
    mutate(rows)
    assert message in benchmark.validate_manifest(rows, tmp_path)


def test_local_csv_paths_resolve_against_csv_dir(tmp_path, monkeypatch):
    folder = tmp_path / "lists"
    folder.mkdir()
    (folder / "local.csv").write_text("../a.jpg,https://example.com/1 https://example.com/2\n\n")
    monkeypatch.chdir("/")
    sources = benchmark.load_local_sources(folder / "local.csv")
    assert sources == {str((tmp_path / "a.jpg").resolve()): ["https://example.com/1", "https://example.com/2"]}
    (folder / "bad.csv").write_text("a.jpg,link,extra\n")
    with pytest.raises(ValueError):
        benchmark.load_local_sources(folder / "bad.csv")


def test_refuses_paths_inside_data_dir(tmp_path):
    assert benchmark.inside_data_dir(DATA_DIR / "report.json")
    assert not benchmark.inside_data_dir(tmp_path / "report.json")


def test_benchmark_does_not_log_to_the_bot_file():
    import os
    assert os.environ.get("PICSOURCER_LOG_FILE") is not None


class FakePipeline:
    calls = 0
    crash_at = None

    def __init__(self, fluffle, providers, store):
        pass

    async def collect(self, name, original, prepared):
        return [], {}

    async def search(self, image, *, dry_run, collect):
        FakePipeline.calls += 1
        if FakePipeline.crash_at is not None and FakePipeline.calls == FakePipeline.crash_at:
            raise RuntimeError("crash")
        await collect("Fluffle", image, b"prepared")
        return SimpleNamespace(source=None, candidates=[], failures={})

    def select(self, candidates):
        return None

    @staticmethod
    def select_source_link(candidates):
        return None


async def test_checkpoint_survives_a_crash_and_resume_skips_paid_work(tmp_path, monkeypatch):
    monkeypatch.setattr(benchmark, "AttributionPipeline", FakePipeline)
    rows = make_manifest(tmp_path, 5, 2)
    args = Namespace(provider=[], local_fuzzy_csv=None, manifest=tmp_path / "manifest.json",
                     price=[], monthly_images=3000)
    checkpoint = tmp_path / "report.json.partial.jsonl"
    names = ["Fluffle", "Staged pipeline"]

    FakePipeline.calls, FakePipeline.crash_at = 0, 4
    with pytest.raises(RuntimeError):
        await benchmark.benchmark(args, rows, checkpoint=checkpoint)
    done = benchmark.load_checkpoint(checkpoint, names)
    assert list(done) == ["0.jpg", "1.jpg", "2.jpg"]

    with checkpoint.open("a") as file:
        file.write('{"image": "3.jpg", "names": ')  # Torn final line from the crash.
    done = benchmark.load_checkpoint(checkpoint, names)
    FakePipeline.calls, FakePipeline.crash_at = 0, None
    report = await benchmark.benchmark(args, rows, checkpoint=checkpoint, done=done)
    assert FakePipeline.calls == 2  # Only the two unfinished images were searched again.
    assert report["summary"]["Fluffle"]["images"] == 5
    assert [entry["image"] for entry in report["results"]["Fluffle"]] == [row["image"] for row in rows]
    # Lines appended after the torn one are still readable.
    assert list(benchmark.load_checkpoint(checkpoint, names)) == [row["image"] for row in rows]
    with pytest.raises(ValueError):
        benchmark.load_checkpoint(checkpoint, ["Fluffle", "SauceNAO", "Staged pipeline"])


def test_write_report_is_atomic(tmp_path):
    target = tmp_path / "report.json"
    benchmark.write_report(target, {"a": 1})
    assert json.loads(target.read_text()) == {"a": 1}
    assert [path.name for path in tmp_path.iterdir()] == ["report.json"]
