from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from archmap.cache import (
    ProjectScan,
    load_cache_payload,
    report_for_fingerprint,
    report_for_input_key,
    save_cached_report,
    scan_project,
)
from archmap.config import load_project_config
from archmap.core.analyzer.dependency_graph import analyze_graph
from archmap.core.graph.graph_builder import build_graph
from archmap.core.incremental.file_index import RACY_WINDOW_NS, FileIndex, environment_key
from archmap.core.incremental.reuse import analysis_input_key
from archmap.core.parser import ParsedProject, parse_project
from archmap.core.perf.budget import Budget, BudgetSource, stamp_full_report
from archmap.core.perf.progress import Progress
from archmap.core.perf.timing import StageTimer

__all__ = ["analyze_project"]


def analyze_project(
    project_path: str | Path,
    parallel: bool | None = None,
    use_cache: bool = True,
    time_budget: float | None = None,
    budget_source: BudgetSource = "cli",
    progress: Progress | None = None,
) -> dict[str, Any]:
    """Analyze ``project_path``.

    ``time_budget`` is a soft limit in seconds for the whole run (``0`` = no
    limit; negative raises ``ValueError``). ``None`` falls back to
    ``[analysis.limits] time_budget_seconds``. ``budget_source`` names where an
    explicit ``time_budget`` came from (``"cli"``, ``"mcp-default"``, ``"mcp-arg"``,
    ``"api"``); a budget taken from the config is always ``"config"``. A run the
    budget reduced is never written to the cache, so a cache hit is a full report
    whatever the budget; it is re-stamped with the current one. ``progress``
    (default ``None`` = no progress output) only reports; it never changes the
    report.

    With the cache on (``use_cache`` and ``[analysis] cache``), unchanged files
    are not re-parsed (``.archmap/files.json``) and, when the resolved analysis
    inputs equal the stored report's, the graph analysis is reused;
    ``metrics.analysisQuality.incremental`` says how much work was saved. With
    it off, nothing is read from or written to ``.archmap/``.
    """
    project_root = Path(project_path).resolve()
    if not project_root.exists():
        raise FileNotFoundError(f"project path does not exist: {project_root}")

    config = load_project_config(project_root)
    # The clock starts before discovery: the budget covers the whole run.
    budget = (
        Budget(time_budget, source=budget_source)
        if time_budget is not None
        else Budget(config["analysis"]["limits"]["time_budget_seconds"], source="config")
    )

    use_cache = use_cache and bool(config["analysis"]["cache"])
    fingerprint = ""
    index: FileIndex | None = None
    scan: ProjectScan | None = None
    # cache.json, read once: the fast path and the input-key lookup share it.
    payload: dict | None = None
    scan_started_ns = 0
    if use_cache:
        # Fast path, one entry for every budget: only full reports are ever written.
        started = time.perf_counter()
        # Taken before any stat: files written after it are racy (_armed_fingerprint).
        scan_started_ns = time.time_ns()
        # The scan's discovery and stats are reused by parse_project on a miss.
        scan = scan_project(project_root, config)
        fingerprint = scan.fingerprint
        payload = load_cache_payload(project_root)
        cached = report_for_fingerprint(project_root, payload, fingerprint)
        if cached is not None:
            return _serve_fast_path(cached, budget, time.perf_counter() - started)
        index = FileIndex.load(project_root, environment_key(config))

    use_parallel = parallel if parallel is not None else config["analysis"]["parallel"]
    on_done: Callable[[], None] | None = None
    on_discovered: Callable[[int], None] | None = None
    if progress is not None:
        reporter = progress
        reporter.stage("discover")
        counter = {"done": 0, "total": 0}
        count_lock = threading.Lock()

        def _discovered(total: int) -> None:
            counter["total"] = total
            reporter.stage("parse")

        def _done() -> None:
            with count_lock:
                counter["done"] += 1
                done = counter["done"]
            reporter.advance(done, counter["total"])

        on_done, on_discovered = _done, _discovered

    parsed_project = parse_project(
        project_root,
        config=config,
        parallel=use_parallel,
        on_file_done=on_done,
        on_discovered=on_discovered,
        index=index,
        scan=scan,
    )
    input_key: str | None = None
    resolver_inputs = parsed_project.get("resolverInputs")
    if index is not None:
        # Per-file facts: kept even when the budget later reduces the report.
        index.save(project_root)
        input_key = analysis_input_key(parsed_project, config)
        reused = report_for_input_key(project_root, payload, input_key)
        payload = None  # not needed past this point: let a full analysis reclaim it
        if reused is not None:
            quality = reused["metrics"]["analysisQuality"]
            # Only this run's stages: the stored analysis timings are not current.
            diagnostics = parsed_project.get("diagnostics") or {}
            quality["timingsMs"] = dict(diagnostics.get("timingsMs", {}))
            quality["incremental"] = _incremental(parsed_project, reused=True)
            report = stamp_full_report(reused, budget)
            save_cached_report(
                project_root,
                _armed_fingerprint(fingerprint, scan, resolver_inputs, scan_started_ns),
                report,
                input_key,
                resolver_inputs,
            )
            return report

    if progress is not None:
        progress.stage("analyze")
    graph = build_graph(parsed_project)
    report = analyze_graph(
        graph,
        layer_order=config["risks"]["layer_order"],
        forbidden_rules=config["architecture"]["rules"]["forbid"],
        allowed_rules=config["architecture"]["rules"]["allow"],
        # Each analysis stage updates the progress line with a shrinking ETA.
        timer=StageTimer(on_stage=progress.stage if progress is not None else None),
        budget=budget,
    )

    report["simple"] = {
        "nodes": [node["id"] for node in report["nodes"]],
        "edges": [[edge["source"], edge["target"]] for edge in report["edges"]],
    }

    # Embed budget config in report so CLI gate can access it without re-loading config.
    budgets = config["analysis"].get("budgets", {})
    if budgets:
        report["_configBudgets"] = {
            k: v for k, v in budgets.items() if v is not None
        }

    if index is not None:
        report["metrics"]["analysisQuality"]["incremental"] = _incremental(
            parsed_project, reused=False
        )
        # Reduced data must never be served to a later run.
        if not budget.reductions:
            save_cached_report(
                project_root,
                _armed_fingerprint(fingerprint, scan, resolver_inputs, scan_started_ns),
                report,
                input_key,
                resolver_inputs,
            )

    return report


def _armed_fingerprint(
    fingerprint: str,
    scan: ProjectScan | None,
    resolver_inputs: dict[str, list[int] | None] | None,
    scan_started_ns: int,
) -> str:
    """The stat fingerprint to store, or ``""`` while a file is still racy.

    A file whose mtime is within ``RACY_WINDOW_NS`` of the scan can be rewritten
    at the same size without its mtime moving (coarse timestamps), so its stat
    does not prove a later run unchanged. ``""`` never matches a scan, so the
    fast path stays off; the input key is still stored, and the next run
    re-checks the files through the file index, reuses the analysis and arms it.
    """
    if scan is None:
        return fingerprint
    threshold = scan_started_ns - RACY_WINDOW_NS
    if any(st.st_mtime_ns >= threshold for st in scan.stats.values()):
        return ""
    for stamp in (resolver_inputs or {}).values():
        if stamp is not None and stamp[0] >= threshold:
            return ""
    return fingerprint


def _serve_fast_path(report: dict[str, Any], budget: Budget, elapsed: float) -> dict[str, Any]:
    """A stat-fingerprint hit: nothing was parsed or analyzed in this run.

    ``report`` is a fresh copy loaded from disk, so it can be edited in place.
    Its ``incremental`` and ``timingsMs`` described the run that stored it;
    both are replaced with what this run actually did (the stat walk only).
    """
    quality = report["metrics"]["analysisQuality"]
    stored = quality.get("incremental")
    total = stored.get("filesTotal") if isinstance(stored, dict) else None
    quality["incremental"] = {
        "filesTotal": total if isinstance(total, int) and not isinstance(total, bool) else 0,
        "filesRead": 0,
        "filesParsed": 0,
        "graphAnalysisReused": True,
    }
    quality["timingsMs"] = {"discover": round(elapsed * 1000, 1)}
    return stamp_full_report(report, budget)


def _incremental(parsed: ParsedProject, *, reused: bool) -> dict[str, Any]:
    """``metrics.analysisQuality.incremental`` for a run that used the file index."""
    stats = parsed.get("incremental") or {"filesTotal": 0, "filesRead": 0, "filesParsed": 0}
    return {**stats, "graphAnalysisReused": reused}
