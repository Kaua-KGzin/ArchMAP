"""Shared text-preprocessing helpers for the regex parser fallbacks.

The regex fallbacks (used when the optional tree-sitter extra is not installed)
historically matched import-like text inside comments, which produced false
dependencies. ``strip_comments`` removes comments while staying inside string
literals, so genuine specifiers embedded in strings (``require("x")``,
``#include "x"``) are preserved. Newlines are kept intact so that
``re.MULTILINE`` anchors keep working on the cleaned source.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from functools import lru_cache

_NOT_NEWLINE = re.compile(r"[^\n]")


@lru_cache(maxsize=64)
def _token_pattern(tokens: tuple[str, ...]) -> re.Pattern[str]:
    return re.compile("|".join(re.escape(t) for t in sorted(tokens, key=len, reverse=True)))


@lru_cache(maxsize=64)
def _string_end_pattern(delim: str) -> re.Pattern[str]:
    return re.compile("[\\\\" + re.escape(delim) + "]")


def strip_comments(
    source: str,
    *,
    line_comments: Sequence[str] = ("//",),
    block_comments: Sequence[tuple[str, str]] = (("/*", "*/"),),
    string_delims: Sequence[str] = ('"', "'"),
) -> str:
    """Return ``source`` with comments blanked out (replaced by spaces).

    Comment characters are replaced with spaces rather than removed so that
    byte offsets and, more importantly, line counts are preserved. The scanner
    is string-aware: ``//`` inside ``"http://..."`` is not treated as a comment.

    It jumps from one token (a quote, a comment opener) to the next and copies
    the text in between as one slice; walking it one character at a time was
    the single largest cost of ``archmap audit`` (7 M ``startswith`` calls on a
    300-file repository). The output is identical (see the equivalence test).
    """
    delims = tuple(d for d in string_delims if len(d) == 1)  # only these can ever match
    tokens = tuple(
        dict.fromkeys([*delims, *(opener for opener, _ in block_comments), *line_comments])
    )
    if not tokens:
        return source
    pattern = _token_pattern(tokens)
    out: list[str] = []
    i = 0
    n = len(source)

    while i < n:
        found = pattern.search(source, i)
        if found is None:
            out.append(source[i:])
            break
        start = found.start()
        if start > i:
            out.append(source[i:start])
        i = start
        ch = source[i]

        # Same precedence as a character-by-character scan: string, block, line.
        if ch in delims:
            end_pattern = _string_end_pattern(ch)
            j = i + 1
            while True:
                hit = end_pattern.search(source, j)
                if hit is None:
                    out.append(source[i:])
                    return "".join(out)
                k = hit.start()
                if source[k] == "\\":
                    j = k + 2 if k + 1 < n else k + 1
                    if j > n:
                        j = n
                    if j >= n:
                        out.append(source[i:])
                        return "".join(out)
                    continue
                out.append(source[i : k + 1])
                i = k + 1
                break
            continue

        matched = False
        for opener, closer in block_comments:
            if source.startswith(opener, i):
                end = source.find(closer, i + len(opener))
                end = n if end == -1 else end + len(closer)
                out.append(_NOT_NEWLINE.sub(" ", source[i:end]))
                i = end
                matched = True
                break
        if matched:
            continue

        for marker in line_comments:
            if source.startswith(marker, i):
                end = source.find("\n", i)
                end = n if end == -1 else end
                out.append(" " * (end - i))
                i = end
                matched = True
                break
        if matched:
            continue

        # A token position none of the rules claimed (cannot happen with the
        # tokens above, kept for parity with the character scan).
        out.append(ch)
        i += 1

    return "".join(out)
