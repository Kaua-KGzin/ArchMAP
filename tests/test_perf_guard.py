from __future__ import annotations

import importlib.util
import json
import platform
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "perf_guard.py"


def _load():
    spec = importlib.util.spec_from_file_location("archmap_perf_guard", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _baseline(tmp_path: Path, seconds: float, plat: str | None = None) -> Path:
    path = tmp_path / "baseline.json"
    payload = {
        "rows": [
            {"files": 5000, "language": "python", "shape": "cycle", "seconds": seconds},
        ],
        "machine": {"platform": plat or platform.platform()},
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _fake(monkeypatch, guard, times: dict[int, float]):
    monkeypatch.setattr(guard, "measure_seconds", lambda files, shape: times[files])


LINEAR = {1000: 1.0, 4000: 4.0, 5000: 5.0}


def test_slower_than_baseline_fails_with_message(tmp_path, monkeypatch, capsys):
    guard = _load()
    _fake(monkeypatch, guard, LINEAR)
    code = guard.main(["--baseline", str(_baseline(tmp_path, 0.001))])
    assert code == 1
    assert "perf regression: 5000 cycle took 5.000 s, baseline 0.001 s (> 2x)" in (
        capsys.readouterr().out
    )


def test_slow_baseline_passes(tmp_path, monkeypatch):
    guard = _load()
    _fake(monkeypatch, guard, LINEAR)
    assert guard.main(["--baseline", str(_baseline(tmp_path, 1000.0))]) == 0


def test_no_same_platform_row_is_skipped(tmp_path, monkeypatch, capsys):
    guard = _load()
    # Would fail the absolute check if the row counted.
    _fake(monkeypatch, guard, LINEAR)
    other = "Plan9-1.0" if not platform.platform().startswith("Plan9") else "Other-1"
    code = guard.main(["--baseline", str(_baseline(tmp_path, 0.001, other))])
    assert code == 0
    assert "no same-platform baseline, skipped" in capsys.readouterr().out


def test_missing_baseline_file_is_skipped(tmp_path, monkeypatch, capsys):
    guard = _load()
    _fake(monkeypatch, guard, LINEAR)
    assert guard.main(["--baseline", str(tmp_path / "nope.json")]) == 0
    assert "skipped" in capsys.readouterr().out


def test_scaling_over_limit_fails(tmp_path, monkeypatch, capsys):
    guard = _load()
    quadratic = {1000: 1.0, 4000: 16.0, 5000: 25.0}
    _fake(monkeypatch, guard, quadratic)
    code = guard.main(["--baseline", str(_baseline(tmp_path, 1000.0))])
    assert code == 1
    out = capsys.readouterr().out
    assert "perf regression: 4000 cycle took 16.000 s" in out
    assert "16.0x > 6x" in out


def test_scaling_limit_is_configurable(tmp_path, monkeypatch):
    guard = _load()
    _fake(monkeypatch, guard, {1000: 1.0, 4000: 8.0, 5000: 10.0})
    base = str(_baseline(tmp_path, 1000.0))
    assert guard.main(["--baseline", base]) == 1
    assert guard.main(["--baseline", base, "--max-scaling", "10"]) == 0


def _rows_baseline(tmp_path: Path, rows: list[dict], top: dict | None = None) -> Path:
    path = tmp_path / "baseline.json"
    payload: dict = {"rows": rows}
    if top is not None:
        payload["machine"] = top
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _guard_row(seconds: float, runner: str, plat: str) -> dict:
    return {
        "files": 5000,
        "language": "python",
        "shape": "cycle",
        "seconds": seconds,
        "machine": {"platform": plat, "cpuCount": 4, "python": "3.13", "runner": runner},
    }


def test_guard_runner_tag_ignores_other_linux_rows(tmp_path, monkeypatch, capsys):
    guard = _load()
    _fake(monkeypatch, guard, LINEAR)
    # Same platform family as this machine, but measured on a phone.
    base = _rows_baseline(tmp_path, [_guard_row(0.001, "termux", platform.platform())])
    code = guard.main(["--baseline", str(base), "--runner", "github-ubuntu-latest"])
    assert code == 0
    assert "no github-ubuntu-latest baseline, skipped" in capsys.readouterr().out


def test_guard_runner_tag_uses_its_row(tmp_path, monkeypatch, capsys):
    guard = _load()
    _fake(monkeypatch, guard, LINEAR)
    base = _rows_baseline(
        tmp_path,
        [
            _guard_row(1000.0, "termux", "Linux-5.4"),
            _guard_row(0.001, "github-ubuntu-latest", "Plan9-1.0"),
        ],
    )
    code = guard.main(["--baseline", str(base), "--runner", "github-ubuntu-latest"])
    assert code == 1
    assert "baseline 0.001 s" in capsys.readouterr().out


def test_guard_without_runner_keeps_old_matching(tmp_path, monkeypatch):
    guard = _load()
    here = platform.platform()
    other = "Plan9-1.0" if not here.startswith("Plan9") else "Other-1"
    # Per-row machine on another platform is skipped; first same-platform row wins,
    # including a row without its own machine that inherits the top-level one.
    rows = [
        _guard_row(0.001, "termux", other),
        {"files": 5000, "language": "python", "shape": "cycle", "seconds": 1000.0},
        _guard_row(0.001, "github-ubuntu-latest", here),
    ]
    base = _rows_baseline(tmp_path, rows, top={"platform": here})
    assert guard.baseline_seconds(json.loads(base.read_text()), 5000, "cycle") == 1000.0
    _fake(monkeypatch, guard, LINEAR)
    assert guard.main(["--baseline", str(base)]) == 0
