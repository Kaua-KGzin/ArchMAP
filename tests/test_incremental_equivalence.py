"""The core promise of incremental analysis: it never changes the report.

For every language and every kind of change, an incremental run must equal a
full run (``use_cache=False``) on the same tree, except for the two fields
that describe the run itself (``timingsMs``, ``incremental``). After each
change a second incremental run, with nothing changed, must still equal the
full one: that catches a corrupted index and a stale fast path.

The projects are built in ``tmp_path``; each one actually resolves imports
(Python packages, tsconfig ``paths``, the ``go.mod`` module, C# namespaces,
composer PSR-4), so a stale resolution would show up as a different graph.
"""

from __future__ import annotations

import copy
import os
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from archmap.core import analyze_project


def _normalized(report: dict[str, Any]) -> dict[str, Any]:
    """``report`` without the fields that describe the run, not the code."""
    clean = copy.deepcopy(report)
    quality = clean["metrics"]["analysisQuality"]
    quality.pop("timingsMs", None)
    quality.pop("incremental", None)
    return clean


def _assert_incremental_equals_full(root: Path) -> dict[str, Any]:
    incremental = analyze_project(root)
    full = analyze_project(root, use_cache=False)
    assert _normalized(incremental) == _normalized(full)
    # Nothing changed since: the stored index and report must still be right.
    again = analyze_project(root)
    assert _normalized(again) == _normalized(full)
    return full


@dataclass(frozen=True)
class Lang:
    """A small project in one language, plus the files each mutation touches."""

    files: dict[str, str]
    body_edit: tuple[str, str]
    add_import: tuple[str, str]
    remove_import: tuple[str, str]
    # A file the project imports but that does not exist yet.
    missing_file: tuple[str, str]
    delete: str
    rename: tuple[str, str]
    syntax_error: tuple[str, str]
    test_file: tuple[str, str]
    existing_test: str
    # A source file that grows past a small max_file_size_bytes.
    grow: str
    resolver_config: tuple[str, str] | None = None
    extra: dict[str, str] = field(default_factory=dict)


# Every project has an `extra/` directory that `ignore_dirs` removes.
PYTHON = Lang(
    files={
        "pkg/__init__.py": "",
        "pkg/core.py": "def run():\n    return 1\n",
        "pkg/service.py": (
            "from pkg import core\nfrom pkg import util\n\n"
            "def serve():\n    return core.run() + util.helper()\n"
        ),
        "pkg/util.py": "def helper():\n    return 2\n",
        "pkg/api.py": "from pkg import service\nfrom pkg import missing\n",
        "extra/__init__.py": "",
        "extra/tool.py": "from pkg import core\n",
        "tests/test_core.py": "from pkg import core\n\ndef test_run():\n    assert core.run()\n",
    },
    body_edit=("pkg/core.py", "def run():\n    return 42\n"),
    add_import=("pkg/util.py", "from pkg import core\n\ndef helper():\n    return core.run()\n"),
    remove_import=(
        "pkg/service.py",
        "from pkg import core\n\ndef serve():\n    return core.run()\n",
    ),
    missing_file=("pkg/missing.py", "VALUE = 1\n"),
    delete="pkg/util.py",
    rename=("pkg/util.py", "pkg/helpers.py"),
    syntax_error=("pkg/core.py", "def run(:\n    return\n"),
    test_file=("tests/test_service.py", "from pkg import service\n"),
    existing_test="tests/test_core.py",
    grow="pkg/util.py",
)

TYPESCRIPT = Lang(
    files={
        "tsconfig.json": (
            '{"compilerOptions": {"baseUrl": ".", "paths": {"@core/*": ["src/core/*"]}}}\n'
        ),
        "src/core/run.ts": "export function run(): number { return 1; }\n",
        "src/alt/run.ts": "export function run(): number { return 3; }\n",
        "src/service.ts": (
            "import { run } from '@core/run';\nimport { helper } from './util';\n"
            "export const serve = () => run() + helper();\n"
        ),
        "src/util.ts": "export const helper = () => 2;\n",
        "src/api.ts": "import { serve } from './service';\nimport { ghost } from './missing';\n",
        "extra/tool.ts": "import { run } from '../src/core/run';\n",
        "tests/run.test.ts": "import { run } from '../src/core/run';\n",
    },
    body_edit=("src/core/run.ts", "export function run(): number { return 42; }\n"),
    add_import=(
        "src/util.ts",
        "import { run } from '@core/run';\nexport const helper = () => run();\n",
    ),
    remove_import=(
        "src/service.ts",
        "import { run } from '@core/run';\nexport const serve = () => run();\n",
    ),
    missing_file=("src/missing.ts", "export const ghost = 1;\n"),
    delete="src/util.ts",
    rename=("src/util.ts", "src/helpers.ts"),
    syntax_error=("src/core/run.ts", "export function run( { return ;;; }}}\nimport {\n"),
    test_file=("tests/service.test.ts", "import { serve } from '../src/service';\n"),
    existing_test="tests/run.test.ts",
    grow="src/util.ts",
    # The alias now points at another directory: same source, other edges.
    resolver_config=(
        "tsconfig.json",
        '{"compilerOptions": {"baseUrl": ".", "paths": {"@core/*": ["src/alt/*"]}}}\n',
    ),
)

GO = Lang(
    files={
        "go.mod": "module example.com/app\n\ngo 1.21\n",
        "core/run.go": "package core\n\nfunc Run() int { return 1 }\n",
        "service/service.go": (
            'package service\n\nimport (\n\t"example.com/app/core"\n\t"example.com/app/util"\n)\n\n'
            "func Serve() int { return core.Run() + util.Helper() }\n"
        ),
        "util/util.go": "package util\n\nfunc Helper() int { return 2 }\n",
        "api/api.go": (
            'package api\n\nimport (\n\t"example.com/app/service"\n\t"example.com/app/missing"\n)\n'
        ),
        "extra/tool.go": 'package extra\n\nimport "example.com/app/core"\n',
        "tests/core_test.go": 'package tests\n\nimport "example.com/app/core"\n',
    },
    body_edit=("core/run.go", "package core\n\nfunc Run() int { return 42 }\n"),
    add_import=(
        "util/util.go",
        'package util\n\nimport "example.com/app/core"\n\n'
        "func Helper() int { return core.Run() }\n",
    ),
    remove_import=(
        "service/service.go",
        'package service\n\nimport "example.com/app/core"\n\n'
        "func Serve() int { return core.Run() }\n",
    ),
    missing_file=("missing/missing.go", "package missing\n\nconst Value = 1\n"),
    delete="util/util.go",
    rename=("util/util.go", "util/helpers.go"),
    syntax_error=(
        "core/run.go",
        'package core\n\nimport (\n\t"example.com/app/util"\n\nfunc {{{\n',
    ),
    test_file=("tests/service_test.go", 'package tests\n\nimport "example.com/app/service"\n'),
    existing_test="tests/core_test.go",
    grow="util/util.go",
    # Every `example.com/app/...` import becomes external.
    resolver_config=("go.mod", "module example.com/renamed\n\ngo 1.21\n"),
)

CSHARP = Lang(
    files={
        "Shop/Domain/Sale.cs": "namespace Shop.Domain;\npublic class Sale { }\n",
        "Shop/Domain/Refund.cs": "namespace Shop.Domain;\npublic class Refund { }\n",
        "Shop/Billing/Invoice.cs": "namespace Shop.Billing;\npublic class Invoice { }\n",
        "Shop/App/Checkout.cs": (
            "using Shop.Domain;\nnamespace Shop.App;\n"
            "public class Checkout { public void Run() { var s = new Sale(); } }\n"
        ),
        "Shop/App/Report.cs": (
            "using Shop.Domain;\nusing Shop.Billing;\nnamespace Shop.App;\n"
            "public class Report {\n"
            "    public void Run() { var i = new Invoice(); var r = new Refund(); }\n"
            "}\n"
        ),
        "Shop/App/Api.cs": (
            "using Shop.Missing;\nnamespace Shop.App;\n"
            "public class Api { public void Run() { var g = new Ghost(); } }\n"
        ),
        "extra/Tool.cs": (
            "using Shop.Domain;\nnamespace Extra;\n"
            "public class Tool { public void Run() { var s = new Sale(); } }\n"
        ),
        "tests/CheckoutTests.cs": (
            "using Shop.App;\nnamespace Shop.Tests;\n"
            "public class CheckoutTests { public void Run() { var c = new Checkout(); } }\n"
        ),
    },
    # Same `using`, another type in the method body: the edge moves.
    body_edit=(
        "Shop/App/Checkout.cs",
        "using Shop.Domain;\nnamespace Shop.App;\n"
        "public class Checkout { public void Run() { var r = new Refund(); } }\n",
    ),
    add_import=(
        "Shop/App/Checkout.cs",
        "using Shop.Domain;\nusing Shop.Billing;\nnamespace Shop.App;\n"
        "public class Checkout {\n"
        "    public void Run() { var s = new Sale(); var i = new Invoice(); }\n"
        "}\n",
    ),
    remove_import=(
        "Shop/App/Report.cs",
        "using Shop.Domain;\nnamespace Shop.App;\n"
        "public class Report { public void Run() { var r = new Refund(); } }\n",
    ),
    missing_file=("Shop/Missing/Ghost.cs", "namespace Shop.Missing;\npublic class Ghost { }\n"),
    delete="Shop/Domain/Refund.cs",
    rename=("Shop/Billing/Invoice.cs", "Shop/Billing/Bill.cs"),
    syntax_error=("Shop/Domain/Sale.cs", "namespace Shop.Domain;\npublic class Sale { {{ ((\n"),
    test_file=(
        "tests/ReportTests.cs",
        "using Shop.App;\nnamespace Shop.Tests;\n"
        "public class ReportTests { public void Run() { var r = new Report(); } }\n",
    ),
    existing_test="tests/CheckoutTests.cs",
    grow="Shop/Billing/Invoice.cs",
)

PHP = Lang(
    files={
        "composer.json": '{"autoload": {"psr-4": {"Acme\\\\": "src/"}}}\n',
        "src/Models/User.php": "<?php\nnamespace Acme\\Models;\nclass User {}\n",
        # Same relative path under another root: only PSR-4 picks between them.
        "legacy/Models/User.php": "<?php\nnamespace Acme\\Models;\nclass User {}\n",
        "src/Support/Helper.php": "<?php\nnamespace Acme\\Support;\nclass Helper {}\n",
        "src/Services/UserService.php": (
            "<?php\nnamespace Acme\\Services;\n"
            "use Acme\\Models\\User;\nuse Acme\\Support\\Helper;\nclass UserService {}\n"
        ),
        "src/Http/Api.php": (
            "<?php\nnamespace Acme\\Http;\n"
            "use Acme\\Services\\UserService;\nuse Acme\\Ghosts\\Ghost;\nclass Api {}\n"
        ),
        "extra/Tool.php": "<?php\nuse Acme\\Models\\User;\n",
        "tests/UserTest.php": "<?php\nuse Acme\\Models\\User;\nclass UserTest {}\n",
    },
    body_edit=(
        "src/Models/User.php",
        "<?php\nnamespace Acme\\Models;\nclass User { public $name = 'x'; }\n",
    ),
    add_import=(
        "src/Support/Helper.php",
        "<?php\nnamespace Acme\\Support;\nuse Acme\\Models\\User;\nclass Helper {}\n",
    ),
    remove_import=(
        "src/Services/UserService.php",
        "<?php\nnamespace Acme\\Services;\nuse Acme\\Models\\User;\nclass UserService {}\n",
    ),
    missing_file=("src/Ghosts/Ghost.php", "<?php\nnamespace Acme\\Ghosts;\nclass Ghost {}\n"),
    delete="src/Support/Helper.php",
    rename=("src/Support/Helper.php", "src/Support/Assist.php"),
    syntax_error=("src/Models/User.php", "<?php\nnamespace Acme\\Models;\nclass User { (((\n"),
    test_file=("tests/ServiceTest.php", "<?php\nuse Acme\\Services\\UserService;\n"),
    existing_test="tests/UserTest.php",
    grow="src/Support/Helper.php",
    # `Acme\Models\User` now autoloads from legacy/.
    resolver_config=("composer.json", '{"autoload": {"psr-4": {"Acme\\\\": "legacy/"}}}\n'),
)

LANGS: dict[str, Lang] = {
    "python": PYTHON,
    "typescript": TYPESCRIPT,
    "go": GO,
    "csharp": CSHARP,
    "php": PHP,
}


def _write(root: Path, rel: str, content: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _build(root: Path, lang: Lang) -> None:
    for rel, content in lang.files.items():
        _write(root, rel, content)


Step = Callable[[Path, Lang], None]


def _body_edit(root: Path, lang: Lang) -> None:
    _write(root, *lang.body_edit)


def _add_import(root: Path, lang: Lang) -> None:
    _write(root, *lang.add_import)


def _remove_import(root: Path, lang: Lang) -> None:
    _write(root, *lang.remove_import)


def _add_missing_file(root: Path, lang: Lang) -> None:
    _write(root, *lang.missing_file)


def _delete_file(root: Path, lang: Lang) -> None:
    (root / lang.delete).unlink()


def _rename_file(root: Path, lang: Lang) -> None:
    old, new = lang.rename
    (root / old).rename(root / new)


def _break_syntax(root: Path, lang: Lang) -> None:
    _write(root, *lang.syntax_error)


def _fix_syntax(root: Path, lang: Lang) -> None:
    rel = lang.syntax_error[0]
    _write(root, rel, lang.files[rel])


def _ignore_extra(root: Path, lang: Lang) -> None:
    _write(root, "archmap.toml", '[analysis]\nignore_dirs = ["extra"]\n')


def _add_test_file(root: Path, lang: Lang) -> None:
    _write(root, *lang.test_file)


def _remove_test_file(root: Path, lang: Lang) -> None:
    (root / lang.existing_test).unlink()


def _make_undecodable(root: Path, lang: Lang) -> None:
    (root / lang.grow).write_bytes(b"\xff\xfe\xfa not utf-8 \x80\x81\n")


def _small_size_limit(root: Path, lang: Lang) -> None:
    _write(root, "archmap.toml", "[analysis]\nmax_file_size_bytes = 400\n")


def _grow_past_limit(root: Path, lang: Lang) -> None:
    rel = lang.grow
    comment = "#" if rel.endswith(".py") else "//"
    padding = "".join(f"{comment} padding line {n:04d}\n" for n in range(60))
    _write(root, rel, lang.files[rel] + padding)


def _edit_resolver_config(root: Path, lang: Lang) -> None:
    assert lang.resolver_config is not None
    _write(root, *lang.resolver_config)


# Each mutation: steps applied before the warm run, then the checked steps.
MUTATIONS: dict[str, tuple[list[Step], list[Step]]] = {
    "body_edit": ([], [_body_edit]),
    "add_import": ([], [_add_import]),
    "remove_import": ([], [_remove_import]),
    "add_file_resolving_old_import": ([], [_add_missing_file]),
    "delete_file": ([], [_delete_file]),
    "rename_file": ([], [_rename_file]),
    "syntax_error": ([], [_break_syntax, _fix_syntax]),
    "edit_archmap_toml": ([], [_ignore_extra]),
    "add_test_file": ([], [_add_test_file]),
    "remove_test_file": ([], [_remove_test_file]),
    "make_undecodable": ([], [_make_undecodable]),
    "make_oversized": ([_small_size_limit], [_grow_past_limit]),
    "edit_resolver_config": ([], [_edit_resolver_config]),
}

CASES = [
    pytest.param(lang_name, mutation, id=f"{lang_name}-{mutation}")
    for lang_name, lang in LANGS.items()
    for mutation in MUTATIONS
    if mutation != "edit_resolver_config" or lang.resolver_config is not None
]


@pytest.mark.parametrize(("lang_name", "mutation"), CASES)
def test_incremental_equals_full(tmp_path: Path, lang_name: str, mutation: str) -> None:
    lang = LANGS[lang_name]
    root = tmp_path / "proj"
    _build(root, lang)
    prepare, steps = MUTATIONS[mutation]
    for step in prepare:
        step(root, lang)
    before = _assert_incremental_equals_full(root)  # warm: index and report stored
    for step in steps:
        step(root, lang)
        after = _assert_incremental_equals_full(root)
    # The mutation really changed the report, so the check had teeth. A body
    # edit changes no edge (C# aside: see the test below) and a fixed syntax
    # error restores the original report.
    if mutation not in {"body_edit", "syntax_error"}:
        assert _normalized(after) != _normalized(before)


def _edges(report: dict[str, Any]) -> set[tuple[str, str]]:
    return {(edge["source"], edge["target"]) for edge in report["edges"]}


def test_csharp_body_edit_changes_edges_like_full(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    _build(root, CSHARP)
    analyze_project(root)
    _body_edit(root, CSHARP)

    incremental = analyze_project(root)
    full = analyze_project(root, use_cache=False)
    # Only the body changed (the `using` did not), yet the edge moved.
    assert ("Shop/App/Checkout.cs", "Shop/Domain/Refund.cs") in _edges(incremental)
    assert ("Shop/App/Checkout.cs", "Shop/Domain/Sale.cs") not in _edges(incremental)
    assert _edges(incremental) == _edges(full)
    assert _normalized(incremental) == _normalized(full)


def test_undecodable_cached_file_drops_out_like_full(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    _build(root, PYTHON)
    analyze_project(root)
    _make_undecodable(root, PYTHON)

    report = _assert_incremental_equals_full(root)
    assert "pkg/util.py" not in {node["id"] for node in report["nodes"]}


def test_oversized_cached_file_drops_out_like_full(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    _build(root, PYTHON)
    _small_size_limit(root, PYTHON)
    analyze_project(root)
    _grow_past_limit(root, PYTHON)

    report = _assert_incremental_equals_full(root)
    assert "pkg/util.py" not in {node["id"] for node in report["nodes"]}


def test_moved_project_reports_new_root_and_reuses_entries(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    _build(root, PYTHON)
    analyze_project(root)
    moved = tmp_path / "moved"
    shutil.move(str(root), str(moved))
    # Fresh mtimes: the stat fast path misses, the content hashes still hit.
    for path in moved.rglob("*.py"):
        os.utime(path, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns + 5_000_000_000))

    report = analyze_project(moved)
    assert report["projectRoot"] == str(moved.resolve())
    assert report["metrics"]["analysisQuality"]["incremental"]["filesParsed"] == 0
    assert _normalized(report) == _normalized(analyze_project(moved, use_cache=False))
