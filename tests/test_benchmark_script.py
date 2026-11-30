from __future__ import annotations

import importlib.util
import tracemalloc
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "benchmark.py"


def _load():
    spec = importlib.util.spec_from_file_location("archmap_benchmark", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_timing_passes_are_untraced_and_memory_pass_is_separate(monkeypatch):
    bench = _load()
    real = bench.analyze_project
    tracing: list[bool] = []

    def spy(*args, **kwargs):
        tracing.append(tracemalloc.is_tracing())
        return real(*args, **kwargs)

    monkeypatch.setattr(bench, "analyze_project", spy)
    row = bench.run_size(20, "python", "layered", repeat=2)
    assert tracing == [False, False, True]
    assert row["peakMb"] is not None and row["seconds"] > 0
    assert "impact" in row["stagesMs"]


def test_no_memory_skips_traced_pass(monkeypatch):
    bench = _load()
    real = bench.analyze_project
    tracing: list[bool] = []

    def spy(*args, **kwargs):
        tracing.append(tracemalloc.is_tracing())
        return real(*args, **kwargs)

    monkeypatch.setattr(bench, "analyze_project", spy)
    row = bench.run_size(20, "python", "layered", repeat=1, measure_memory=False)
    assert tracing == [False]
    assert row["peakMb"] is None


def test_markdown_table_comes_from_the_baseline_file(tmp_path):
    import json

    bench = _load()
    payload = {
        "rows": [
            {
                "files": 1000,
                "language": "python",
                "shape": "cycle",
                "seconds": 1.234,
                "peakMb": 8.1,
            },
            {"files": 5000, "language": "python", "shape": "cycle", "seconds": 3.0, "peakMb": None},
        ]
    }
    table = bench.render_markdown(payload)
    assert "| Scenario | 1,000 files | 5,000 files |" in table
    assert "| python, cycle | 1.2 s / 8 MB | 3.0 s / n/a |" in table
    # The shipped baseline renders without error.
    shipped = Path(__file__).resolve().parents[1] / "benchmarks" / "baseline.json"
    assert "20,000 files" in bench.render_markdown(json.loads(shipped.read_text(encoding="utf-8")))


def test_performance_page_table_matches_baseline():
    """docs/performance.md embeds the generated table; no hand-typed numbers."""
    import json

    bench = _load()
    root = Path(__file__).resolve().parents[1]
    table = bench.render_markdown(
        json.loads((root / "benchmarks" / "baseline.json").read_text(encoding="utf-8"))
    )
    page = (root / "docs" / "performance.md").read_text(encoding="utf-8")
    assert table in page


def _row(files, seconds, runner=None, platform_name="Linux-6.1", **extra):
    row = {
        "files": files,
        "language": "python",
        "shape": "layered",
        "seconds": seconds,
        "peakMb": None,
        **extra,
    }
    if runner is not None:
        row["machine"] = {
            "python": "3.13.1",
            "platform": platform_name,
            "cpuCount": 4,
            "runner": runner,
        }
    return row


def test_markdown_option_renders_tables_per_runner(tmp_path, capsys):
    import json

    bench = _load()
    payload = {
        "rows": [
            _row(1000, 1.0),  # no per-row machine: inherits the top level
            _row(
                1000,
                2.0,
                runner="github-ubuntu-latest",
                repeatSeconds={"cached": 0.1, "bodyEdit": 0.3, "importEdit": 0.5},
            ),
            _row(1000, 9.0, runner="termux", platform_name="Linux-5.4-aarch64"),
        ],
        "machine": {"python": "3.14.7", "platform": "Windows-11", "cpuCount": 12},
    }
    path = tmp_path / "b.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    bench.main(["--markdown", str(path)])
    out = capsys.readouterr().out
    blocks = {
        name: out.index(name)
        for name in ("**windows-desktop**", "**github-ubuntu-latest**", "**termux**")
    }
    assert blocks["**windows-desktop**"] < blocks["**github-ubuntu-latest**"] < blocks["**termux**"]
    assert out.count("| Scenario | 1,000 files |") == 3
    windows, rest = out.split("**github-ubuntu-latest**")
    ubuntu, termux = rest.split("**termux**")
    assert "| python, layered | 1.0 s / n/a |" in windows
    assert "| python, layered | 2.0 s / n/a |" in ubuntu
    assert "| python, layered | 9.0 s / n/a |" in termux
    # Only the runner with repeat timings gets a "Repeat runs" table.
    assert "Repeat runs" in ubuntu and "Repeat runs" not in windows + termux
    assert "| python, layered | 1,000 | 2.0 s | 0.1 s | 0.3 s | 0.5 s |" in ubuntu


def test_markdown_option_defaults_to_shipped_baseline(capsys, monkeypatch):
    import json

    bench = _load()
    root = Path(__file__).resolve().parents[1]
    monkeypatch.chdir(root)
    bench.main(["--markdown"])
    shipped = json.loads((root / "benchmarks" / "baseline.json").read_text(encoding="utf-8"))
    assert capsys.readouterr().out.strip() == bench.render_markdown(shipped)


def test_rows_without_machine_inherit_top_level():
    bench = _load()
    payload = {
        "rows": [_row(1000, 1.0), _row(5000, 2.0, runner="termux")],
        "machine": {"python": "3.14.7", "platform": "Windows-11", "cpuCount": 12},
    }
    first, second = (bench.row_machine(payload, r) for r in payload["rows"])
    assert first == {
        "python": "3.14.7",
        "platform": "Windows-11",
        "cpuCount": 12,
        "runner": "windows-desktop",
    }
    assert second["runner"] == "termux" and second["platform"] == "Linux-6.1"


def test_incremental_flag_records_repeat_seconds(monkeypatch):
    bench = _load()
    real = bench.analyze_project
    calls: list[tuple[bool, dict]] = []

    def spy(root, *args, **kwargs):
        report = real(root, *args, **kwargs)
        calls.append((kwargs.get("use_cache", True), report))
        return report

    monkeypatch.setattr(bench, "analyze_project", spy)
    row = bench.run_size(50, "python", "layered", repeat=1, measure_memory=False, incremental=True)
    repeat = row["repeatSeconds"]
    assert set(repeat) == {"cached", "bodyEdit", "importEdit"}
    assert all(v > 0 for v in repeat.values())
    # uncached timing run, then: cold cached run, cached, bodyEdit, importEdit.
    assert [c[0] for c in calls] == [False, True, True, True, True]
    stats = [c[1]["metrics"]["analysisQuality"]["incremental"] for c in calls[1:]]
    edges = [c[1]["metrics"]["totalDependencies"] for c in calls[1:]]
    assert stats[1]["filesParsed"] == 0
    assert stats[2]["filesParsed"] == 1 and stats[2]["graphAnalysisReused"] is True
    assert stats[3]["filesParsed"] == 1 and stats[3]["graphAnalysisReused"] is False
    assert edges[2] == edges[0] and edges[3] == edges[0] + 1  # the new import resolves


def test_rows_carry_machine_with_runner():
    bench = _load()
    machine = bench.machine_info("termux")
    assert machine["runner"] == "termux"
    assert set(machine) == {"python", "platform", "cpuCount", "runner"}
