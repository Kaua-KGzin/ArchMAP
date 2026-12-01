"""Analyzing a directory that is itself a Python package.

Field test: ``archmap analyze src/archmap`` (ArchMAP's own CI self-check)
turned every ``from archmap.x import y`` into the external package
``pkg:archmap.x``. The graph kept 2 internal edges out of ~320, still reported
a 100% resolution rate, and ``--fail-on-cycles`` could not see a 13-file cycle.
"""

from __future__ import annotations

from pathlib import Path

from archmap.core.parser import parse_project


def _deps(project: Path) -> dict[str, set[str]]:
    parsed = parse_project(project)
    return {f["id"]: {d["id"] for d in f["dependencies"]} for f in parsed["parsedFiles"]}


def _package(tmp_path: Path, files: dict[str, str]) -> Path:
    root = tmp_path / "mypkg"
    for name, body in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    return root


def test_absolute_self_imports_resolve_when_the_root_is_the_package(tmp_path: Path) -> None:
    root = _package(
        tmp_path,
        {
            "__init__.py": "from mypkg.core import run\n",
            "cache.py": "from mypkg import __init__\nimport mypkg.util\n",
            "util.py": "",
            "core/__init__.py": "from mypkg.cache import x\nfrom mypkg.core import engine\n",
            "core/engine.py": "import mypkg\n",
        },
    )

    deps = _deps(root)

    assert "core/__init__.py" in deps["__init__.py"]
    assert "util.py" in deps["cache.py"]
    assert {"cache.py", "core/engine.py"} <= deps["core/__init__.py"]
    assert "__init__.py" in deps["core/engine.py"]
    assert not any(d.startswith("pkg:mypkg") for ds in deps.values() for d in ds)


def test_other_packages_are_not_mistaken_for_the_root(tmp_path: Path) -> None:
    # `requests.utils` must stay external even though the root has a utils.py.
    root = _package(
        tmp_path, {"__init__.py": "", "utils.py": "", "a.py": "import requests.utils\n"}
    )

    deps = _deps(root)

    assert deps["a.py"] == {"pkg:requests.utils"}


def test_a_plain_directory_is_unchanged(tmp_path: Path) -> None:
    # No __init__.py at the root: `mypkg.util` is not this directory's name.
    root = tmp_path / "mypkg"
    root.mkdir()
    (root / "util.py").write_text("", encoding="utf-8")
    (root / "a.py").write_text("import mypkg.util\n", encoding="utf-8")

    deps = _deps(root)

    assert deps["a.py"] == {"pkg:mypkg.util"}
