"""The jump-based ``strip_comments`` must return exactly what the old
character-by-character scanner returned, for every option set its callers use."""

from __future__ import annotations

import random
from collections.abc import Sequence
from pathlib import Path

import pytest

from archmap.core.parser._text import strip_comments


def _reference(
    source: str,
    *,
    line_comments: Sequence[str] = ("//",),
    block_comments: Sequence[tuple[str, str]] = (("/*", "*/"),),
    string_delims: Sequence[str] = ('"', "'"),
) -> str:
    """The 1.8.0 implementation, verbatim in behaviour."""
    out: list[str] = []
    i = 0
    n = len(source)
    active: str | None = None
    while i < n:
        ch = source[i]
        if active is not None:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(source[i + 1])
                i += 2
                continue
            if ch == active:
                active = None
            i += 1
            continue
        if ch in string_delims:
            active = ch
            out.append(ch)
            i += 1
            continue
        matched = False
        for opener, closer in block_comments:
            if source.startswith(opener, i):
                end = source.find(closer, i + len(opener))
                end = n if end == -1 else end + len(closer)
                for j in range(i, end):
                    out.append("\n" if source[j] == "\n" else " ")
                i = end
                matched = True
                break
        if matched:
            continue
        for marker in line_comments:
            if source.startswith(marker, i):
                while i < n and source[i] != "\n":
                    out.append(" ")
                    i += 1
                matched = True
                break
        if matched:
            continue
        out.append(ch)
        i += 1
    return "".join(out)


# Every option set used by a caller in src/ (parsers, audit code rules, taint).
OPTION_SETS = [
    {},
    {"line_comments": ("#",), "block_comments": ()},
    {"line_comments": ("//", "#")},
    {"string_delims": ('"', "'", "`")},
    {"line_comments": ("//",)},
    {"line_comments": ("//", "#"), "block_comments": (("/*", "*/"),)},
    {"string_delims": ('"',)},
]
ALPHABET = list("ab/\\*#\"'`\n x") + ["//", "/*", "*/", "\\\"", "\\'"]


@pytest.mark.parametrize("options", OPTION_SETS)
def test_random_sources_match_the_reference(options: dict) -> None:
    rng = random.Random(1234)
    for _ in range(3000):
        source = "".join(rng.choice(ALPHABET) for _ in range(rng.randint(0, 40)))
        assert strip_comments(source, **options) == _reference(source, **options), source


@pytest.mark.parametrize("options", OPTION_SETS)
def test_real_sources_match_the_reference(options: dict) -> None:
    root = Path(__file__).resolve().parents[1] / "src"
    for path in sorted(root.rglob("*.py"))[:80] + sorted(root.rglob("*.js"))[:10]:
        source = path.read_text(encoding="utf-8", errors="replace")
        assert strip_comments(source, **options) == _reference(source, **options), path
