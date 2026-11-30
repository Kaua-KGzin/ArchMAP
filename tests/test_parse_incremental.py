"""Index-aware ``parse_project``: unchanged files are neither read nor parsed."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from archmap.core.incremental.file_index import INDEX_PATH, FileIndex
from archmap.core.parser import (
    _THREADED_READ_MIN_FILES,
    CACHEABLE_PARSERS,
    parse_project,
    registry,
)
from archmap.core.parser.python_parser import PythonParser
from archmap.core.perf.synthetic import generate_project
from archmap.utils.file_utils import SUPPORTED_EXTENSIONS

ENV = "test-env"
# Well outside the index's racy window, so a stat match is trusted.
_OLD_NS = 1_600_000_000 * 10**9


def _write(root: Path, rel: str, text: str, age_ns: int = 0) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    stamp = _OLD_NS + age_ns
    os.utime(path, ns=(stamp, stamp))
    return path


def _run(root: Path, index: FileIndex) -> dict[str, Any]:
    result = parse_project(root, index=index)
    index.save(root)
    return dict(result)


def _reload(root: Path) -> FileIndex:
    return FileIndex.load(root, ENV)


def _python_project(root: Path) -> None:
    _write(root, "pkg/__init__.py", "")
    _write(root, "pkg/a.py", "from pkg import b\n\ndef f():\n    return 1\n")
    _write(root, "pkg/b.py", "import os\n")


def _without_timings(result: dict[str, Any]) -> dict[str, Any]:
    out = dict(result)
    out.pop("incremental", None)
    out.pop("resolverInputs", None)  # index-only bookkeeping, tested below
    diagnostics = dict(out["diagnostics"])
    diagnostics.pop("timingsMs", None)
    out["diagnostics"] = diagnostics
    return out


def test_cacheable_parsers_are_the_ten_built_ins():
    assert len(CACHEABLE_PARSERS) == 10
    assert PythonParser in CACHEABLE_PARSERS


def test_second_run_parses_nothing(tmp_path):
    _python_project(tmp_path)
    first = _run(tmp_path, FileIndex(ENV))
    assert first["incremental"]["filesParsed"] == 3

    second = _run(tmp_path, _reload(tmp_path))

    assert second["incremental"] == {"filesTotal": 3, "filesRead": 0, "filesParsed": 0}
    assert second["parsedFiles"] == first["parsedFiles"]


def test_body_edit_parses_one(tmp_path):
    _python_project(tmp_path)
    _run(tmp_path, FileIndex(ENV))
    _write(tmp_path, "pkg/a.py", "from pkg import b\n\ndef f():\n    return 2\n", age_ns=10**9)

    second = _run(tmp_path, _reload(tmp_path))

    assert second["incremental"]["filesParsed"] == 1
    assert second["incremental"]["filesRead"] == 1


def test_new_file_resolves_old_import(tmp_path):
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/a.py", "from .b import x\n")
    first = _run(tmp_path, FileIndex(ENV))
    a = next(f for f in first["parsedFiles"] if f["id"] == "pkg/a.py")
    assert a["unresolvedImports"] == [".b"]

    _write(tmp_path, "pkg/b.py", "x = 1\n")
    second = _run(tmp_path, _reload(tmp_path))

    a = next(f for f in second["parsedFiles"] if f["id"] == "pkg/a.py")
    assert [d["id"] for d in a["dependencies"]] == ["pkg/b.py"]
    assert a["unresolvedImports"] == []
    assert second["incremental"]["filesParsed"] == 1  # pkg/b.py only


def test_csharp_files_are_read_but_not_parsed(tmp_path, monkeypatch):
    _write(tmp_path, "App/Program.cs", "using App.Models;\nnamespace App { class P { User u; } }\n")
    _write(tmp_path, "App/Models/User.cs", "namespace App.Models { public class User {} }\n")
    first = _run(tmp_path, FileIndex(ENV))

    opened: list[str] = []
    real_read_text = Path.read_text

    def spy(self: Path, *args: Any, **kwargs: Any) -> str:
        opened.append(self.name)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", spy)
    second = _run(tmp_path, _reload(tmp_path))

    assert second["incremental"]["filesParsed"] == 0
    assert {"Program.cs", "User.cs"} <= set(opened)  # csharp_index reads every body
    assert second["parsedFiles"] == first["parsedFiles"]


class _DummyParser(PythonParser):
    language = "dummy"
    extensions = [".dum"]
    calls = 0

    def parse(self, source_code: str) -> list[Any]:
        type(self).calls += 1
        return super().parse(source_code)


@pytest.fixture
def dummy_parser(monkeypatch):
    monkeypatch.setitem(SUPPORTED_EXTENSIONS, ".dum", "dummy")
    monkeypatch.setitem(registry._parsers, "dummy", _DummyParser())
    monkeypatch.setitem(registry._ext_map, ".dum", "dummy")
    _DummyParser.calls = 0
    return _DummyParser


def test_plugin_parser_not_cached(tmp_path, dummy_parser):
    assert dummy_parser not in CACHEABLE_PARSERS
    _write(tmp_path, "a.py", "x = 1\n")
    _write(tmp_path, "x.dum", "import a\n")
    _run(tmp_path, FileIndex(ENV))
    second = _run(tmp_path, _reload(tmp_path))

    assert dummy_parser.calls == 2
    assert second["incremental"]["filesParsed"] == 1
    saved = json.loads((tmp_path / INDEX_PATH).read_text(encoding="utf-8"))
    assert "x.dum" not in saved["files"]
    assert "a.py" in saved["files"]


def test_parse_failure_is_cached(tmp_path, monkeypatch):
    _write(tmp_path, "good.py", "x = 1\n")
    _write(tmp_path, "bad.py", "BOOM = 1\n")
    real_parse = PythonParser.parse

    def flaky(self: PythonParser, source_code: str) -> list[Any]:
        if "BOOM" in source_code:
            raise ValueError("kaboom")
        return real_parse(self, source_code)

    with monkeypatch.context() as patch:
        patch.setattr(PythonParser, "parse", flaky)
        first = _run(tmp_path, FileIndex(ENV))
    expected = [{"file": "bad.py", "language": "python", "error": "ValueError: kaboom"}]
    assert first["diagnostics"]["parseFailures"] == expected

    second = _run(tmp_path, _reload(tmp_path))

    assert second["diagnostics"]["parseFailures"] == expected
    assert second["incremental"]["filesParsed"] == 0
    assert [f["id"] for f in second["parsedFiles"]] == ["good.py"]


def test_test_files_use_index(tmp_path):
    _python_project(tmp_path)
    _write(tmp_path, "tests/test_x.py", "from pkg import a\n")
    first = _run(tmp_path, FileIndex(ENV))
    assert first["testFiles"] == [{"id": "tests/test_x.py", "dependencies": ["pkg/a.py"]}]

    second = _run(tmp_path, _reload(tmp_path))

    assert second["incremental"] == {"filesTotal": 4, "filesRead": 0, "filesParsed": 0}
    assert second["testFiles"] == first["testFiles"]


def test_threaded_read_with_index(tmp_path):
    generate_project(tmp_path, _THREADED_READ_MIN_FILES + 20, shape="layered")
    plain = parse_project(tmp_path)
    first = _run(tmp_path, FileIndex(ENV))
    # Fresh files sit in the racy window: re-read and hash-checked, not parsed.
    second = _run(tmp_path, _reload(tmp_path))

    assert second["incremental"]["filesParsed"] == 0
    assert first["parsedFiles"] == second["parsedFiles"] == plain["parsedFiles"]


def test_without_index_is_unchanged(tmp_path):
    _python_project(tmp_path)
    _write(tmp_path, "tests/test_x.py", "from pkg import a\n")
    _write(tmp_path, "big.py", "x = 1\n" * 10)
    _write(tmp_path, "latin.py", "")
    (tmp_path / "latin.py").write_bytes(b"x = '\xff'\n")
    config = {"analysis": {"max_file_size_bytes": 50}}

    plain = parse_project(tmp_path, config=config)
    indexed = parse_project(tmp_path, config=config, index=FileIndex(ENV))

    assert "incremental" not in plain
    assert _without_timings(dict(plain)) == _without_timings(dict(indexed))
    assert plain["diagnostics"]["oversized"] == ["big.py"]
    assert plain["diagnostics"]["decodeErrors"] == ["latin.py"]


def test_resolver_inputs_are_recorded(tmp_path):
    _write(tmp_path, "go.mod", "module example.com/app\n")
    _write(tmp_path, "core/run.go", "package core\n")
    _write(tmp_path, "app/app.go", 'package app\n\nimport "example.com/app/core"\n')
    _write(tmp_path, "web/main.ts", "import { x } from '@lib/x';\n")

    result = parse_project(tmp_path, config={}, index=FileIndex(ENV))

    inputs = result["resolverInputs"]
    stat = (tmp_path / "go.mod").stat()
    assert inputs["go.mod"] == [stat.st_mtime_ns, stat.st_size]
    # Looked up but absent: creating it later must count as a change.
    assert inputs["web/tsconfig.json"] is None
    assert inputs["tsconfig.json"] is None
    # Source files are covered by the stat fingerprint already.
    assert not set(inputs) & {"core/run.go", "app/app.go", "web/main.ts"}
    assert "resolverInputs" not in parse_project(tmp_path, config={})


def test_read_pass_stats_each_source_file_once(tmp_path, monkeypatch):
    """The size check's ``stat`` is the one the index fast path compares."""
    _python_project(tmp_path)
    _run(tmp_path, FileIndex(ENV))
    index = _reload(tmp_path)
    sources = {(tmp_path / rel).resolve() for rel in ("pkg/__init__.py", "pkg/a.py", "pkg/b.py")}
    calls: list[Path] = []
    real_stat = Path.stat

    def counting_stat(self, *args, **kwargs):
        # Not ``self.resolve()``: on CPython <= 3.12 POSIX it calls ``stat()``
        # itself, which would recurse into this patch forever.
        resolved = Path(os.path.realpath(self))
        if resolved in sources:
            calls.append(resolved)
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", counting_stat)
    result = parse_project(tmp_path, index=index)
    assert result["incremental"]["filesRead"] == 0
    assert sorted(calls) == sorted(sources)
