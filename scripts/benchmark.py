"""
ArchMAP benchmark — measures analysis time, peak memory and per-stage timings
on deterministic synthetic projects.

Usage:
    python scripts/benchmark.py
    python scripts/benchmark.py --sizes 1000,5000 --language typescript --shape hub
    python scripts/benchmark.py --json out.json --repeat 3 --runner github-ubuntu-latest
    python scripts/benchmark.py --incremental   # also time repeat runs with the cache on
    python scripts/benchmark.py --markdown [benchmarks/baseline.json]   # table only, runs nothing

The ``seconds`` of a row always come from ``analyze_project(..., use_cache=False)``.
With ``--incremental`` the row also gets ``repeatSeconds``: after one cold cached
run, the time of an unchanged re-run (``cached``), of a re-run after a comment is
appended to one file (``bodyEdit``) and after one file gains an import of an
existing module (``importEdit``), all with the cache on.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path
from typing import Any

# Allow running from repo root without installing
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

sys.setrecursionlimit(10000)

from archmap.core import analyze_project  # noqa: E402
from archmap.core.perf.synthetic import _module_name, generate_project  # noqa: E402

DEFAULT_SIZES = "100,500,1000,5000"
DEFAULT_BASELINE = "benchmarks/baseline.json"
DEFAULT_RUNNER = "local"
# Rows written before per-row machines existed were measured on this machine.
LEGACY_RUNNER = "windows-desktop"
REPEAT_KINDS = ("cached", "bodyEdit", "importEdit")


def machine_info(runner: str) -> dict[str, Any]:
    return {
        "python": platform.python_version(),
        "platform": platform.platform(),
        "cpuCount": os.cpu_count(),
        "runner": runner,
    }


def row_machine(payload: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
    """The row's own ``machine``, else the file's top-level one tagged ``windows-desktop``."""
    own = row.get("machine")
    if own:
        return dict(own)
    top = dict(payload.get("machine") or {})
    top.setdefault("runner", LEGACY_RUNNER)
    return top


def _timed(root: Path, use_cache: bool = False) -> tuple[float, dict[str, Any]]:
    start = time.perf_counter()
    report = analyze_project(root, use_cache=use_cache)
    return time.perf_counter() - start, report


def _peak_mb(root: Path) -> float:
    tracemalloc.start()
    try:
        analyze_project(root, use_cache=False)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return peak / (1024 * 1024)


def _edited_file(root: Path, size: int, language: str) -> Path:
    # The last module. In "layered" it sits in the top layer, which nothing
    # imports, so a new import from it adds an edge but never a cycle.
    return root / f"{_module_name(size - 1)}.{'py' if language == 'python' else 'ts'}"


def _import_targets(path: Path, size: int) -> list[str]:
    """Existing modules the edited file does not import yet."""
    text = path.read_text(encoding="utf-8")
    own = _module_name(size - 1)
    names = (_module_name(i) for i in range(size))
    return [name for name in names if name != own and name not in text]


def _append(path: Path, line: str) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def repeat_runs(root: Path, size: int, language: str, repeat: int) -> dict[str, float]:
    """Best-of-``repeat`` cache-on timings of an unchanged run, a body edit and an import edit."""
    path = _edited_file(root, size, language)
    targets = _import_targets(path, size)
    if not targets:
        raise ValueError(f"{size} files leave no module to import for the import edit")
    comment = "#" if language == "python" else "//"
    _timed(root, use_cache=True)  # cold cached run: fills .archmap/, not reported
    best = {kind: float("inf") for kind in REPEAT_KINDS}
    # Each attempt imports a different module, so every import edit changes the graph.
    for attempt in range(min(max(1, repeat), len(targets))):
        best["cached"] = min(best["cached"], _timed(root, use_cache=True)[0])
        _append(path, f"{comment} benchmark body edit {attempt}")
        best["bodyEdit"] = min(best["bodyEdit"], _timed(root, use_cache=True)[0])
        target = targets[attempt]
        if language == "python":
            _append(path, f"import {target}")
        else:
            index = int(target.rsplit("_", 1)[1])
            _append(path, f'import {{ func_{index} }} from "./{target}";')
        best["importEdit"] = min(best["importEdit"], _timed(root, use_cache=True)[0])
    return {kind: round(seconds, 3) for kind, seconds in best.items()}


def run_size(
    size: int,
    language: str,
    shape: str,
    repeat: int,
    measure_memory: bool = True,
    incremental: bool = False,
) -> dict[str, Any]:
    """Timing passes run untraced (tracemalloc skews them); memory is a separate pass."""
    best: tuple[float, dict[str, Any]] | None = None
    repeat_seconds: dict[str, float] | None = None
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        generate_project(root, size, language=language, shape=shape)  # type: ignore[arg-type]
        for _ in range(max(1, repeat)):
            run = _timed(root)
            if best is None or run[0] < best[0]:
                best = run
        peak_mb = _peak_mb(root) if measure_memory else None
        if incremental:
            repeat_seconds = repeat_runs(root, size, language, repeat)
    assert best is not None
    elapsed, report = best
    metrics = report.get("metrics", {})
    row: dict[str, Any] = {
        "files": size,
        "language": language,
        "shape": shape,
        "seconds": round(elapsed, 3),
        "peakMb": round(peak_mb, 1) if peak_mb is not None else None,
        "edges": metrics.get("totalDependencies", 0),
        "stagesMs": metrics.get("analysisQuality", {}).get("timingsMs", {}),
    }
    if repeat_seconds is not None:
        row["repeatSeconds"] = repeat_seconds
    return row


def _scenario_table(rows: list[dict[str, Any]]) -> list[str]:
    sizes = sorted({r["files"] for r in rows})
    scenarios = sorted({(r["language"], r["shape"]) for r in rows})
    cells = {(r["language"], r["shape"], r["files"]): r for r in rows}
    header = ["Scenario"] + [f"{n:,} files" for n in sizes]
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    for language, shape in scenarios:
        parts = [f"{language}, {shape}"]
        for n in sizes:
            row = cells.get((language, shape, n))
            if row is None:
                parts.append("-")
                continue
            peak = f"{row['peakMb']:.0f} MB" if row.get("peakMb") is not None else "n/a"
            parts.append(f"{row['seconds']:.1f} s / {peak}")
        lines.append("| " + " | ".join(parts) + " |")
    return lines


def _repeat_table(rows: list[dict[str, Any]]) -> list[str]:
    header = ["Scenario", "Files", "Cold (no cache)", "Unchanged", "Body edit", "Import edit"]
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    for row in sorted(rows, key=lambda r: (r["language"], r["shape"], r["files"])):
        rep = row["repeatSeconds"]
        times = [row["seconds"]] + [rep[kind] for kind in REPEAT_KINDS]
        parts = [f"{row['language']}, {row['shape']}", f"{row['files']:,}"]
        parts += [f"{t:.1f} s" for t in times]
        lines.append("| " + " | ".join(parts) + " |")
    return lines


def _runner_heading(runner: str, machine: dict[str, Any]) -> str:
    details = [str(machine[key]) for key in ("platform",) if machine.get(key)]
    if machine.get("cpuCount"):
        details.append(f"{machine['cpuCount']} CPUs")
    if machine.get("python"):
        details.append(f"Python {machine['python']}")
    return f"**{runner}**" + (f" ({', '.join(details)})" if details else "")


def render_markdown(payload: dict[str, Any]) -> str:
    """Markdown tables (time / peak memory per size) from a saved benchmark JSON.

    One table per ``machine.runner``, in the order runners first appear, each
    followed by a "Repeat runs" table when its rows have ``repeatSeconds``. The
    runner heading is printed only when the file holds more than one runner.
    """
    groups: dict[str, tuple[dict[str, Any], list[dict[str, Any]]]] = {}
    for row in payload.get("rows", []):
        machine = row_machine(payload, row)
        groups.setdefault(str(machine.get("runner")), (machine, []))[1].append(row)
    blocks: list[str] = []
    for runner, (machine, rows) in groups.items():
        lines: list[str] = []
        if len(groups) > 1:
            lines += [_runner_heading(runner, machine), ""]
        lines += _scenario_table(rows)
        repeated = [r for r in rows if r.get("repeatSeconds")]
        if repeated:
            lines += ["", "Repeat runs (cache on):", ""] + _repeat_table(repeated)
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) if blocks else "\n".join(_scenario_table([]))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[1])
    parser.add_argument(
        "--markdown",
        nargs="?",
        const=DEFAULT_BASELINE,
        metavar="PATH",
        help=f"print the tables of a saved benchmark file (default {DEFAULT_BASELINE})",
    )
    parser.add_argument("--sizes", default=DEFAULT_SIZES, help="comma-separated file counts")
    parser.add_argument("--language", choices=["python", "typescript"], default="python")
    parser.add_argument("--shape", choices=["layered", "hub", "cycle"], default="cycle")
    parser.add_argument("--json", dest="json_out", help="write rows to this JSON file")
    parser.add_argument("--repeat", type=int, default=1, help="runs per size (best is kept)")
    parser.add_argument("--no-memory", action="store_true", help="skip the tracemalloc pass")
    parser.add_argument(
        "--runner", default=DEFAULT_RUNNER, help="tag stored in each row's machine (e.g. termux)"
    )
    parser.add_argument(
        "--incremental",
        action="store_true",
        help="also time cache-on repeat runs: unchanged, body edit, import edit",
    )
    args = parser.parse_args(argv)

    if args.markdown is not None:
        print(render_markdown(json.loads(Path(args.markdown).read_text(encoding="utf-8"))))
        return

    sizes = [int(s) for s in args.sizes.split(",") if s.strip()]
    machine = machine_info(args.runner)
    rows = []
    for n in sizes:
        row = run_size(
            n, args.language, args.shape, args.repeat, not args.no_memory, args.incremental
        )
        row["machine"] = machine
        rows.append(row)

    print(f"{'Files':>6}  {'Time (s)':>9}  {'Peak MB':>8}  {'Edges':>7}  Stages (ms)")
    print("-" * 78)
    for row in rows:
        stages = " ".join(f"{k}={v}" for k, v in row["stagesMs"].items())
        peak = row["peakMb"] if row["peakMb"] is not None else float("nan")
        print(
            f"{row['files']:>6}  {row['seconds']:>9.3f}  {peak:>8.1f}  {row['edges']:>7}  {stages}"
        )
    for row in rows:
        if "repeatSeconds" in row:
            rep = " ".join(f"{k}={v:.3f}s" for k, v in row["repeatSeconds"].items())
            print(f"{row['files']:>6}  repeat (cache on): {rep}")

    if args.json_out:
        payload = {"rows": rows, "machine": machine}
        Path(args.json_out).write_text(json.dumps(payload, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
