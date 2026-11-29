"""Layer 2 of incremental analysis: reuse of the stored graph analysis."""

from __future__ import annotations

import copy
import json
import os
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import archmap.core as core
from archmap.cache import (
    _REPORT_SCHEMA,
    compute_fingerprint,
    load_cached_report,
    load_cached_report_by_input,
)
from archmap.config import load_project_config
from archmap.core import analyze_project
from archmap.core.incremental.file_index import INDEX_PATH, FileIndex, environment_key
from archmap.core.incremental.reuse import analysis_input_key
from archmap.core.parser import parse_project

CACHE_PATH = Path(".archmap") / "cache.json"


def _write_project(root: Path) -> None:
    (root / "app").mkdir(parents=True)
    (root / "app" / "__init__.py").write_text("", encoding="utf-8")
    (root / "app" / "a.py").write_text("from app import b\n\ndef fa(): pass\n", encoding="utf-8")
    (root / "app" / "b.py").write_text("from app import c\n\ndef fb(): pass\n", encoding="utf-8")
    (root / "app" / "c.py").write_text("import os\n\ndef fc(): pass\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_a.py").write_text(
        "from app import a\n\ndef test_a(): pass\n", encoding="utf-8"
    )


def _normalized(report: dict[str, Any]) -> dict[str, Any]:
    clean = copy.deepcopy(report)
    quality = clean["metrics"]["analysisQuality"]
    quality.pop("timingsMs", None)
    quality.pop("incremental", None)
    return clean


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    _write_project(root)
    return root


@pytest.fixture
def graph_calls(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    calls: list[int] = []
    real = core.analyze_graph

    def counting(*args: Any, **kwargs: Any) -> dict:
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(core, "analyze_graph", counting)
    return calls


def test_body_edit_reuses_graph_analysis(project: Path, graph_calls: list[int]) -> None:
    analyze_project(project)
    assert len(graph_calls) == 1
    with (project / "app" / "b.py").open("a", encoding="utf-8") as handle:
        handle.write("# only a comment\n")

    report = analyze_project(project)
    assert len(graph_calls) == 1
    incremental = report["metrics"]["analysisQuality"]["incremental"]
    assert incremental["graphAnalysisReused"] is True
    assert incremental["filesParsed"] == 1
    assert _normalized(report) == _normalized(analyze_project(project, use_cache=False))


def test_import_edit_reruns_graph_analysis(project: Path, graph_calls: list[int]) -> None:
    analyze_project(project)
    (project / "app" / "a.py").write_text(
        "from app import b\nfrom app import c\n\ndef fa(): pass\n", encoding="utf-8"
    )

    report = analyze_project(project)
    assert len(graph_calls) == 2
    assert report["metrics"]["analysisQuality"]["incremental"]["graphAnalysisReused"] is False
    assert _normalized(report) == _normalized(analyze_project(project, use_cache=False))


def test_reuse_timings_are_current(project: Path) -> None:
    analyze_project(project)
    (project / "app" / "c.py").write_text("import os\n\ndef fc(): return 1\n", encoding="utf-8")

    report = analyze_project(project)
    quality = report["metrics"]["analysisQuality"]
    assert quality["incremental"]["graphAnalysisReused"] is True
    assert set(quality["timingsMs"]) == {"discover", "parse"}


def test_config_cache_false_disables_both_layers(project: Path) -> None:
    (project / ".archmap.toml").write_text("[analysis]\ncache = false\n", encoding="utf-8")
    analyze_project(project)
    report = analyze_project(project)
    assert not (project / INDEX_PATH).exists()
    assert not (project / CACHE_PATH).exists()
    assert "incremental" not in report["metrics"]["analysisQuality"]


def test_use_cache_false_writes_nothing(project: Path) -> None:
    report = analyze_project(project, use_cache=False)
    assert not (project / ".archmap").exists()
    assert "incremental" not in report["metrics"]["analysisQuality"]


def test_reduced_run_not_saved_index_kept(project: Path) -> None:
    report = analyze_project(project, time_budget=0.000001)
    assert report["metrics"]["analysisQuality"]["reductions"]

    config = load_project_config(project)
    key = analysis_input_key(parse_project(project, config=config), config)
    assert load_cached_report_by_input(project, key) is None
    assert load_cached_report(project, compute_fingerprint(project, config)) is None

    assert (project / INDEX_PATH).exists()
    index = FileIndex.load(project, environment_key(config))
    assert index._files  # the per-file facts survived the reduced run


def test_report_schema_is_5() -> None:
    assert _REPORT_SCHEMA == 5


def test_moved_project_restamps_root(
    project: Path, tmp_path: Path, age_files: Callable[..., None]
) -> None:
    age_files(project)
    analyze_project(project)
    moved = tmp_path / "moved"
    shutil.copytree(project, moved)
    config = load_project_config(moved)
    # copytree keeps mtimes, so the stat fast path still hits: restamped too.
    served = load_cached_report(moved, compute_fingerprint(moved, config))
    assert served is not None and served["projectRoot"] == str(moved.resolve())
    # A new mtime with the same content: the stat fingerprint misses, no re-parse.
    target = moved / "app" / "b.py"
    stat = target.stat()
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))
    assert load_cached_report(moved, compute_fingerprint(moved, config)) is None

    report = analyze_project(moved)
    assert report["projectRoot"] == str(moved.resolve())
    incremental = report["metrics"]["analysisQuality"]["incremental"]
    assert incremental["filesParsed"] == 0
    assert incremental["graphAnalysisReused"] is True


def test_key_ignores_index_and_timings(project: Path) -> None:
    config = load_project_config(project)
    plain = parse_project(project, config=config)
    indexed = parse_project(
        project, config=config, index=FileIndex.load(project, environment_key(config))
    )
    assert analysis_input_key(plain, config) == analysis_input_key(indexed, config)


def test_bad_cache_entry_degrades_to_full_run(project: Path, graph_calls: list[int]) -> None:
    analyze_project(project)
    (project / CACHE_PATH).write_text('{"fingerprint": 1, "inputKey": [], "report": 3}')
    with (project / "app" / "b.py").open("a", encoding="utf-8") as handle:
        handle.write("# comment\n")
    report = analyze_project(project)
    assert len(graph_calls) == 2
    assert report["metrics"]["analysisQuality"]["incremental"]["graphAnalysisReused"] is False


def test_fast_path_reports_this_run(
    project: Path, graph_calls: list[int], age_files: Callable[..., None]
) -> None:
    age_files(project)
    first = analyze_project(project)
    second = analyze_project(project)
    assert len(graph_calls) == 1
    quality = second["metrics"]["analysisQuality"]
    assert quality["incremental"] == {
        "filesTotal": first["metrics"]["analysisQuality"]["incremental"]["filesTotal"],
        "filesRead": 0,
        "filesParsed": 0,
        "graphAnalysisReused": True,
    }
    assert set(quality["timingsMs"]) <= {"discover"}
    assert _normalized(second) == _normalized(first)


def test_parallel_parse_failures_are_sorted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from archmap.core.parser.python_parser import PythonParser

    def broken(self: Any, content: str) -> list:
        raise RuntimeError(f"boom {len(content)}")

    monkeypatch.setattr(PythonParser, "parse", broken)
    for i in range(8):
        (tmp_path / f"m{i}.py").write_text("x = 1\n" * (8 - i), encoding="utf-8")

    runs = [
        parse_project(tmp_path, parallel=True)["diagnostics"]["parseFailures"] for _ in range(5)
    ]
    assert len(runs[0]) == 8
    assert all(run == runs[0] for run in runs)
    assert runs[0] == sorted(runs[0], key=lambda item: (item["file"], item["error"]))


def _write_go_project(root: Path) -> None:
    (root / "core").mkdir(parents=True)
    (root / "app").mkdir()
    (root / "go.mod").write_text("module example.com/shop\n", encoding="utf-8")
    (root / "core" / "core.go").write_text("package core\n", encoding="utf-8")
    (root / "app" / "app.go").write_text(
        'package app\n\nimport "example.com/shop/core"\n', encoding="utf-8"
    )


def test_resolver_config_edit_misses_fast_path(tmp_path: Path) -> None:
    # go.mod is not a source file, but resolution reads it: editing it must
    # not serve the stored report.
    _write_go_project(tmp_path)
    analyze_project(tmp_path)
    (tmp_path / "go.mod").write_text("module example.com/renamed\n", encoding="utf-8")

    report = analyze_project(tmp_path)
    assert report["metrics"]["analysisQuality"]["incremental"]["filesParsed"] == 0
    assert _normalized(report) == _normalized(analyze_project(tmp_path, use_cache=False))


def test_new_resolver_config_misses_fast_path(tmp_path: Path) -> None:
    # A tsconfig.json that did not exist was looked up too: creating it counts.
    (tmp_path / "src" / "lib").mkdir(parents=True)
    (tmp_path / "src" / "lib" / "run.ts").write_text("export const run = 1;\n", encoding="utf-8")
    (tmp_path / "src" / "main.ts").write_text(
        "import { run } from '@lib/run';\n", encoding="utf-8"
    )
    first = analyze_project(tmp_path)
    (tmp_path / "tsconfig.json").write_text(
        '{"compilerOptions": {"paths": {"@lib/*": ["src/lib/*"]}}}', encoding="utf-8"
    )

    report = analyze_project(tmp_path)
    assert _normalized(report) != _normalized(first)
    assert _normalized(report) == _normalized(analyze_project(tmp_path, use_cache=False))


def test_cache_without_resolver_inputs_misses_fast_path(project: Path) -> None:
    analyze_project(project)
    data = json.loads((project / CACHE_PATH).read_text(encoding="utf-8"))
    data.pop("resolverInputs")
    (project / CACHE_PATH).write_text(json.dumps(data), encoding="utf-8")
    config = load_project_config(project)
    assert load_cached_report(project, compute_fingerprint(project, config)) is None


def test_same_size_edit_in_one_tick_is_not_served_stale(project: Path) -> None:
    # A coarse-timestamp filesystem: the edit keeps the size and the mtime.
    analyze_project(project)
    target = project / "app" / "a.py"
    stat = target.stat()
    old = target.read_text(encoding="utf-8")
    new = old.replace("from app import b", "from app import c")
    assert len(new) == len(old)
    target.write_text(new, encoding="utf-8")
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    report = analyze_project(project)
    expected = analyze_project(project, use_cache=False)
    assert report["simple"]["edges"] == expected["simple"]["edges"]
    assert _normalized(report) == _normalized(expected)


def test_files_older_than_racy_window_hit_fast_path(
    project: Path, graph_calls: list[int], age_files: Callable[..., None]
) -> None:
    age_files(project)
    analyze_project(project)
    second = analyze_project(project)
    assert len(graph_calls) == 1
    assert second["metrics"]["analysisQuality"]["incremental"]["filesRead"] == 0


def test_racy_run_arms_fast_path_on_the_next_run(
    project: Path, graph_calls: list[int], age_files: Callable[..., None]
) -> None:
    # Fresh files: the first save keeps the input key only, so the second run
    # re-checks the files, reuses the analysis and arms the fast path once the
    # files have left the window.
    analyze_project(project)
    data = json.loads((project / CACHE_PATH).read_text(encoding="utf-8"))
    assert data["fingerprint"] == "" and data["inputKey"]
    age_files(project)
    second = analyze_project(project)
    assert second["metrics"]["analysisQuality"]["incremental"]["graphAnalysisReused"] is True
    third = analyze_project(project)
    assert third["metrics"]["analysisQuality"]["incremental"]["filesRead"] == 0
    assert len(graph_calls) == 1
