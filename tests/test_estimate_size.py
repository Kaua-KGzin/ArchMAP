"""The estimate must grow with file size, not only file count.

Field test: on a real 242-file C#/TS app, ``--estimate`` said "<1 s (range <1 s - <1 s)"
for a 1.3 s analysis: the coefficients were fitted on tiny synthetic files only,
with ``secondsPerKb`` = 0 and no C# row. Old coefficients missed all five real
projects checked (3-9x too low); the measured ones put all five in range.
"""

from __future__ import annotations

from pathlib import Path

from archmap.core.perf.estimate import estimate_project, load_coefficients


def test_every_row_charges_for_size() -> None:
    table = load_coefficients()
    rows = {**table["languages"], "default": table["default"]}
    assert {"python", "typescript", "javascript", "csharp"} <= set(table["languages"])
    assert all(row["secondsPerKb"] > 0 for row in rows.values())


def test_bigger_files_estimate_longer(tmp_path: Path) -> None:
    small, big = tmp_path / "small", tmp_path / "big"
    for root, body in ((small, "x = 1\n"), (big, "x = 1\n" * 2000)):
        root.mkdir()
        for i in range(20):
            (root / f"m{i}.py").write_text(body, encoding="utf-8")
    fast = estimate_project(small, {}, speed_factor=1.0)["seconds"]["expected"]
    slow = estimate_project(big, {}, speed_factor=1.0)["seconds"]["expected"]
    assert slow > fast * 2
