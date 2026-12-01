"""God-module and dependency-explosion thresholds are absolute, not per-project.

Field test: with a p90 threshold, the top decile of every project was flagged
by construction. A 199-file C#/TypeScript solution got 23 god modules (files
with 8 imports) and 20 dependency explosions, and every project above ~40
files lost the 30 points those two penalties are capped at. A stable file
(an enums file imported by 28 others, importing nothing) was an "explosion".
"""

from __future__ import annotations

from archmap.core.analyzer.risk_analyzer import (
    EXPLOSION_MIN_CONNECTIONS,
    GOD_MODULE_MIN_OUTGOING,
    detect_architectural_risks,
)


def _file(name: str, incoming: int, outgoing: int) -> dict:
    return {"id": name, "type": "file", "incoming": incoming, "outgoing": outgoing}


def _risks(nodes: list[dict]) -> dict:
    return detect_architectural_risks(nodes, edges=[], cycles=[])


def test_top_decile_is_not_flagged_when_below_the_absolute_floor() -> None:
    # 100 files: 90 import 2 files, 10 import 9. Under p90 the 10 were god modules.
    nodes = [_file(f"a{i}.py", 1, 2) for i in range(90)]
    nodes += [_file(f"b{i}.py", 1, 9) for i in range(10)]

    risks = _risks(nodes)

    assert risks["god_modules"] == []
    assert risks["dependency_explosions"] == []


def test_god_module_starts_at_the_absolute_floor() -> None:
    nodes = [
        _file("big.py", 0, GOD_MODULE_MIN_OUTGOING),
        _file("almost.py", 0, GOD_MODULE_MIN_OUTGOING - 1),
    ]

    risks = _risks(nodes)

    assert [item["file"] for item in risks["god_modules"]] == ["big.py"]


def test_every_file_above_the_floor_is_flagged_however_common() -> None:
    # A project where every file is huge: all are god modules, not just a decile.
    nodes = [_file(f"f{i}.py", 0, GOD_MODULE_MIN_OUTGOING + 5) for i in range(20)]

    assert len(_risks(nodes)["god_modules"]) == 20


def test_explosion_needs_the_absolute_floor_of_connections() -> None:
    hub = _file("hub.py", EXPLOSION_MIN_CONNECTIONS - 10, 10)
    small = _file("small.py", EXPLOSION_MIN_CONNECTIONS - 11, 10)

    risks = _risks([hub, small])

    assert [item["file"] for item in risks["dependency_explosions"]] == ["hub.py"]


def test_stable_file_with_high_fan_in_is_not_an_explosion() -> None:
    # Domain/Enums.cs: imported by many, imports nothing. Fan-in on a stable
    # file is what a dependency should point at.
    enums = _file("Domain/Enums.cs", EXPLOSION_MIN_CONNECTIONS + 20, 0)
    nearly_stable = _file("Domain/Money.cs", EXPLOSION_MIN_CONNECTIONS + 20, 1)

    risks = _risks([enums, nearly_stable])

    assert risks["dependency_explosions"] == []


def test_thresholds_report_the_absolute_floors() -> None:
    risks = _risks([_file("a.py", 0, 1)])

    assert risks["thresholds"] == {
        "god_module_min_outgoing": GOD_MODULE_MIN_OUTGOING,
        "dependency_explosion_min_connections": EXPLOSION_MIN_CONNECTIONS,
    }
