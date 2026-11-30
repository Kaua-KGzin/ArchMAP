"""Per-file risk for any file, not only the 15 the report keeps in ``top_risk_files``.

Field test: ``archmap risk`` printed "Risk score: 0, Signals: none" for a file in
a confirmed cycle because it looked the file up in the top-15 list only; the PR
report's ``riskScoreDelta`` used the same list, so a file entering it showed its
whole score as the change.
"""

from __future__ import annotations

from pathlib import Path

from archmap import analyze_project
from archmap.cli.commands import _build_file_risk_payload
from archmap.core.analyzer.diff_analyzer import _risk_scores_by_file
from archmap.core.analyzer.risk_analyzer import file_risk_scores


def _project(root: Path) -> dict:
    pkg = root / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    # 20 hubs, each imported by 10 users: they fill the top 15 with high scores.
    for h in range(20):
        (pkg / f"hub{h}.py").write_text("X = 1\n")
        for u in range(10):
            (pkg / f"user{h}_{u}.py").write_text(f"from pkg import hub{h}\n")
    # A quiet two-file cycle: low score, but a cycle all the same.
    (pkg / "ping.py").write_text("from pkg import pong\n")
    (pkg / "pong.py").write_text("from pkg import ping\n")
    return dict(analyze_project(root, use_cache=False))


def test_file_outside_top_list_still_gets_its_score(tmp_path: Path) -> None:
    report = _project(tmp_path)
    top = {item["file"] for item in report["risks"]["top_risk_files"]}
    assert "pkg/ping.py" not in top  # the precondition of the bug

    payload = _build_file_risk_payload(report, tmp_path, "pkg/ping.py")
    assert payload is not None
    assert payload["isCircular"] is True
    assert "circular_dependency" in payload["signals"]
    assert payload["riskScore"] > 0
    assert _risk_scores_by_file(report)["pkg/ping.py"] == payload["riskScore"]


def test_scores_match_the_top_list_exactly(tmp_path: Path) -> None:
    report = _project(tmp_path)
    scores = file_risk_scores(report)
    for item in report["risks"]["top_risk_files"]:
        assert scores[item["file"]]["riskScore"] == item["riskScore"]
        assert scores[item["file"]]["signals"] == item["signals"]
