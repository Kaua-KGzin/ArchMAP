"""Tests for task-scoped context retrieval (archmap.core.context.relevance)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from archmap import analyze_project
from archmap.cli.main import main
from archmap.core.context.relevance import rank_relevant_files, tokenize


def test_tokenize_splits_identifiers_and_stems() -> None:
    tokens = tokenize("parseHTTPResponse retries user_accounts the")
    assert "parsehttpresponse" in tokens
    assert {"parse", "http", "response", "retry", "user", "account"} <= set(tokens)
    assert "the" not in tokens


@pytest.fixture()
def report(tmp_path: Path) -> dict:
    (tmp_path / "auth").mkdir()
    (tmp_path / "auth" / "__init__.py").write_text("")
    (tmp_path / "auth" / "tokens.py").write_text(
        "from auth import crypto\n\ndef refresh_token(session):\n    return crypto.sign(session)\n"
    )
    (tmp_path / "auth" / "crypto.py").write_text("def sign(value):\n    return value\n")
    (tmp_path / "billing.py").write_text("def invoice_total(items):\n    return sum(items)\n")
    return dict(analyze_project(tmp_path, use_cache=False))


def test_rank_prefers_matches_and_adds_neighbors(report: dict) -> None:
    result = rank_relevant_files(report, "refresh token expiry")
    files = {item["file"]: item for item in result["files"]}
    assert result["files"][0]["file"] == "auth/tokens.py"
    assert files["auth/tokens.py"]["role"] == "match"
    assert files["auth/crypto.py"]["role"] == "neighbor"
    assert "imported by auth/tokens.py" in files["auth/crypto.py"]["reasons"]
    assert "billing.py" not in files
    assert files["auth/tokens.py"]["snippets"][0] == {
        "line": 3,
        "text": "def refresh_token(session):",
    }


def test_budget_is_respected(report: dict) -> None:
    result = rank_relevant_files(report, "refresh token sign crypto", budget_tokens=1)
    # The best file is always returned even when it alone exceeds the budget.
    assert len(result["files"]) == 1


def test_empty_query(report: dict) -> None:
    result = rank_relevant_files(report, "the and of")
    assert result["files"] == []
    assert "no searchable terms" in result["note"]


def test_context_cli(report: dict, capsys: pytest.CaptureFixture[str]) -> None:
    root = report["projectRoot"]
    assert main(["context", "invoice total", root, "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["files"][0]["file"] == "billing.py"
    assert main(["context", "invoice total", root]) == 0
    assert "billing.py" in capsys.readouterr().out


def _write(root: Path, files: dict[str, str]) -> dict:
    for rel, body in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    return dict(analyze_project(root, use_cache=False))


def _filler(count: int) -> dict[str, str]:
    """Unrelated modules, so term rarity (IDF) behaves as in a real project."""
    files = {"misc/__init__.py": ""}
    for i in range(count):
        talk = "# how to change the defaults\n" if i % 3 == 0 else ""
        files[f"misc/module_{i}.py"] = f"{talk}def helper_{i}(value):\n    return value + {i}\n"
    return files


def _position(result: dict, file_id: str) -> int | None:
    names = [item["file"] for item in result["files"]]
    return names.index(file_id) + 1 if file_id in names else None


def _body(length: int, **counts: int) -> str:
    """A comment-only module with ``counts`` of each word, padded to ``length`` tokens."""
    words = [word for word, n in counts.items() for _ in range(n)]
    words += [f"pad{i}x" for i in range(max(0, length - len(words)))]
    return "".join(f"# {word}\n" for word in words)


def test_file_name_match_beats_body_repetition(tmp_path: Path) -> None:
    """A file named after the task outranks a long file that names its words in passing.

    Term counts and sizes are the ones measured on a real C#/TS project where
    1.8.0 ranked ``TcpPrinterLink.cs`` 12th, behind ``frontend/src/types/index.ts``.
    """
    files = {"hardware/__init__.py": "", "misc/__init__.py": ""}
    for i in range(60):  # unrelated modules; a quarter say "how to change"
        talk = {"change": 1, "how": 1} if i % 4 == 0 else {}
        files[f"misc/module_{i}.py"] = _body(300, **talk)
    files["hardware/TcpPrinterLink.py"] = _body(340, tcp=3, printer=4, print=1)
    files["hardware/device_service.py"] = _body(
        2800, change=4, how=1, receipt=9, print=26, tcp=2, printer=70
    )
    files["types.py"] = _body(1340, change=1, how=2, receipt=1, print=4, tcp=1, printer=8)
    report = _write(tmp_path, files)
    task = "change how receipts are printed on the TCP printer"
    result = rank_relevant_files(report, task, budget_tokens=100_000)
    named = _position(result, "hardware/TcpPrinterLink.py")
    passing = _position(result, "types.py")
    # The printing service that really uses these words may lead; a long file
    # that names them in passing must not outrank the file named after them.
    assert named is not None and named <= 2
    assert passing is None or named < passing
    # And it fits in the default budget, which the 1.8.0 ranking missed.
    assert _position(rank_relevant_files(report, task), "hardware/TcpPrinterLink.py")


@pytest.mark.parametrize("target", ["domain/SaleReturn.py", "domain/sale_return.py"])
def test_adjacent_task_words_match_compound_identifiers(tmp_path: Path, target: str) -> None:
    """'sale return' finds SaleReturn / sale_return, not every file that says 'sale'."""
    sale = "class Sale:\n    def total(self, sale):\n        return sale.items  # sale total\n"
    report = _write(
        tmp_path,
        {
            **_filler(40),
            "domain/__init__.py": "",
            target: "class Refund:\n    reason: str = ''\n",
            "domain/sale.py": sale * 15,
            "domain/sale_item.py": sale * 5,
            "domain/payment.py": "# sale payment\n" * 5,
        },
    )
    task = "add a field to the sale return flow"
    result = rank_relevant_files(report, task, budget_tokens=100_000)
    assert _position(result, target) == 1


def test_code_keywords_in_the_task_still_count(tmp_path: Path) -> None:
    """'return' is noise in code but a real word in a task ("sale return")."""
    assert (
        "return"
        in rank_relevant_files(_write(tmp_path, {"a.py": "x = 1\n"}), "sale return flow")[
            "queryTerms"
        ]
    )


def test_neighbor_share_does_not_inflate_matched_hubs(tmp_path: Path) -> None:
    """A widely imported file that barely matches must not ride its importers' scores.

    The neighbor share exists to surface files that do not mention the task;
    adding it to files that already match turned it into a connectedness bonus
    that kept hubs (a shared types module, an interface) above the file named
    after the task.
    """
    files = {"shared/__init__.py": "", "devices/__init__.py": "", "ui/__init__.py": ""}
    files["shared/types.py"] = _body(600, printer=1)
    for i in range(20):  # a frontend types module has dozens of importers
        files[f"ui/panel_{i}.py"] = "from shared import types\n" + _body(200, printer=3)
    files["devices/tcp_printer.py"] = _body(200, tcp=2, printer=2)
    for i in range(30):  # "tcp" is not rare in a project that talks to devices
        files[f"misc/module_{i}.py"] = _body(200, tcp=1) if i % 3 == 0 else _body(200)
    result = rank_relevant_files(
        _write(tmp_path, files), "tcp printer", budget_tokens=10**6, max_files=60
    )
    assert _position(result, "devices/tcp_printer.py") == 1
    hub = _position(result, "shared/types.py")
    assert hub is None or hub > 2  # below the relevance floor is fine too


def test_budget_is_not_padded_with_barely_relevant_files(tmp_path: Path) -> None:
    """Leftover budget stays unused rather than filled with near-zero scores.

    Field test: answers ended with files scoring 2-13 % of the best one (mostly
    ``__init__.py`` neighbors of a weak match) just because they were small.
    """
    files = {"pkg/__init__.py": "", "other/__init__.py": ""}
    files["pkg/fingerprint.py"] = _body(300, fingerprint=12, resolver=6, cache=4)
    files["other/notes.py"] = _body(300, cache=1)  # one passing mention
    for i in range(6):
        files[f"other/helper_{i}.py"] = "from other import notes\n" + _body(40)
    for i in range(30):
        files[f"misc/module_{i}.py"] = _body(200)
    result = rank_relevant_files(
        _write(tmp_path, files), "cache fingerprint for resolver inputs", budget_tokens=100_000
    )
    best = result["files"][0]
    assert best["file"] == "pkg/fingerprint.py"
    floor = best["score"] * 0.15
    assert all(item["score"] >= floor for item in result["files"] if item["role"] == "neighbor")
    # A weak match of its own still counts: it mentions the task.
    assert _position(result, "other/notes.py") is not None


def test_file_over_the_budget_comes_as_an_excerpt_and_others_still_fit(tmp_path: Path) -> None:
    """A best file bigger than the whole budget used to be the only answer.

    Field test: an 8,000-token budget returned a single 10,500-token file and
    not the second most relevant one. Now the big file contributes the line
    ranges around its matches, counted at their own size, and the rest still fits.
    """
    big = "".join(f"# filler line {i} with nothing relevant\n" for i in range(3000))
    big += "def impact_graph(graph):\n    return graph  # impact analysis entry\n"
    big += "".join(f"# more filler {i}\n" for i in range(500))
    files = {
        "pkg/__init__.py": "",
        "pkg/server.py": big,
        "pkg/impact_analyzer.py": "def impact_analysis(graph):\n    return slow(graph)\n",
    }
    for i in range(20):
        files[f"misc/module_{i}.py"] = _body(100)
    result = rank_relevant_files(
        _write(tmp_path, files), "impact analysis is slow", budget_tokens=2000
    )
    by_file = {item["file"]: item for item in result["files"]}
    assert "pkg/impact_analyzer.py" in by_file
    server = by_file["pkg/server.py"]
    assert server["excerpt"], "the oversized file is given as line ranges"
    assert server["estimatedTokens"] < server["fileTokens"]
    first = server["excerpt"][0]
    assert first["start"] <= 3001 <= first["end"]  # the matching line is inside
    assert result["usedTokens"] <= 2000


def test_a_hub_imported_by_many_weak_matches_stays_below_them(tmp_path: Path) -> None:
    """A neighbor never outranks the matches that bring it in.

    Field test on a 4,410-file project with a vendored C library: a library
    header came first with a score 6.5x the best match, because the neighbor
    shares of the ~1,100 files that import it (many mention "stream") were
    summed; the project's own matching module was not in the answer at all.
    """
    files = _filler(400)
    files.update({"lib/__init__.py": "", "codec/__init__.py": "", "vision/__init__.py": ""})
    files["lib/mem.py"] = _body(400)
    for i in range(40):
        files[f"codec/c{i}.py"] = "from lib import mem\n" + _body(120, stream=2)
    files["vision/landmarks.py"] = _body(150, face=4, camera=2, landmark=3)
    result = rank_relevant_files(
        _write(tmp_path, files), "add face recognition to the camera stream"
    )

    assert _position(result, "vision/landmarks.py") == 1
    hub = _position(result, "lib/mem.py")
    best_match = max(item["score"] for item in result["files"] if item["role"] == "match")
    assert hub is None or result["files"][hub - 1]["score"] <= best_match * 0.35


def test_files_without_any_task_term_are_not_tokenized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only files whose text contains a task term are tokenized.

    Tokenizing every file was the whole cost on big repositories: 12.9 s per
    ``archmap context`` call on a 4,410-file project whose analysis took 1.3 s.
    """
    from archmap.core.context import relevance

    files = _filler(30)
    files["svc/sale_return.py"] = "def handle_sale_return(sales):\n    return sales\n"
    files["svc/retries.py"] = "# Retries a failed call.\n"
    report = _write(tmp_path, files)
    seen: list[str] = []
    real = relevance.tokenize

    def counting(text: str, *args: object) -> list[str]:
        seen.append(text)
        return real(text, *args)

    monkeypatch.setattr(relevance, "tokenize", counting)
    result = relevance.rank_relevant_files(report, "sale return retry")

    # Compounds across "_" and the "ies" stem still match.
    assert {item["file"] for item in result["files"] if item["role"] == "match"} == {
        "svc/sale_return.py",
        "svc/retries.py",
    }
    assert not any("def helper_" in text for text in seen)


@pytest.mark.parametrize(
    "text",
    [
        "def handle_sale_return(SaleReturns):\n    retries = SALE_RETURN\n",
        "# İstanbul sale_return\nclass SaleReturnService: pass\n",  # lower() changes length
        "x9sale returnsale salereturn _sale_ ",
    ],
)
def test_term_counts_match_full_tokenizing(text: str) -> None:
    from collections import Counter

    from archmap.core.context import relevance

    terms = relevance._query_terms("sale return retry")
    wanted = set(terms)
    expected = Counter(t for t in relevance.tokenize(text) if t in wanted)
    assert relevance._term_counts(text, relevance._probes(terms), wanted) == expected
