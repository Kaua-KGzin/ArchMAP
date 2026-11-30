"""The CLI narrative is English by default; ``--lang pt`` / ARCHMAP_LANG=pt render Portuguese.

Field test: ``explain`` printed English chrome ("[ok] 242 files analyzed") with a
Portuguese narrative ("Cuidado: A arquitetura está em um estado instável").
"""

from __future__ import annotations

from archmap.cli import reporting
from archmap.cli.args import build_parser
from archmap.i18n import current_lang, normalize_lang

REPORT = {
    "nodes": [{"id": "src/services/a.py", "type": "file"}],
    "edges": [],
    "cycles": [["a", "b"]],
    "risks": {},
    "architecture": {"health": {"score": 30}},
    "insights": {"status": "critical", "message": "Careful: ...", "problems": ["x"]},
    "explanation": {"architecture": "General Project", "simple": "This project ..."},
}


def test_english_is_the_default(capsys) -> None:
    reporting.print_human_insights(REPORT)
    reporting.print_project_explanation(REPORT)
    out = capsys.readouterr().out
    assert "Careful" in out and "Project summary" in out
    assert "Cuidado" not in out


def test_portuguese_is_rendered_on_request(capsys) -> None:
    reporting.print_human_insights(REPORT, "pt")
    reporting.print_project_explanation(REPORT, "pt")
    out = capsys.readouterr().out
    assert "Cuidado" in out and "ovo e galinha" in out
    assert "Resumo do projeto" in out and "Este projeto" in out
    assert "Careful" not in out


def test_lang_resolution(monkeypatch) -> None:
    assert normalize_lang("pt-BR") == normalize_lang("pt_BR") == "pt"
    assert normalize_lang("de") == "en"
    monkeypatch.setenv("ARCHMAP_LANG", "pt")
    assert current_lang() == "pt"
    assert current_lang("en") == "en"  # --lang wins over the environment


def test_lang_option_on_narrative_commands() -> None:
    parser = build_parser()
    for command in (["analyze", "."], ["explain", "."], ["serve", "."]):
        assert parser.parse_args([*command, "--lang", "pt"]).lang == "pt"
