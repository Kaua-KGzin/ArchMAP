from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import webbrowser
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

from archmap import __version__
from archmap.cli.arch_hub import start_arch_hub_registration
from archmap.cli.defaults import DEFAULT_SARIF_OUTPUT_PATH, DEFAULT_TOP_ITEMS
from archmap.cli.reporting import (
    announce_budget,
    evaluate_quality_gates,
    export_outputs,
    format_diff_output,
    print_advise_report,
    print_diff_output,
    print_export_summary,
    print_history_output,
    print_human_insights,
    print_impact_analysis,
    print_improve_report,
    print_project_explanation,
    print_risk_report,
    print_simple_map,
    print_summary,
    print_top_complexity,
    print_top_risks,
    print_trace_report,
    print_unresolved_imports,
)
from archmap.cli.server import (
    ReportState,
    _is_loopback_host,
    browser_host,
    build_http_handler,
    can_open_browser,
    resolve_static_dir,
)
from archmap.config import load_project_config
from archmap.core import analyze_project
from archmap.core.advisor import advise_architecture
from archmap.core.analyzer import (
    analyze_git_history,
    analyze_git_ref,
    diff_reports,
    generate_refactor_script,
    suggest_architecture,
    trace_reachability,
)
from archmap.core.analyzer.diff_analyzer import load_snapshot, ref_budget
from archmap.core.exposure import correlate_exposure
from archmap.core.exposure.endpoint_scanner import scan_endpoint_references
from archmap.core.exposure.network_diff import diff_network_snapshots
from archmap.core.exposure.snapshots import (
    SnapshotKind,
    latest_snapshot,
    list_snapshots,
    resolve_snapshot,
    save_snapshot,
    snapshot_dir,
)
from archmap.core.memory import (
    DEFAULT_MEMORY_RELATIVE_PATH,
    digest_changed,
    generate_memory_digest,
)
from archmap.core.netscan import run_netscan as _scan_network
from archmap.core.perf.budget import BudgetSource
from archmap.core.perf.progress import Progress
from archmap.exporters.pr_report import render_pr_report
from archmap.i18n import current_lang
from archmap.utils.file_utils import normalize_file_id


def _resolve_sarif_path(args: argparse.Namespace) -> str | None:
    sarif_path = getattr(args, "out_sarif", None)
    if sarif_path:
        return sarif_path
    if getattr(args, "sarif", False):
        return DEFAULT_SARIF_OUTPUT_PATH
    return None


KNOWN_INIT_IGNORE_DIRS = {
    ".eggs",
    ".mypy_cache",
    ".next",
    ".nuxt",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    ".venv",
    "__pycache__",
    "build",
    "coverage",
    "dist",
    "htmlcov",
    "node_modules",
    "out",
    "site",
    "target",
    "vendor",
    "venv",
}


def _filter_external(report: dict[str, Any]) -> dict[str, Any]:
    """Return a shallow copy of report with external package nodes and their edges removed."""
    external_ids = {n["id"] for n in report.get("nodes", []) if n.get("type") == "package"}
    if not external_ids:
        return report
    nodes = [n for n in report["nodes"] if n["id"] not in external_ids]
    edges = [
        e for e in report["edges"]
        if e["source"] not in external_ids and e["target"] not in external_ids
    ]
    corrected_nodes = []
    for node in nodes:
        n = dict(node)
        n["outgoing"] = sum(1 for e in edges if e["source"] == n["id"])
        corrected_nodes.append(n)
    metrics = dict(report.get("metrics", {}))
    metrics["externalDependencies"] = 0
    metrics["totalDependencies"] = len(edges)
    return {**report, "nodes": corrected_nodes, "edges": edges, "metrics": metrics}


def _run_estimate(args: argparse.Namespace) -> int:
    from archmap.config import load_project_config
    from archmap.core.perf.estimate import estimate_project, format_estimate

    root = Path(args.path).resolve()
    if not root.exists():
        print(f"[error] project path does not exist: {root}", file=sys.stderr)
        return 1
    # Same config loading as a real run: a bad .archmap.toml raises ConfigError
    # (a ValueError), which main() reports as "[error] ..." with exit code 1.
    config = load_project_config(root)
    explicit = getattr(args, "time_budget", None)
    budget = float(
        (explicit if explicit is not None else config["analysis"]["limits"]["time_budget_seconds"])
        or 0.0
    )
    estimate = estimate_project(root, dict(config), time_budget=budget)
    if getattr(args, "format_explicit", False) and args.format == "json":
        print(json.dumps(estimate, indent=2))
    else:
        print("\n".join(format_estimate(estimate, budget)))
    return 0


def _make_progress(args: argparse.Namespace, quiet: bool) -> Progress | None:
    """A stderr progress line, only for an interactive, non-quiet, slow run."""
    if quiet or not sys.stderr.isatty():
        return None
    from archmap.config import load_project_config
    from archmap.core.perf.estimate import estimate_project
    from archmap.core.perf.progress import MIN_EXPECTED_SECONDS, Progress

    root = Path(args.path).resolve()
    if not root.is_dir():
        return None
    try:
        config = load_project_config(root)
        estimate = estimate_project(root, dict(config), time_budget=0.0)
    except Exception:
        return None
    expected = float(estimate["seconds"]["expected"])
    if expected <= MIN_EXPECTED_SECONDS:
        return None
    return Progress(sys.stderr, expected)


def run_analyze(args: argparse.Namespace) -> int:
    if getattr(args, "estimate", False):
        return _run_estimate(args)
    quiet = getattr(args, "quiet", False)
    progress = _make_progress(args, quiet)
    try:
        report = analyze_project(
            args.path,
            parallel=getattr(args, "parallel", None),
            use_cache=not getattr(args, "no_cache", False),
            time_budget=getattr(args, "time_budget", None),
            budget_source="cli",
            progress=progress,
        )
    finally:
        if progress is not None:
            progress.close()
    announce_budget(report, quiet)
    if getattr(args, "ignore_external", False):
        report = _filter_external(report)
    export_kwargs = {
        "report": report,
        "output_format": args.format,
        "json_output": args.out,
        "mermaid_output": args.out_mermaid,
        "cytoscape_output": args.out_cytoscape,
        "include_cytoscape": args.include_cytoscape,
        "no_subgraphs": getattr(args, "no_subgraphs", False),
        "sarif_output": _resolve_sarif_path(args),
    }

    export_result = export_outputs(
        **export_kwargs,
    )

    if not quiet:
        top_count = max(0, int(args.top))
        summary_format = getattr(args, "summary_format", "text") or "text"
        print_summary(report, summary_format=summary_format)
        show_unresolved = getattr(args, "show_unresolved", 0) or 0
        if show_unresolved:
            print_unresolved_imports(report, limit=int(show_unresolved))
        if args.include_insights:
            print_human_insights(report, current_lang(getattr(args, "lang", None)))
        if args.include_explanation:
            print_project_explanation(report, current_lang(getattr(args, "lang", None)))
        if getattr(args, "impact", None):
            print_impact_analysis(report, args.impact)
        print_top_complexity(report, top_count)
        print_top_risks(report, top_count)
        print_export_summary(export_result)

    gate_failures = evaluate_quality_gates(report, args)
    if gate_failures:
        for failure in gate_failures:
            print(f"[gate] {failure}", file=sys.stderr)
        return 2

    if not quiet:
        print('[hint] Run "archmap serve <path>" to open the interactive graph.')
    return 0


def run_serve(args: argparse.Namespace) -> int:
    state = ReportState.from_path(args.path, parallel=getattr(args, "parallel", None))
    export_kwargs = {
        "report": state.report,
        "output_format": args.format,
        "json_output": args.out,
        "mermaid_output": args.out_mermaid,
        "cytoscape_output": args.out_cytoscape,
        "include_cytoscape": args.include_cytoscape,
        "no_subgraphs": getattr(args, "no_subgraphs", False),
        "sarif_output": _resolve_sarif_path(args),
    }

    # The exports are a by-product: serve's job is the web UI. A read-only project (the
    # Docker image run with `-v repo:/project:ro`, a protected checkout) used to make serve
    # exit 1 before it ever listened.
    try:
        export_result = export_outputs(**export_kwargs)
    except OSError as exc:
        export_result = None
        print(
            f"[warn] Could not write the report files ({exc}); serving without them. "
            "Pass --out to a writable path to keep them."
        )

    print_summary(state.report)
    print_human_insights(state.report, current_lang(getattr(args, "lang", None)))
    print_project_explanation(state.report, current_lang(getattr(args, "lang", None)))
    print_top_complexity(state.report, DEFAULT_TOP_ITEMS)
    print_top_risks(state.report, DEFAULT_TOP_ITEMS)
    if export_result is not None:
        print_export_summary(export_result)

    static_dir = resolve_static_dir()
    if not static_dir.exists():
        raise RuntimeError(f"Web UI static directory not found: {static_dir}")

    handler = build_http_handler(state, static_dir)
    server = ThreadingHTTPServer((args.host, args.port), handler)

    host_for_browser = browser_host(args.host)
    browser_url = f"http://{host_for_browser}:{args.port}"
    bind_url = f"http://{args.host}:{args.port}"

    if not args.no_open and can_open_browser(args.host):
        webbrowser.open(browser_url, new=2, autoraise=False)

    if getattr(args, "watch", False):
        watcher_thread = threading.Thread(
            target=_serve_watch_loop,
            args=(state,),
            daemon=True,
        )
        watcher_thread.start()

    print(f"[info] ArchMAP Service Map v{__version__}")
    print(f"[info] Analyzing: {state.path}")
    print(f"[info] Web UI available at {browser_url}")
    if bind_url != browser_url:
        print(f"[info] Listening on {bind_url}")
    if not _is_loopback_host(args.host):
        print(
            f"[warn] Server bound to {args.host}: reachable from other hosts on the "
            "network. Local-only endpoints (open file, switch project, advise) stay "
            "restricted to loopback, but anyone who can reach this port can read the "
            "dependency graph. Use --host 127.0.0.1 if that is not intended."
        )
    if (
        os.environ.get("ARCHHUB_URL", "").strip()
        and not os.environ.get("ARCHHUB_PUBLIC_URL", "").strip()
        and not _is_loopback_host(args.host)
    ):
        # Same warning System-PVD gives: from a container or another machine the Hub
        # cannot reach the advertised loopback address, so only heartbeats keep the
        # status up (and with ARCHHUB_HEARTBEAT_SECONDS=0, nothing does).
        print(
            f"[warn] Bound to {args.host} without ARCHHUB_PUBLIC_URL: announcing "
            f"{browser_url} to the Arch Hub. If the Hub runs on another machine or "
            "outside this container, set ARCHHUB_PUBLIC_URL to the published address."
        )
    hub_registrar = start_arch_hub_registration(state.path, browser_url)
    print("[info] Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[info] Shutting down server.")
    finally:
        if hub_registrar is not None:
            hub_registrar.stop()
        server.server_close()
    return 0


def run_explain(args: argparse.Namespace) -> int:
    report = analyze_project(args.path, parallel=getattr(args, "parallel", None))
    announce_budget(report)
    suggestions = suggest_architecture(report, max_groups=max(2, int(args.max_groups)))
    payload = {
        "projectRoot": report.get("projectRoot"),
        "summary": report.get("metrics", {}),
        "architecture": report.get("architecture", {}),
        "insights": report.get("insights", {}),
        "explanation": report.get("explanation", {}),
        "simpleMap": suggestions.get("simpleMap", {}),
        "suggestions": suggestions.get("groups", []),
    }

    if args.json:
        print(json.dumps(payload, indent=2))
        return 0

    print_summary(report)
    print_human_insights(report, current_lang(getattr(args, "lang", None)))
    print_project_explanation(report, current_lang(getattr(args, "lang", None)))
    print_simple_map(suggestions.get("simpleMap", {}))
    return 0


def run_risk(args: argparse.Namespace) -> int:
    report = analyze_project(args.path, parallel=getattr(args, "parallel", None))
    announce_budget(report)
    risk_payload = _build_file_risk_payload(report, Path(args.path), args.target)
    if risk_payload is None:
        print(f"[error] File not found in analyzed project: {args.target}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(risk_payload, indent=2))
        return 0

    print_risk_report(risk_payload, max_impacted=max(0, int(args.max_impacted)))
    return 0


def run_improve(args: argparse.Namespace) -> int:
    report = analyze_project(args.path, parallel=getattr(args, "parallel", None))
    announce_budget(report)
    suggestions = suggest_architecture(report, max_groups=max(2, int(args.max_groups)))
    payload = {
        "projectRoot": report.get("projectRoot"),
        "summary": suggestions.get("summary"),
        "simpleMap": suggestions.get("simpleMap", {}),
        "groups": suggestions.get("groups", []),
        "moves": suggestions.get("moves", []),
        "suggestedLayout": suggestions.get("suggestedLayout", {}),
    }

    script_path = getattr(args, "out_script", None)
    if script_path:
        script_text = generate_refactor_script(suggestions)
        output_path = Path(script_path).resolve()
        output_path.write_text(script_text, encoding="utf-8")
        payload["scriptPath"] = str(output_path)

    if args.json:
        print(json.dumps(payload, indent=2))
        return 0

    print_improve_report(suggestions)
    print_simple_map(suggestions.get("simpleMap", {}))
    if script_path:
        print(f"[info] Refactor helper script written to {payload['scriptPath']}")
    return 0


def run_diff(args: argparse.Namespace) -> int:
    snapshot_a = getattr(args, "snapshot_a", None)
    snapshot_b = getattr(args, "snapshot_b", None)

    if snapshot_a or snapshot_b:
        if not snapshot_a or not snapshot_b:
            print("[error] Both --snapshot-a and --snapshot-b are required.", file=sys.stderr)
            return 1
        path_a = Path(snapshot_a).resolve()
        path_b = Path(snapshot_b).resolve()
        if not path_a.is_file():
            print(f"[error] Snapshot not found: {path_a}", file=sys.stderr)
            return 1
        if not path_b.is_file():
            print(f"[error] Snapshot not found: {path_b}", file=sys.stderr)
            return 1
        base_report = load_snapshot(path_a)
        head_report = load_snapshot(path_b)
        base_label = path_a.name
        head_label = path_b.name
        base_report.setdefault("ref", base_label)
        head_report.setdefault("ref", head_label)
    else:
        if not args.base_ref or not args.head_ref:
            print(
                "[error] Provide two git refs (base head) or use --snapshot-a / --snapshot-b.",
                file=sys.stderr,
            )
            return 1
        repo_root = Path(_repo_path(args)).resolve()
        explicit = getattr(args, "time_budget", None)
        source: BudgetSource
        if explicit is not None:
            whole, source = explicit, "cli"
        else:
            whole = load_project_config(repo_root)["analysis"]["limits"]["time_budget_seconds"]
            source = "config"
        # Each ref gets half of the budget; its clock starts when its run does.
        base_report = analyze_git_ref(
            repo_root, args.base_ref, budget=ref_budget(whole, source)
        )
        base_report["ref"] = args.base_ref
        announce_budget(base_report, label=args.base_ref)
        head_report = analyze_git_ref(
            repo_root, args.head_ref, budget=ref_budget(whole, source)
        )
        head_report["ref"] = args.head_ref
        announce_budget(head_report, label=args.head_ref)
        base_label = args.base_ref
        head_label = args.head_ref

    diff_result = diff_reports(base_report, head_report)
    output_format = getattr(args, "format", None) or ("json" if args.json else "text")
    out_path = getattr(args, "out", None)

    if output_format in ("text", "json") and not out_path:
        print_diff_output(base_label, head_label, diff_result, as_json=output_format == "json")
        return 0
    if output_format == "markdown":
        rendered = render_pr_report(diff_result, base_label=base_label, head_label=head_label)
    elif output_format == "json":
        rendered = json.dumps(diff_result, indent=2) + "\n"
    else:
        rendered = format_diff_output(base_label, head_label, diff_result) + "\n"

    if out_path:
        target = Path(out_path).resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(rendered, encoding="utf-8")
        print(f"[info] Report written to {target}")
    else:
        sys.stdout.write(rendered)
    return 0


def run_history(args: argparse.Namespace) -> int:
    repo_root = Path(_repo_path(args)).resolve()
    history = analyze_git_history(repo_root, ref=args.ref, limit=args.limit)
    print_history_output(history, as_json=args.json)
    return 0


def run_init(args: argparse.Namespace) -> int:
    root = Path(args.path).resolve()
    config_path = root / ".archmap.toml"

    if config_path.exists() and not args.force:
        print(
            f"[error] {config_path} already exists. Use --force to overwrite.",
            file=sys.stderr,
        )
        return 1

    ignore_dirs: list[str] = []
    layer_candidates: list[str] = []

    try:
        with os.scandir(root) as entries:
            for entry in sorted(entries, key=lambda item: item.name.lower()):
                if not entry.is_dir(follow_symlinks=False):
                    continue
                if entry.name in KNOWN_INIT_IGNORE_DIRS:
                    ignore_dirs.append(entry.name)
                    continue
                if not entry.name.startswith("."):
                    layer_candidates.append(entry.name)
    except OSError as exc:
        print(f"[error] Cannot scan {root}: {exc}", file=sys.stderr)
        return 1

    ignore_line = _render_ignore_dirs(ignore_dirs)
    layer_block = _render_layer_suggestions(layer_candidates)
    content = (
        "# Generated by `archmap init`\n"
        "# See https://github.com/Kaua-KGzin/ArchMAP for full documentation.\n\n"
        "[analysis]\n"
        "# Directories to skip during analysis.\n"
        f"{ignore_line}\n\n"
        "[architecture.rules]\n"
        "# Define allowed and forbidden dependency directions between layers.\n"
        '# forbid = ["ui -> database", "controller -> repository"]\n'
        '# allow  = ["controller -> service", "service -> repository"]\n\n'
        "[risks.layer_order]\n"
        f"{layer_block}\n"
    )

    if getattr(args, "from_analysis", False):
        print(f"[info] Analyzing {root} to derive layer rules...")
        analysis_report = analyze_project(root)
        announce_budget(analysis_report)
        blueprint = _derive_blueprint(analysis_report)
        layer_block = _render_layer_from_blueprint(blueprint["layer_order"])
        forbid_block = _render_forbid_hints(blueprint["forbidden_hints"])
        cycle_note = (
            f"# NOTE: {blueprint['cycle_count']} circular dependencies detected.\n"
            if blueprint["cycle_count"] > 0
            else ""
        )
        content = (
            "# Generated by `archmap init --from-analysis`\n"
            "# See https://github.com/Kaua-KGzin/ArchMAP for full documentation.\n\n"
            "[analysis]\n"
            f"{ignore_line}\n\n"
            "[architecture.rules]\n"
            f"{forbid_block}"
            '# allow  = ["controller -> service", "service -> repository"]\n\n'
            "[risks.layer_order]\n"
            f"# Derived from actual dependency direction (lower = more foundational).\n"
            f"{cycle_note}"
            f"{layer_block}\n"
        )
    else:
        content = (
            "# Generated by `archmap init`\n"
            "# See https://github.com/Kaua-KGzin/ArchMAP for full documentation.\n\n"
            "[analysis]\n"
            "# Directories to skip during analysis.\n"
            f"{ignore_line}\n\n"
            "[architecture.rules]\n"
            "# Define allowed and forbidden dependency directions between layers.\n"
            '# forbid = ["ui -> database", "controller -> repository"]\n'
            '# allow  = ["controller -> service", "service -> repository"]\n\n'
            "[risks.layer_order]\n"
            f"{layer_block}\n"
        )

    if args.dry_run:
        print(content, end="")
        return 0

    config_path.write_text(content, encoding="utf-8")
    print(f"[ok] Created {config_path}")
    print('[hint] Run "archmap analyze ." to verify your configuration.')
    return 0


def run_trace(args: argparse.Namespace) -> int:
    report = analyze_project(args.path, parallel=getattr(args, "parallel", None))
    announce_budget(report)
    result = trace_reachability(
        report,
        args.entrypoint,
        max_depth=getattr(args, "max_depth", None),
    )

    out_path = getattr(args, "out", None)
    if out_path or args.json:
        import json as _json
        payload = _json.dumps(result, indent=2)
        if out_path:
            Path(out_path).write_text(payload, encoding="utf-8")
            print(f"[info] Trace written to {out_path}")
            return 0
        print(payload)
        return 0

    print_trace_report(result, show_unreachable=getattr(args, "unreachable", False))
    return 0 if "error" not in result else 1


def run_advise(args: argparse.Namespace) -> int:
    report = analyze_project(args.path, parallel=getattr(args, "parallel", None))
    announce_budget(report)
    print(f"[info] Sending analysis to {args.provider}...")

    result = advise_architecture(
        report,
        provider=args.provider,
        model=getattr(args, "model", None),
        api_key=getattr(args, "api_key", None),
        base_url=getattr(args, "base_url", None),
        timeout=getattr(args, "timeout", 90),
    )

    if args.json:
        import json as _json
        print(_json.dumps(result, indent=2))
        return 0

    print_advise_report(result)
    return 0


def run_watch(args: argparse.Namespace) -> int:
    path = Path(args.path).resolve()
    interval = getattr(args, "interval", 2.0)

    print(f"[info] Watching for changes in {path} (interval: {interval}s)")
    print("[info] Press Ctrl+C to stop.")

    last_mtimes = _get_project_mtimes(path)
    last_report = analyze_project(path, parallel=getattr(args, "parallel", True))
    announce_budget(last_report)
    print_summary(last_report)

    try:
        while True:
            time.sleep(interval)
            current_mtimes = _get_project_mtimes(path)
            if current_mtimes != last_mtimes:
                print(f"\n[watch] {time.strftime('%H:%M:%S')} Change detected. Re-analyzing...")
                new_report = analyze_project(path, parallel=getattr(args, "parallel", True))
                announce_budget(new_report)
                _print_watch_diff(last_report, new_report)
                last_mtimes = current_mtimes
                last_report = new_report
    except KeyboardInterrupt:
        print("\n[info] Stopped watching.")
    return 0


def run_mcp(args: argparse.Namespace) -> int:
    from archmap.cli.mcp_server import run_mcp_server
    return run_mcp_server(getattr(args, "path", "."))


def _repo_path(args: argparse.Namespace) -> str:
    """The repository of ``diff``/``history``: positional path or ``--repo``, default ".".

    Every other command takes the project path positionally; these two only had
    ``--repo``, so ``archmap history .`` failed with "unrecognized arguments".
    """
    positional = getattr(args, "path", None)
    flag = getattr(args, "repo", None) or "."
    if positional and flag != "." and Path(positional).resolve() != Path(flag).resolve():
        raise SystemExit(f"[error] two repository paths given: {positional!r} and --repo {flag!r}")
    return positional or flag


def _fit_path(path: str, width: int) -> str:
    """``path`` in ``width`` characters, cut on the left so the file name survives.

    Cutting on the right printed "Archlab.Backend/Services/SaleService.c" and
    "Archlab.Backend/Migrations/PdvDbContex": the part that names the file went.
    """
    if len(path) <= width:
        return path
    return "…" + path[-(width - 1):]


def run_temporal(args: argparse.Namespace) -> int:
    from archmap.core.analyzer.temporal_analyzer import analyze_temporal_coupling

    result = analyze_temporal_coupling(
        args.path,
        min_commits=getattr(args, "min_commits", 2),
        top=getattr(args, "top", 20),
    )

    if getattr(args, "json", False):
        import json as _json
        print(_json.dumps(result, indent=2))
        return 0

    if "error" in result:
        print(f"[error] {result['error']}", file=sys.stderr)
        return 1

    pairs = result.get("pairs", [])
    print(
        f"\n  Temporal Coupling Analysis — {result['totalCommitsScanned']} commits scanned\n"
        f"  Showing top {len(pairs)} pairs (min co-changes: {result['minCommits']})\n"
    )
    if not pairs:
        print("  No significant temporal coupling detected.")
        return 0

    header = f"  {'File A':<40} {'File B':<40} {'Co-Changes':>10}  {'Strength':>8}"
    print(header)
    print("  " + "-" * (len(header) - 2))
    for p in pairs:
        a = _fit_path(p["fileA"], 38)
        b = _fit_path(p["fileB"], 38)
        print(f"  {a:<40} {b:<40} {p['coChanges']:>10}  {p['couplingStrength']:>8.3f}")

    print(f"\n  Total pairs with min {result['minCommits']} co-changes: {result['totalPairs']}")
    return 0


def _serve_watch_loop(state: ReportState) -> None:
    path = state.path
    last_mtimes = _get_project_mtimes(path)
    while True:
        time.sleep(2.0)
        try:
            current_mtimes = _get_project_mtimes(path)
            if current_mtimes != last_mtimes:
                print(f"[watch] {time.strftime('%H:%M:%S')} Change detected. Updating UI...")
                state.reanalyze()
                last_mtimes = current_mtimes
        except Exception as exc:  # noqa: BLE001
            print(f"[error] Watch re-analysis failed: {exc}")


def _derive_blueprint(report: dict[str, Any]) -> dict[str, Any]:
    nodes = report.get("nodes", [])

    dir_incoming: dict[str, int] = {}
    dir_outgoing: dict[str, int] = {}
    dir_files: dict[str, int] = {}

    for node in nodes:
        if node.get("type") != "file":
            continue
        fid = str(node.get("id", ""))
        parts = fid.split("/")
        dirname = parts[0] if len(parts) > 1 and parts[0] else "."
        dir_files[dirname] = dir_files.get(dirname, 0) + 1
        dir_incoming[dirname] = dir_incoming.get(dirname, 0) + int(node.get("incoming", 0))
        dir_outgoing[dirname] = dir_outgoing.get(dirname, 0) + int(node.get("outgoing", 0))

    def _score(d: str) -> float:
        total = dir_incoming.get(d, 0) + dir_outgoing.get(d, 0)
        return dir_outgoing.get(d, 0) / total if total > 0 else 0.5

    dirs = [
        d
        for d in dir_files
        if d not in KNOWN_INIT_IGNORE_DIRS and not d.startswith(".")
    ]
    dirs.sort(key=_score)

    layer_order = {d: i + 1 for i, d in enumerate(dirs)}

    forbidden_hints: list[str] = []
    for v in report.get("risks", {}).get("layer_violations", [])[:5]:
        source_layer = v.get("sourceLayer", "")
        target_layer = v.get("targetLayer", "")
        if source_layer and target_layer:
            forbidden_hints.append(f"{source_layer} -> {target_layer}")

    return {
        "layer_order": layer_order,
        "forbidden_hints": list(dict.fromkeys(forbidden_hints)),
        "cycle_count": int(report.get("metrics", {}).get("circularDependencyCount", 0)),
    }


def _render_layer_from_blueprint(layer_order: dict[str, int]) -> str:
    if not layer_order:
        return "# api = 1\n# core = 2\n# utils = 3"
    return "\n".join(
        f"{name} = {rank}"
        for name, rank in sorted(layer_order.items(), key=lambda x: x[1])
    )


def _render_forbid_hints(hints: list[str]) -> str:
    if not hints:
        return '# forbid = ["ui -> database", "controller -> repository"]\n'
    items = ", ".join(f'"{h}"' for h in hints)
    return f"forbid = [{items}]\n"


def _render_ignore_dirs(ignore_dirs: list[str]) -> str:
    if not ignore_dirs:
        return "ignore_dirs = []"
    ignore_list = ", ".join(f'"{directory}"' for directory in ignore_dirs)
    return f"ignore_dirs = [{ignore_list}]"


def _render_layer_suggestions(layer_candidates: list[str]) -> str:
    if layer_candidates:
        suggestions = "\n".join(
            f"# {candidate} = {index + 1}"
            for index, candidate in enumerate(layer_candidates[:12])
        )
    else:
        suggestions = "# api = 1\n# core = 2\n# utils = 3"

    return (
        "# Assign an integer rank to each layer (lower = more foundational).\n"
        f"{suggestions}"
    )


def _build_file_risk_payload(
    report: dict[str, Any],
    project_path: Path,
    target_path: str,
) -> dict[str, Any] | None:
    project_root = Path(report.get("projectRoot", project_path)).resolve()
    normalized_target = _normalize_target_id(project_root, target_path)
    node = next(
        (entry for entry in report.get("nodes", []) if entry.get("id") == normalized_target),
        None,
    )
    if not node or node.get("type") != "file":
        return None

    from archmap.core.analyzer.risk_analyzer import file_risk_scores

    # Not `top_risk_files`: it keeps 15 entries, and any other file came out as
    # "Risk score: 0, Signals: none" even when it sat in a cycle.
    risk_item = file_risk_scores(report).get(normalized_target, {})
    impact = node.get("impact", {})
    if impact.get("impactedFilesTruncated"):
        # `archmap risk --json` prints the payload verbatim: keep the full list.
        from archmap.core.analyzer.impact_analyzer import full_impacted_files

        impact = {
            **impact,
            "impactedFiles": full_impacted_files(report, normalized_target),
        }
        impact.pop("impactedFilesTruncated", None)
    return {
        "file": normalized_target,
        "incoming": int(node.get("incoming", 0)),
        "outgoing": int(node.get("outgoing", 0)),
        "isCircular": bool(node.get("isCircular", False)),
        "impact": impact,
        "riskScore": int(risk_item.get("riskScore", 0)),
        "signals": list(risk_item.get("signals", [])),
    }


def _normalize_target_id(project_root: Path, target_path: str) -> str:
    candidate = Path(target_path)
    if candidate.is_absolute():
        try:
            return normalize_file_id(candidate.resolve().relative_to(project_root).as_posix())
        except ValueError:
            return normalize_file_id(candidate.name)
    return normalize_file_id(target_path)


def _get_project_mtimes(path: Path) -> dict[str, float]:
    from archmap.utils.file_utils import discover_source_files

    files = discover_source_files(path)
    mtimes = {}
    for file_path in files:
        try:
            mtimes[str(file_path)] = file_path.stat().st_mtime
        except OSError:
            continue
    return mtimes


def _print_watch_diff(old: dict, new: dict) -> None:
    old_health = old.get("architecture", {}).get("health", {}).get("score", 0)
    new_health = new.get("architecture", {}).get("health", {}).get("score", 0)

    if old_health != new_health:
        delta = new_health - old_health
        sign = "+" if delta > 0 else ""
        print(f"  Health Score: {old_health/10:.1f} -> {new_health/10:.1f} ({sign}{delta/10:.1f})")

    old_cycles = len(old.get("cycles", []))
    new_cycles = len(new.get("cycles", []))
    if old_cycles != new_cycles:
        delta = new_cycles - old_cycles
        sign = "+" if delta > 0 else ""
        print(f"  Cycles: {old_cycles} -> {new_cycles} ({sign}{delta})")

    old_files = {node["id"] for node in old.get("nodes", []) if node.get("type") == "file"}
    new_files = {node["id"] for node in new.get("nodes", []) if node.get("type") == "file"}

    added = new_files - old_files
    removed = old_files - new_files
    if added:
        print(f"  Added: {len(added)} files")
    if removed:
        print(f"  Removed: {len(removed)} files")


def run_netscan(args: argparse.Namespace) -> int:
    print(
        "[warning] Only scan networks and hosts you own or are explicitly "
        "authorized to test. Unauthorized scanning may be illegal.",
        file=sys.stderr,
    )

    try:
        result = _scan_network(
            args.target,
            ports_spec=getattr(args, "ports", None),
            top_ports=getattr(args, "top_ports", None),
            discover_only=getattr(args, "discover_only", False),
            no_discover=getattr(args, "no_discover", False),
            fingerprint=getattr(args, "fingerprint", True),
            use_nmap=getattr(args, "use_nmap", None),
            nmap_args=getattr(args, "nmap_args", None),
            detect_os=getattr(args, "os_detection", False),
            scripts=getattr(args, "scripts", False),
            timeout=getattr(args, "timeout", 1.0),
            concurrency=getattr(args, "concurrency", 200),
        )
    except (ValueError, RuntimeError, OSError) as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1

    if result.get("engine") != "nmap":
        if getattr(args, "os_detection", False):
            print(
                "[warning] --os-detection ignored: OS fingerprinting needs the nmap engine.",
                file=sys.stderr,
            )
        if getattr(args, "scripts", False):
            print(
                "[warning] --scripts ignored: nmap script analysis needs the nmap engine.",
                file=sys.stderr,
            )

    if getattr(args, "out", None):
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(result, indent=2), encoding="utf-8")
        print(f"[info] Report written to {args.out}")

    _maybe_save_snapshot(args, result, kind="netscan")

    if getattr(args, "json", False):
        print(json.dumps(result, indent=2))
        return 0

    _print_netscan_report(result)
    return 0


def _maybe_save_snapshot(
    args: argparse.Namespace, result: dict[str, Any], *, kind: SnapshotKind
) -> None:
    """Persist the scan under `.archmap/network/` when `--snapshot` was passed.

    Opt-in rather than automatic: a scan writing files into the user's
    project by default would be a surprise, and only someone who wants
    `archmap network diff` history needs the store.
    """
    if not getattr(args, "snapshot", False):
        return

    project_root = getattr(args, "path", ".")
    try:
        path = save_snapshot(project_root, result, kind=kind)
    except OSError as exc:
        print(f"[warning] Could not save network snapshot: {exc}", file=sys.stderr)
        return
    print(f"[info] Snapshot saved to {path}", file=sys.stderr)


def _print_netscan_report(result: dict[str, Any]) -> None:
    hosts = result.get("hosts", [])
    engine = result.get("engine", "python")
    version = result.get("nmapVersion")
    scanned = result.get("hostsScanned")
    stats = result.get("stats") or {}

    engine_label = f"{engine} v{version}" if engine == "nmap" and version else engine

    print(f"\n  Network Scan — target: {result.get('target')} (engine: {engine_label})")
    summary_bits = []
    if scanned is not None:
        summary_bits.append(f"hosts probed: {scanned}")
    summary_bits.append(f"hosts up: {len(hosts)}")
    if stats.get("elapsedSeconds") is not None:
        summary_bits.append(f"nmap elapsed: {stats['elapsedSeconds']:.2f}s")
    summary_bits.append(f"duration: {result.get('durationSeconds', 0):.2f}s")
    print("  " + " | ".join(summary_bits) + "\n")

    if not hosts:
        print("  No live hosts found.")
        return

    discover_only = bool(result.get("discoverOnly"))
    total_open_ports = 0
    total_risky_ports = 0
    for host in hosts:
        opened, risky = _print_netscan_host(host, discover_only=discover_only)
        total_open_ports += opened
        total_risky_ports += risky

    summary = f"  Summary: {len(hosts)} host(s) up, {total_open_ports} open port(s) total"
    if total_risky_ports:
        summary += f", {total_risky_ports} high/critical-risk port(s) flagged"
    print(summary + ".\n")


def _print_netscan_host(host: dict[str, Any], *, discover_only: bool) -> tuple[int, int]:
    label = host["ip"]
    if host.get("hostname"):
        label = f"{host['ip']} ({host['hostname']})"
    status = str(host.get("status", "up")).upper()

    header = f"  {label} "
    print(header + "-" * max(2, 64 - len(header)) + f" {status}")

    if host.get("os"):
        print(f"    OS: {host['os']}")
    for script in host.get("scripts") or []:
        print(f"    [{script['id']}] {script['output']}")

    open_ports = host.get("openPorts", [])
    if not open_ports:
        msg = "port scan skipped (--discover-only)" if discover_only else "no open ports found"
        print(f"    ({msg})\n")
        return 0, 0

    col_header = f"    {'PORT':<10}{'STATE':<9}{'SERVICE':<17}{'INFO'}"
    print(col_header)
    print("    " + "-" * (len(col_header) - 4))
    risky_count = 0
    for port_info in open_ports:
        risky_count += _print_netscan_port(port_info)
    print()
    return len(open_ports), risky_count


def run_expose(args: argparse.Namespace) -> int:
    print(
        "[warning] Only scan networks and hosts you own or are explicitly "
        "authorized to test. Unauthorized scanning may be illegal.",
        file=sys.stderr,
    )

    try:
        scan_result = _scan_network(
            args.target,
            ports_spec=getattr(args, "ports", None),
            top_ports=getattr(args, "top_ports", None),
            discover_only=getattr(args, "discover_only", False),
            no_discover=getattr(args, "no_discover", False),
            fingerprint=getattr(args, "fingerprint", True),
            use_nmap=getattr(args, "use_nmap", None),
            nmap_args=getattr(args, "nmap_args", None),
            detect_os=getattr(args, "os_detection", False),
            scripts=getattr(args, "scripts", False),
            timeout=getattr(args, "timeout", 1.0),
            concurrency=getattr(args, "concurrency", 200),
        )
    except (ValueError, RuntimeError, OSError) as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1

    project_path = getattr(args, "path", ".")
    try:
        analysis_result = analyze_project(project_path)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1
    announce_budget(analysis_result)

    config = load_project_config(project_path)
    endpoint_refs = scan_endpoint_references(project_path, config)
    result = correlate_exposure(
        scan_result, analysis_result, endpoint_refs, config["network"]["rules"]
    )

    if getattr(args, "out", None):
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(result, indent=2), encoding="utf-8")
        print(f"[info] Report written to {args.out}")

    _maybe_save_snapshot(args, result, kind="expose")

    if getattr(args, "json", False):
        print(json.dumps(result, indent=2))
        return 0

    _print_expose_report(result)
    return 0


def run_network(args: argparse.Namespace) -> int:
    subcommand = getattr(args, "network_command", None)
    if subcommand == "list":
        return _run_network_list(args)
    if subcommand == "diff":
        return _run_network_diff(args)
    print(
        "[error] Missing subcommand — try `archmap network diff` or `archmap network list`.",
        file=sys.stderr,
    )
    return 1


def _run_network_list(args: argparse.Namespace) -> int:
    project_path = getattr(args, "path", ".")
    refs = list_snapshots(project_path)

    if getattr(args, "json", False):
        print(json.dumps(refs, indent=2))
        return 0

    if not refs:
        print(
            f"\n  No network snapshots in {snapshot_dir(project_path)}.\n"
            "  Capture one with `archmap expose <target> --snapshot`.\n"
        )
        return 0

    print(f"\n  Network snapshots — {snapshot_dir(project_path)} (newest first)\n")
    header = f"  {'#':<4}{'CAPTURED':<26}{'KIND':<10}{'TARGET'}"
    print(header)
    print("  " + "-" * (len(header) - 2))
    for index, ref in enumerate(refs):
        print(f"  {index:<4}{ref['capturedAt']:<26}{ref['kind']:<10}{ref['target']}")
    print()
    return 0


def _run_network_diff(args: argparse.Namespace) -> int:
    project_path = getattr(args, "path", ".")
    try:
        before = resolve_snapshot(project_path, args.snapshot_from)
        after = resolve_snapshot(project_path, args.snapshot_to)
    except (OSError, ValueError) as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1

    result = diff_network_snapshots(before, after)

    if getattr(args, "out", None):
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(result, indent=2), encoding="utf-8")
        print(f"[info] Report written to {args.out}", file=sys.stderr)

    if getattr(args, "json", False):
        print(json.dumps(result, indent=2))
    else:
        _print_network_diff(result)

    if getattr(args, "fail_on_new_ports", False) and result["summary"]["portsOpened"]:
        print(
            f"[error] {result['summary']['portsOpened']} new open port(s) since the "
            "baseline snapshot.",
            file=sys.stderr,
        )
        return 1
    return 0


def _format_observation(observation: dict[str, Any]) -> str:
    host = observation["host"]
    if observation.get("hostname"):
        host = f"{host} ({observation['hostname']})"
    label = f"{host} {observation['port']}/{observation['protocol']} {observation['service']}"
    risk = observation.get("riskLevel")
    if risk:
        label += f"  [{str(risk).upper()} RISK]"
    return label


def _print_network_diff(result: dict[str, Any]) -> None:
    summary = result["summary"]
    before = result["from"]
    after = result["to"]

    print(f"\n  Network Diff — {before['target']} → {after['target']}")
    print(f"  baseline: {before['capturedAt']} ({before['kind']})")
    print(f"  current:  {after['capturedAt']} ({after['kind']})\n")

    if not summary["changed"]:
        print("  No network changes between these two snapshots.\n")
        return

    sections: list[tuple[str, list[Any], Any]] = [
        ("Hosts appeared", result["hostsAppeared"], _format_host),
        ("Hosts disappeared", result["hostsDisappeared"], _format_host),
        ("Ports opened", result["portsOpened"], _format_observation),
        ("Ports closed", result["portsClosed"], _format_observation),
        ("Service changes", result["serviceChanges"], _format_field_change),
        ("Risk changes", result["riskChanges"], _format_field_change),
        ("New drift violations", result["driftViolationsNew"], _format_drift),
        ("Resolved drift violations", result["driftViolationsResolved"], _format_drift),
    ]

    for title, entries, formatter in sections:
        if not entries:
            continue
        print(f"  {title} ({len(entries)})")
        for entry in entries:
            print(f"    - {formatter(entry)}")
        print()


def _format_host(entry: dict[str, Any]) -> str:
    if entry.get("hostname"):
        return f"{entry['host']} ({entry['hostname']})"
    return str(entry["host"])


def _format_field_change(change: dict[str, Any]) -> str:
    return (
        f"{change['host']} {change['port']}/{change['protocol']}: "
        f"{change['field']} {change['from'] or 'none'} → {change['to'] or 'none'}"
    )


def _format_drift(violation: dict[str, Any]) -> str:
    return str(violation.get("message", f"{violation.get('source')} → {violation.get('target')}"))


def run_memory(args: argparse.Namespace) -> int:
    project_path = getattr(args, "path", ".")
    try:
        report = analyze_project(project_path, parallel=getattr(args, "parallel", None))
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1
    announce_budget(report, getattr(args, "quiet", False))

    network_snapshot = None
    if getattr(args, "network", True):
        network_snapshot = latest_snapshot(project_path)

    digest = generate_memory_digest(report, network_snapshot)

    if getattr(args, "print_only", False):
        print(digest, end="")
        return 0

    root = Path(project_path).resolve()
    out_arg = getattr(args, "out", None)
    out_path = Path(out_arg) if out_arg else root / DEFAULT_MEMORY_RELATIVE_PATH
    if not out_path.is_absolute():
        out_path = root / out_path

    existing = out_path.read_text(encoding="utf-8") if out_path.exists() else None
    quiet = getattr(args, "quiet", False)
    if not digest_changed(existing, digest):
        if not quiet:
            print(f"[ok] {out_path} already up to date.")
        return 0

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(digest, encoding="utf-8")
    if not quiet:
        print(f"[ok] Wrote {out_path}")
    return 0


def _print_expose_report(result: dict[str, Any]) -> None:
    findings = result.get("findings", [])
    summary = result.get("summary", {})

    print(f"\n  Exposure Report — target: {result.get('target')} vs {result.get('projectRoot')}")
    print(
        f"  open ports: {summary.get('openPorts', 0)} | "
        f"matched to code: {summary.get('matchedToCode', 0)} | "
        f"high/critical: {summary.get('highSeverity', 0)} | "
        f"drift violations: {summary.get('driftViolations', 0)}\n"
    )

    if not findings:
        print("  No open ports found.")
        return

    col_header = f"  {'HOST':<20}  {'PORT':<9}  {'SERVICE':<14}  {'CONF':<6}  {'SEVERITY'}"
    print(col_header)
    print("  " + "-" * (len(col_header) - 2))
    for finding in findings:
        host_label = finding.get("host") or "?"
        if finding.get("hostname"):
            host_label = f"{finding['host']} ({finding['hostname']})"
        port_label = f"{finding['port']}/{finding.get('protocol', 'tcp')}"
        severity = str(finding.get("severity", "info")).upper()
        confidence_label = f"{round(finding.get('confidence', 0.0) * 100)}%"

        service = finding.get("service", "unknown")
        print(
            f"  {host_label:<20}  {port_label:<9}  {service:<14}  "
            f"{confidence_label:<6}  {severity}"
        )

        network_risk = finding.get("networkRisk")
        if network_risk:
            print(f"      ! network: {network_risk['reason']}")

        for reason in finding.get("confidenceReasons", []):
            print(f"      confidence: {reason}")

        for match in finding.get("matchedPackages", []):
            print(
                f"      code: pkg:{match['package']} — {match['impactCount']} file(s) "
                f"depend on it (risk: {match['risk']})"
            )

        drift = finding.get("driftViolation")
        if drift:
            print(f"      ✗ drift: {drift['message']}")
    print()


def _print_netscan_port(port_info: dict[str, Any]) -> int:
    port_label = f"{port_info['port']}/{port_info.get('protocol', 'tcp')}"
    risk = port_info.get("risk")
    risk_tag = f"  [{risk['level'].upper()} RISK]" if risk else ""
    print(
        f"    {port_label:<10}"
        f"{port_info.get('state', 'open'):<9}"
        f"{port_info.get('service', 'unknown'):<17}"
        f"{port_info.get('banner') or ''}{risk_tag}"
    )
    if risk:
        print(f"        ! {risk['reason']}")
    for key, value in (port_info.get("details") or {}).items():
        print(f"        {key}: {value}")
    for script in port_info.get("scripts") or []:
        print(f"        [{script['id']}] {script['output']}")

    return 1 if risk and risk["level"] in ("high", "critical") else 0
