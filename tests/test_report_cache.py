"""Report cache (``.archmap/cache.json``): size cap, one load per run, shared discovery."""
from __future__ import annotations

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
