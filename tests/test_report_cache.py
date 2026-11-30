"""Report cache (``.archmap/cache.json``): size cap, one load per run, shared discovery."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

import archmap.cache as cache
from archmap.cache import compute_fingerprint, load_cached_report, save_cached_report
from archmap.config import load_project_config
from archmap.core import analyze_project

CACHE_PATH = Path(".archmap") / "cache.json"


def _write_project(root: Path) -> None:
    (root / "app").mkdir(parents=True)
    (root / "app" / "__init__.py").write_text("", encoding="utf-8")
    (root / "app" / "a.py").write_text("from app import b\n\ndef fa(): pass\n", encoding="utf-8")
    (root / "app" / "b.py").write_text("import os\n\ndef fb(): pass\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_a.py").write_text(
        "from app import a\n\ndef test_a(): pass\n", encoding="utf-8"
    )


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    _write_project(root)
    return root


def test_report_cache_cap_is_256_mb() -> None:
    # At 20,000 files the report is ~42 MB: a 50 MB cap silently ended reuse
    # for larger projects.
    assert cache._MAX_CACHE_BYTES == 256 * 1024 * 1024


def test_report_over_the_cap_is_neither_written_nor_read(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = load_project_config(project)
    report = analyze_project(project, use_cache=False)
    fingerprint = compute_fingerprint(project, config)
    save_cached_report(project, fingerprint, report)
    size = (project / CACHE_PATH).stat().st_size
    assert load_cached_report(project, fingerprint) is not None

    monkeypatch.setattr(cache, "_MAX_CACHE_BYTES", size - 1)
    assert load_cached_report(project, fingerprint) is None  # over the cap: ignored
    (project / CACHE_PATH).unlink()
    save_cached_report(project, fingerprint, report)
    assert not (project / CACHE_PATH).exists()  # over the cap: not written


def _count_cache_reads(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    reads: list[Path] = []
    real_text, real_bytes = Path.read_text, Path.read_bytes

    def read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self.name == "cache.json":
            reads.append(self)
        return real_text(self, *args, **kwargs)

    def read_bytes(self: Path) -> bytes:
        if self.name == "cache.json":
            reads.append(self)
        return real_bytes(self)

    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    return reads


@pytest.mark.parametrize(
    ("edit", "reused"),
    [("# only a comment\n", True), ("import json\n", False)],
    ids=["body-edit", "import-edit"],
)
def test_cache_file_is_read_once_per_run(
    project: Path, monkeypatch: pytest.MonkeyPatch, edit: str, reused: bool
) -> None:
    analyze_project(project)
    with (project / "app" / "b.py").open("a", encoding="utf-8") as handle:
        handle.write(edit)
    reads = _count_cache_reads(monkeypatch)
    report = analyze_project(project)
    assert report["metrics"]["analysisQuality"]["incremental"]["graphAnalysisReused"] is reused
    assert len(reads) == 1


def test_unchanged_run_reads_cache_file_once(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    analyze_project(project)
    reads = _count_cache_reads(monkeypatch)
    analyze_project(project)
    assert len(reads) == 1


def _count_walks(monkeypatch: pytest.MonkeyPatch, root: Path) -> list[str]:
    import os

    walks: list[str] = []
    real_walk = os.walk

    def walk(top: Any, *args: Any, **kwargs: Any) -> Any:
        if Path(top).resolve() == root.resolve():
            walks.append(str(top))
        return real_walk(top, *args, **kwargs)

    monkeypatch.setattr(os, "walk", walk)
    return walks


def _count_stats(monkeypatch: pytest.MonkeyPatch, paths: set[Path]) -> list[Path]:
    calls: list[Path] = []
    real_stat = Path.stat

    def stat(self: Path, *args: Any, **kwargs: Any) -> Any:
        # Not ``self.resolve()``: on CPython <= 3.12 POSIX it calls ``stat()``
        # itself, which would recurse into this patch forever.
        resolved = Path(os.path.realpath(self))
        if resolved in paths:
            calls.append(resolved)
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    return calls


def test_miss_reuses_the_fingerprint_discovery(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a miss, parse_project neither walks the tree nor stats files again."""
    analyze_project(project)
    with (project / "app" / "b.py").open("a", encoding="utf-8") as handle:
        handle.write("# only a comment\n")
    files = {
        (project / rel).resolve()
        for rel in ("app/__init__.py", "app/a.py", "app/b.py", "tests/test_a.py")
    }
    walks = _count_walks(monkeypatch, project)
    stats = _count_stats(monkeypatch, files)
    report = analyze_project(project)
    assert report["metrics"]["analysisQuality"]["incremental"]["filesParsed"] == 1
    assert len(walks) == 2  # the fingerprint's source and test discovery, nothing more
    assert sorted(stats) == sorted(files)  # one stat per source and test file


def test_parse_with_scan_equals_parse_without(tmp_path: Path) -> None:
    from archmap.cache import scan_project
    from archmap.core.incremental.file_index import FileIndex
    from archmap.core.parser import parse_project

    root = tmp_path / "proj"
    _write_project(root)
    (root / "app" / "big.py").write_text("x = 1\n" * 40, encoding="utf-8")  # oversized
    (root / "app" / "bad.py").write_bytes(b"\xff\xfe\x00broken")  # undecodable
    (root / "tests" / "test_big.py").write_text("y = 2\n" * 40, encoding="utf-8")
    config = load_project_config(root)
    config["analysis"]["max_file_size_bytes"] = 100

    def run(use_scan: bool) -> dict[str, Any]:
        scan = scan_project(root, config) if use_scan else None
        result = dict(parse_project(root, config=config, index=FileIndex("env"), scan=scan))
        result["diagnostics"] = {
            k: v for k, v in result["diagnostics"].items() if k != "timingsMs"
        }
        return result

    with_scan, without = run(True), run(False)
    assert with_scan == without
    assert with_scan["diagnostics"]["oversized"] == ["app/big.py"]
    assert with_scan["diagnostics"]["decodeErrors"] == ["app/bad.py"]


def test_compute_fingerprint_is_the_scan_fingerprint(project: Path) -> None:
    from archmap.cache import scan_project

    config = load_project_config(project)
    scan = scan_project(project, config)
    assert scan.fingerprint == compute_fingerprint(project, config)
    assert [p.name for p in scan.source_files] == ["__init__.py", "a.py", "b.py"]
    assert list(scan.test_files) == ["tests/test_a.py"]
