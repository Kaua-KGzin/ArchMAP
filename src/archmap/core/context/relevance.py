"""Task-scoped context retrieval: which files an agent should read for a task.

Given a free-text task ("fix the retry logic in the payment webhook"), rank
the project's files with BM25 over identifier-aware body tokens, plus a
separate bonus for task terms found in the file's path: a file named after the
task is strong evidence that body repetition must not drown. Adjacent task
words also match as one identifier ("sale return" → ``SaleReturn``). Part of
each hit's score then spreads to direct imports and dependents in the
dependency graph that did not match themselves — the files an agent would
otherwise discover one ``Read`` at a time. The result is trimmed to a
token budget and each file comes with the reasons it was picked and its best
matching lines, so the agent can often skip reading it entirely.

Pure Python and deterministic: no embeddings, no network, no SQLite FTS5
(not compiled into every Python build, e.g. some Termux packages).
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

MAX_FILE_BYTES = 512 * 1024
PATH_WEIGHT = 1.0
NEIGHBOR_SHARE = 0.35
RELEVANCE_FLOOR = 0.15  # of the best score; neighbors below it are not packed
BYTES_PER_TOKEN = 4
_K1 = 1.5
_B = 0.75

_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
_CAMEL = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")
_STOPWORDS = {
    "the",
    "and",
    "for",
    "with",
    "that",
    "this",
    "from",
    "into",
    "when",
    "then",
    "else",
    "not",
    "are",
    "was",
    "but",
    "all",
    "any",
    "can",
    "has",
    "have",
    "will",
    "should",
    "fix",
    "add",
    "use",
    "make",
    "need",
    "want",
    "please",
    "there",
    "where",
    "which",
    "self",
    "return",
    "import",
    "def",
    "class",
    "const",
    "let",
    "var",
    "function",
    "true",
    "false",
    "none",
    "null",
    "new",
    "public",
    "private",
    "static",
    "void",
    "int",
    "str",
}
# Language keywords are noise in code but ordinary words in a task ("sale return",
# "new customer"), so the task text and file paths keep them.
_CODE_KEYWORDS = {
    "self",
    "return",
    "import",
    "def",
    "class",
    "const",
    "let",
    "var",
    "function",
    "true",
    "false",
    "none",
    "null",
    "new",
    "public",
    "private",
    "static",
    "void",
    "int",
    "str",
}
_QUERY_STOPWORDS = _STOPWORDS - _CODE_KEYWORDS


def tokenize(text: str, stopwords: frozenset[str] | set[str] = _STOPWORDS) -> list[str]:
    """Split identifiers on camelCase/snake_case and lowercase them.

    ``parseHTTPResponse`` → parse, http, response, parsehttpresponse — the
    whole identifier is kept too (``user_accounts`` → useraccounts), so
    exact-name queries still win.
    """
    tokens: list[str] = []
    for word in _WORD.findall(text):
        parts = [p.lower() for p in _CAMEL.findall(word)]
        # Not stemmed: "SaleReturns" collections would otherwise match every
        # "SaleReturn" mention and drown the file that defines it.
        compound = "".join(parts)
        if len(parts) > 1 and len(compound) >= 3 and compound not in stopwords:
            tokens.append(compound)
        for part in parts:
            if len(part) >= 3 and part not in stopwords:
                tokens.append(_stem(part))
    return tokens


def _query_terms(task: str) -> list[str]:
    """Task terms, plus each pair of adjacent words joined into one identifier.

    "sale return" also searches ``salereturn``, which ``SaleReturn`` and
    ``sale_return`` both tokenize to.
    """
    terms = tokenize(task, _QUERY_STOPWORDS)
    words = [w.lower() for w in _WORD.findall(task) if "_" not in w]

    def usable(word: str) -> bool:
        return len(word) >= 3 and word not in _QUERY_STOPWORDS

    pairs = zip(words, words[1:], strict=False)
    terms += [a + b for a, b in pairs if usable(a) and usable(b)]
    return list(dict.fromkeys(terms))


def _probes(query_terms: list[str]) -> tuple[str, ...]:
    """Lowercase substrings at least one of which a matching text must contain.

    A token is a lowercased identifier part, the whole identifier without
    ``_`` (``sale_return`` -> ``salereturn``), or a part stemmed by
    :func:`_stem`, which only drops a suffix except ``ies`` -> ``y``. So the
    term itself, or for a ``y`` stem the term without it, is in the text once
    lowercased with ``_`` removed. Terms the body tokenizer drops (``return``,
    ``new``: code keywords) can only match a path, so they are not probed.
    """
    probes = {
        term[:-1] if term.endswith("y") and len(term) > 3 else term
        for term in query_terms
        if term not in _STOPWORDS
    }
    return tuple(sorted(probes))


def _is_word_char(char: str) -> bool:
    return char.isascii() and (char.isalnum() or char == "_")


def _term_counts(text: str, probes: tuple[str, ...], wanted: set[str]) -> Counter[str]:
    """How often each ``wanted`` term is a token of ``text``.

    Only the identifiers that contain a probe are tokenized; any other cannot
    yield a wanted token. Probes are found with ``str.find`` on the lowercased
    text (16x faster than a regex over a 70 MB repository). The one case this
    misses: a compound term written with ``_`` (``new_class``) whose parts are
    all code keywords, so none of them is a probe of its own.
    """
    lowered = text.lower()
    if len(lowered) != len(text):  # a few non-ASCII letters change length
        return Counter(t for t in tokenize(text) if t in wanted)
    starts = sorted(index for probe in probes for index in _find_all(lowered, probe))
    counts: Counter[str] = Counter()
    end_of_last = -1
    size = len(text)
    for start in starts:
        if start < end_of_last:
            continue
        end = start
        while start > 0 and _is_word_char(text[start - 1]):
            start -= 1
        while end < size and _is_word_char(text[end]):
            end += 1
        end_of_last = end
        counts.update(token for token in tokenize(text[start:end]) if token in wanted)
    return counts


def _find_all(text: str, needle: str) -> list[int]:
    found = []
    index = text.find(needle)
    while index != -1:
        found.append(index)
        index = text.find(needle, index + 1)
    return found


def _may_match(text: str, probes: tuple[str, ...]) -> bool:
    squashed = text.lower().replace("_", "")
    return any(probe in squashed for probe in probes)


def _path_terms(file_id: str) -> set[str]:
    return set(tokenize(file_id.replace("/", " ").replace(".", " "), _QUERY_STOPWORDS))


def _stem(token: str) -> str:
    """Tiny suffix stripper so 'retries'/'retrying'/'retry' meet."""
    for suffix in ("ies", "ing", "ed", "es", "s"):
        if token.endswith(suffix) and len(token) - len(suffix) >= 3:
            stem = token[: -len(suffix)]
            return stem + "y" if suffix == "ies" else stem
    return token


def _read(root: Path, file_id: str) -> str:
    try:
        with (root / file_id).open("rb") as handle:
            raw = handle.read(MAX_FILE_BYTES)
    except OSError:
        return ""
    return raw.decode("utf-8", errors="replace")


def rank_relevant_files(
    report: dict[str, Any],
    task: str,
    *,
    budget_tokens: int = 8000,
    max_files: int = 15,
    snippets_per_file: int = 3,
) -> dict[str, Any]:
    """Rank files for ``task`` and pack them into ``budget_tokens``."""
    root = Path(report["projectRoot"])
    file_nodes = {n["id"]: n for n in report.get("nodes", []) if n.get("type") == "file"}
    query_terms = _query_terms(task)
    if not query_terms:
        return {
            "task": task,
            "queryTerms": [],
            "files": [],
            "budgetTokens": budget_tokens,
            "usedTokens": 0,
            "note": "The task text has no searchable terms; describe it with code identifiers.",
        }

    # Only a file whose text contains a task term can match, so only those are
    # tokenized; tokenizing every file was the whole cost on big repositories.
    # Document length for BM25 is counted in bytes, which needs no tokenizing.
    probes = _probes(query_terms)
    wanted = set(query_terms)
    documents: dict[str, Counter[str]] = {}
    lengths: dict[str, int] = {}
    path_terms: dict[str, set[str]] = {}
    texts: dict[str, str] = {}
    for file_id in file_nodes:
        body = _read(root, file_id)
        texts[file_id] = body
        lengths[file_id] = len(body) or 1
        documents[file_id] = _term_counts(body, probes, wanted)
        path_terms[file_id] = _path_terms(file_id)

    total_docs = len(documents) or 1
    avg_len = sum(lengths.values()) / total_docs or 1.0
    doc_freq = {
        t: sum(1 for f, d in documents.items() if t in d or t in path_terms[f]) for t in query_terms
    }

    lexical: dict[str, float] = {}
    matched: dict[str, list[str]] = {}
    for file_id, terms in documents.items():
        length = lengths[file_id]
        score = 0.0
        hits: list[str] = []
        in_path = path_terms[file_id]
        for term in query_terms:
            tf = terms.get(term, 0)
            if not tf and term not in in_path:
                continue
            idf = math.log(1 + (total_docs - doc_freq[term] + 0.5) / (doc_freq[term] + 0.5))
            if tf:
                score += idf * tf * (_K1 + 1) / (tf + _K1 * (1 - _B + _B * length / avg_len))
            if term in in_path:
                score += idf * PATH_WEIGHT
            hits.append(term)
        if score > 0:
            lexical[file_id] = score
            matched[file_id] = hits

    outgoing: dict[str, set[str]] = defaultdict(set)
    incoming: dict[str, set[str]] = defaultdict(set)
    for edge in report.get("edges", []):
        source, target = edge["source"], edge["target"]
        if source in file_nodes and target in file_nodes:
            outgoing[source].add(target)
            incoming[target].add(source)

    scores: dict[str, float] = dict(lexical)
    via: dict[str, list[str]] = defaultdict(list)
    # A neighbor never outranks the matches that bring it in: the summed shares
    # are capped at the share of its best matching neighbor. Uncapped, a header
    # imported by ~1,100 files that mention "stream" scored 6.5x the best match.
    cap: dict[str, float] = {}
    for file_id, score in lexical.items():
        neighbors = outgoing[file_id] | incoming[file_id]
        if not neighbors:
            continue
        share = score * NEIGHBOR_SHARE / math.sqrt(len(neighbors))
        for neighbor in neighbors:
            # Only non-matching files get the share: added to a match it is a
            # connectedness bonus that floats hubs above the file named after the task.
            if neighbor not in lexical:
                scores[neighbor] = scores.get(neighbor, 0.0) + share
                cap[neighbor] = max(cap.get(neighbor, 0.0), score * NEIGHBOR_SHARE)
            relation = "imported by" if neighbor in outgoing[file_id] else "imports"
            via[neighbor].append(f"{relation} {file_id}")
    for neighbor, limit in cap.items():
        scores[neighbor] = min(scores[neighbor], limit)

    risk = {
        item["file"]: item.get("riskScore", 0)
        for item in report.get("risks", {}).get("top_risk_files", [])
    }
    ranked = sorted(scores, key=lambda f: (-scores[f], -risk.get(f, 0), f))

    picked: list[dict[str, Any]] = []
    used = 0
    # The budget is a cap, not a target. A neighbor (no match of its own) far
    # below the best file is padding: measured, every pick under 15 % of the best
    # was such a neighbor, mostly an ``__init__.py``. Weak matches still count.
    floor = scores[ranked[0]] * RELEVANCE_FLOOR if ranked else 0.0
    for file_id in ranked:
        if len(picked) >= max_files:
            break
        if file_id not in lexical and scores[file_id] < floor:
            continue
        text = texts.get(file_id, "")
        file_tokens = max(1, len(text) // BYTES_PER_TOKEN)
        tokens = file_tokens
        excerpt: list[dict[str, int]] | None = None
        if used + tokens > budget_tokens:
            # Too big to send whole: a matching file still contributes the lines
            # around its matches, counted at their own size. Sending it whole used
            # to make one oversized file the entire answer.
            if file_id in lexical:
                excerpt, tokens = _excerpt(text, query_terms)
            if not excerpt or (used + tokens > budget_tokens and picked):
                if picked:
                    continue
                excerpt, tokens = (excerpt, tokens) if excerpt else (None, file_tokens)
        used += tokens
        node = file_nodes[file_id]
        reasons = []
        if file_id in matched:
            reasons.append("matches " + ", ".join(matched[file_id]))
        reasons.extend(sorted(set(via.get(file_id, [])))[:3])
        picked.append(
            {
                "file": file_id,
                "score": round(scores[file_id], 3),
                "role": "match" if file_id in lexical else "neighbor",
                "estimatedTokens": tokens,
                "fileTokens": file_tokens,
                "excerpt": excerpt,
                "reasons": reasons,
                "dependents": int(node.get("incoming", 0)),
                "imports": int(node.get("outgoing", 0)),
                "riskScore": risk.get(file_id),
                "snippets": _snippets(texts.get(file_id, ""), query_terms, snippets_per_file),
            }
        )

    return {
        "task": task,
        "queryTerms": query_terms,
        "budgetTokens": budget_tokens,
        "usedTokens": used,
        "candidates": len(scores),
        "files": picked,
        "note": (
            "Read files in order; 'neighbor' files did not match the task text but import "
            "or are imported by a match. Snippets show the best matching lines (1-based)."
        ),
    }


def _snippets(text: str, query_terms: list[str], limit: int) -> list[dict[str, Any]]:
    if not text or limit <= 0:
        return []
    wanted = set(query_terms)
    probes = _probes(query_terms)
    scored: list[tuple[int, int, str]] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if not _may_match(line, probes):
            continue
        hits = len(wanted.intersection(tokenize(line)))
        if hits:
            scored.append((hits, number, line.strip()[:160]))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [
        {"line": number, "text": line}
        for _, number, line in sorted(scored[:limit], key=lambda item: item[1])
    ]


EXCERPT_CONTEXT_LINES = 12
EXCERPT_HIT_LINES = 6


def _excerpt(text: str, query_terms: list[str]) -> tuple[list[dict[str, int]], int]:
    """Line ranges (1-based, inclusive) around the best matching lines, and their tokens.

    The ``EXCERPT_HIT_LINES`` lines with the most task terms, each with
    ``EXCERPT_CONTEXT_LINES`` lines either side; overlapping ranges are merged.
    """
    lines = text.splitlines(keepends=True)
    wanted = set(query_terms)
    probes = _probes(query_terms)
    hits = sorted(
        (
            (len(wanted.intersection(tokenize(line))), number)
            for number, line in enumerate(lines, start=1)
            if _may_match(line, probes)
        ),
        key=lambda item: (-item[0], item[1]),
    )
    chosen = sorted(number for count, number in hits[:EXCERPT_HIT_LINES] if count)
    ranges: list[list[int]] = []
    for number in chosen:
        start = max(1, number - EXCERPT_CONTEXT_LINES)
        end = min(len(lines), number + EXCERPT_CONTEXT_LINES)
        if ranges and start <= ranges[-1][1] + 1:
            ranges[-1][1] = max(ranges[-1][1], end)
        else:
            ranges.append([start, end])
    size = sum(len(line) for start, end in ranges for line in lines[start - 1 : end])
    return [{"start": s, "end": e} for s, e in ranges], max(1, size // BYTES_PER_TOKEN)
