from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from archmap.exporters import (
    export_graph_as_cytoscape,
    export_graph_as_json,
    export_graph_as_mermaid,
    export_graph_as_sarif,
)


def announce_budget(report: dict[str, Any], quiet: bool = False, label: str | None = None) -> None:
    """One ``[budget] ...`` line on stderr per time-budget reduction in ``report``.

    Every CLI command that runs an analysis calls this, so no command reduces
    silently. Never on stdout (JSON output stays clean) and never with --quiet.
    ``label`` (e.g. a git ref for ``diff``) prefixes each line.
    """
    if quiet:
        return
    prefix = f"{label}: " if label else ""
    for finding in report.get("findings", []):
        if finding.get("category") == "budget_reduction":
            try:
                print(f"[budget] {prefix}{finding['message']}", file=sys.stderr)
            except (OSError, ValueError):
                return


def export_outputs(
    *,
    report: dict[str, Any],
    output_format: str,
    json_output: str,
    mermaid_output: str,
    cytoscape_output: str,
    include_cytoscape: bool,
    no_subgraphs: bool = False,
    sarif_output: str | None = None,
) -> dict:
    result: dict[str, str | None] = {
        "jsonPath": None, "mermaidPath": None, "cytoscapePath": None, "sarifPath": None
    }

    if output_format in {"json", "both"}:
        result["jsonPath"] = str(export_graph_as_json(report, json_output))
    if output_format in {"mermaid", "both"}:
        if no_subgraphs:
            mermaid_path = export_graph_as_mermaid(
                report,
                mermaid_output,
                no_subgraphs=True,
            )
        else:
            mermaid_path = export_graph_as_mermaid(report, mermaid_output)
        result["mermaidPath"] = str(mermaid_path)
    if include_cytoscape:
        result["cytoscapePath"] = str(export_graph_as_cytoscape(report, cytoscape_output))
    if sarif_output:
        result["sarifPath"] = str(export_graph_as_sarif(report, sarif_output))

    return result


_HEADINGS: dict[str, dict[str, str]] = {
    "en": {
        "reading": "Architectural reading", "summary": "Summary", "none": "No summary available.",
        "problems": "Problems", "steps": "Next steps", "project": "Project summary",
        "style": "Style", "layout": "Folder layout", "technical": "Technical view",
    },
    "pt": {
        "reading": "Leitura arquitetural", "summary": "Resumo", "none": "Sem resumo disponível.",
        "problems": "Problemas", "steps": "Próximos passos", "project": "Resumo do projeto",
        "style": "Estilo", "layout": "Organização das pastas", "technical": "Visão técnica",
    },
}


def print_human_insights(report: dict[str, Any], lang: str = "en") -> None:
    from archmap.core.analyzer.human_analyzer import analyze_human
    from archmap.i18n import normalize_lang

    lang = normalize_lang(lang)
    insights = report.get("insights")
    if not insights:
        return
    # Rendered from the report's data, not its stored text: a report cached by an
    # older version (or in another language) would otherwise print stale words.
    # A hand-built report with no analysis data keeps its own text.
    if any(key in report for key in ("cycles", "risks", "architecture")):
        insights = analyze_human(report, lang)
    words = _HEADINGS[lang]

    status = str(insights.get("status", "ok")).upper()
    print(f"\n[insight] {words['reading']}")
    print(f"Status: {status}")
    print(f"{words['summary']}: {insights.get('message', words['none'])}")

    problems = insights.get("problems") or []
    if problems:
        print(f"{words['problems']}:")
        for problem in problems:
            print(f"  - {problem}")

    actions = insights.get("actions") or []
    if actions:
        print(f"{words['steps']}:")
        for action in actions:
            print(f"  - {action}")


def print_project_explanation(report: dict[str, Any], lang: str = "en") -> None:
    from archmap.core.analyzer.project_explainer import explain_project
    from archmap.i18n import normalize_lang

    lang = normalize_lang(lang)
    explanation = report.get("explanation")
    if not explanation:
        return
    if report.get("nodes") is not None:  # same reason as in print_human_insights
        explanation = explain_project(report.get("nodes", []), report.get("edges", []), lang)
    words = _HEADINGS[lang]

    print(f"\n[explain] {words['project']}")
    # One style claim: the analyzer's (also printed as "Detected style"). The
    # explainer only reads folder names, so it is labelled as such.
    style = (report.get("architecture") or {}).get("detectedStyle") or {}
    if style.get("name"):
        print(f"{words['style']}: {style['name']}")
    print(f"{words['layout']}: {explanation.get('architecture', 'Custom')}")
    simple_text = str(explanation.get("simple", "")).strip()
    technical_text = str(explanation.get("technical", "")).strip()
    if simple_text:
        print(simple_text)
    if technical_text:
        print(f"{words['technical']}:")
        print(technical_text)


def print_impact_analysis(report: dict[str, Any], target_path: str, max_impacted: int = 15) -> None:
    from archmap.utils.file_utils import normalize_file_id

    target_id = normalize_file_id(target_path)
    nodes = report.get("nodes", [])
    target_node = next((node for node in nodes if node["id"] == target_id), None)

    if not target_node:
        print(f"[error] File not found in graph: {target_path}")
        return

    impact = target_node.get("impact", {})
    impacted_files = impact.get("impactedFiles", [])
    if impact.get("impactedFilesTruncated") and max_impacted > len(impacted_files):
        # The stored list is capped; only fetch the full one when more
        # entries are requested than it holds.
        from archmap.core.analyzer.impact_analyzer import full_impacted_files

        impacted_files = full_impacted_files(report, target_id)
    count = int(impact.get("impactCount", 0))
    risk = str(impact.get("risk", "low")).upper()

    print(f"\n[risk] Impact analysis for {target_id}")
    print(f"Change risk: {risk}")
    print(f"Potentially impacted files: {count}")
    if count <= 0:
        print("  - No downstream files were detected.")
        return

    for file_path in impacted_files[:max(0, max_impacted)]:
        print(f"  - {file_path}")
    if count > max_impacted:
        print(f"  - ... and {count - max_impacted} more files")


def print_risk_report(risk_payload: dict, max_impacted: int = 15) -> None:
    file_id = risk_payload.get("file", "")
    impact = risk_payload.get("impact", {})
    score = int(risk_payload.get("riskScore", 0))
    signals = risk_payload.get("signals", []) or []
    incoming = int(risk_payload.get("incoming", 0))
    outgoing = int(risk_payload.get("outgoing", 0))

    print(f"[risk] {file_id}")
    print(f"Risk score: {score}")
    print(f"Signals: {', '.join(signals) if signals else 'none'}")
    print(f"Incoming dependencies: {incoming}")
    print(f"Outgoing dependencies: {outgoing}")
    print(f"Blast radius: {impact.get('impactCount', 0)} file(s)")
    for file_path in impact.get("impactedFiles", [])[:max(0, max_impacted)]:
        print(f"  - {file_path}")


def print_simple_map(simple_map: dict[str, list[str]]) -> None:
    if not simple_map:
        print("[map] No cross-group dependencies detected.")
        return

    print("[map] Simple architecture view")
    for source, targets in simple_map.items():
        if not targets:
            print(f"{source}")
            continue
        print(f"{source} -> {', '.join(targets)}")


def print_improve_report(suggestions: dict) -> None:
    print("[improve] Automatic architecture suggestions")
    print(suggestions.get("summary", "No suggestions generated."))

    groups = suggestions.get("groups", [])
    if groups:
        print("Suggested groups:")
        for group in groups:
            print(f"  - /{group['name']} ({group['count']} file(s))")

    moves = suggestions.get("moves", [])
    if moves:
        print("Suggested file moves:")
        for move in moves[:12]:
            print(f"  - {move['source']} -> {move['target']}")
        if len(moves) > 12:
            print(f"  - ... and {len(moves) - 12} more moves")


def print_summary(report: dict[str, Any], summary_format: str = "text") -> None:
    if summary_format == "table":
        _print_summary_table(report)
    elif summary_format == "markdown":
        _print_summary_markdown(report)
    else:
        _print_summary_text(report)


def _build_summary_rows(report: dict[str, Any]) -> list[tuple[str, str]]:
    """Return (metric, value) pairs for all applicable summary fields."""
    metrics = report["metrics"]
    rows: list[tuple[str, str]] = [
        ("Files analyzed", str(metrics["filesAnalyzed"])),
        ("Dependencies", str(metrics["totalDependencies"])),
        ("Circular dependencies", str(metrics["circularDependencyCount"])),
    ]

    coupling = metrics.get("coupling", {})
    if coupling:
        instability_pct = round(float(coupling.get("averageInstability", 0.0)) * 100)
        rows.append(("Average instability", f"{instability_pct}%"))

    resolution_rate = float(metrics.get("resolutionRate", 1.0))
    rate_pct = round(resolution_rate * 100)
    unresolved_total = int(metrics.get("unresolvedImportsTotal", 0))
    res_suffix = f" ({unresolved_total} unresolved)" if unresolved_total else ""
    rows.append(("Import resolution", f"{rate_pct}%{res_suffix}"))
    quality = metrics.get("analysisQuality")
    if quality:
        rows.append((
            "Analysis confidence",
            f"{round(float(quality.get('confidence', 1.0)) * 100)}% "
            f"({quality.get('filesParsed', 0)}/{quality.get('filesDiscovered', 0)} files parsed)",
        ))

    architecture = report.get("architecture", {})
    health = architecture.get("health", {})
    style = architecture.get("detectedStyle", {})
    rule_violations = architecture.get("ruleViolations", [])
    active_rules = architecture.get("activeRules", {})

    if health:
        rows.append((
            "Architecture health",
            f"{health.get('score', 0)}/100 ({health.get('grade', '?')})",
        ))
    if style:
        confidence = round(float(style.get("confidence", 0.0)) * 100)
        rows.append(("Detected style", f"{style.get('name', 'unknown')} ({confidence}%)"))

    configured_rules = len(active_rules.get("forbid", [])) + len(active_rules.get("allow", []))
    if configured_rules:
        rows.append(("Custom rules configured", str(configured_rules)))
    if rule_violations:
        rows.append(("Rule violations", str(len(rule_violations))))

    return rows


def _print_summary_text(report: dict[str, Any]) -> None:
    metrics = report["metrics"]
    print(f"[ok] {metrics['filesAnalyzed']} files analyzed")
    print(f"[ok] {metrics['totalDependencies']} dependencies detected")
    print(f"[ok] {metrics['circularDependencyCount']} circular dependencies detected")
    coupling = metrics.get("coupling", {})
    if coupling:
        print(
            "[ok] Average instability "
            f"{round(float(coupling.get('averageInstability', 0.0)) * 100)}%"
        )
    resolution_rate = float(metrics.get("resolutionRate", 1.0))
    rate_pct = round(resolution_rate * 100)
    unresolved_total = int(metrics.get("unresolvedImportsTotal", 0))
    if rate_pct < 70:
        print(
            f"[warn] Import resolution rate {rate_pct}% "
            f"— {unresolved_total} import(s) could not be resolved"
        )
    else:
        suffix = f" ({unresolved_total} unresolved)" if unresolved_total else ""
        print(f"[ok] Import resolution rate {rate_pct}%{suffix}")
    quality = metrics.get("analysisQuality")
    if quality:
        confidence_pct = round(float(quality.get("confidence", 1.0)) * 100)
        tag = "[ok]" if quality.get("confidenceLevel") == "high" else "[warn]"
        print(
            f"{tag} Analysis confidence {confidence_pct}% "
            f"({quality.get('filesParsed', 0)}/{quality.get('filesDiscovered', 0)} files parsed)"
        )
        for warning in quality.get("warnings", []):
            print(f"[warn] {warning}")
    vendored = int(metrics.get("vendoredFiles", 0) or 0)
    if vendored:
        print(f"[info] {vendored} vendored third-party file(s) kept in the graph, "
              "excluded from risk ranking")

    architecture = report.get("architecture", {})
    health = architecture.get("health", {})
    style = architecture.get("detectedStyle", {})
    rule_violations = architecture.get("ruleViolations", [])
    active_rules = architecture.get("activeRules", {})
    if health:
        print(
            f"[ok] Architecture health {health.get('score', 0)}/100 "
            f"({health.get('grade', '?')})"
        )
    if style:
        confidence = round(float(style.get("confidence", 0.0)) * 100)
        print(f"[ok] Detected style: {style.get('name', 'unknown')} ({confidence}% confidence)")
    configured_rules = len(active_rules.get("forbid", [])) + len(active_rules.get("allow", []))
    if configured_rules:
        print(f"[ok] {configured_rules} custom architecture rules configured")
    if rule_violations:
        print(f"[warn] {len(rule_violations)} custom architecture rule violations detected")


def _print_summary_table(report: dict[str, Any]) -> None:
    rows = _build_summary_rows(report)
    col1 = max(len(r[0]) for r in rows)
    col2 = max(len(r[1]) for r in rows)
    sep = f"{'─' * (col1 + 2)}{'─' * (col2 + 2)}"
    print(sep)
    print(f"{'Metric':<{col1}}  {'Value':<{col2}}")
    print(sep)
    for metric, value in rows:
        print(f"{metric:<{col1}}  {value:<{col2}}")
    print(sep)


def _print_summary_markdown(report: dict[str, Any]) -> None:
    rows = _build_summary_rows(report)
    col1 = max(len("Metric"), max(len(r[0]) for r in rows))
    col2 = max(len("Value"), max(len(r[1]) for r in rows))
    print(f"| {'Metric':<{col1}} | {'Value':<{col2}} |")
    print(f"| {'-' * col1} | {'-' * col2} |")
    for metric, value in rows:
        print(f"| {metric:<{col1}} | {value:<{col2}} |")


def print_top_complexity(report: dict[str, Any], limit: int) -> None:
    if limit <= 0:
        return

    top_complexity = report["metrics"]["complexity"][:limit]
    if not top_complexity:
        return

    print("Top complexity (imports/dependents):")
    for item in top_complexity:
        score = round(float(item["score"]) * 100)
        instability = round(float(item.get("instability", 0.0)) * 100)
        dependents = int(item.get("dependents", 0))
        total_connections = int(item.get("totalConnections", item["imports"] + dependents))
        print(
            f"  - {item['file']}: {item['imports']} imports, "
            f"{dependents} dependents, {total_connections} total, "
            f"{instability}% instability ({score}% score)"
        )


def print_top_risks(report: dict[str, Any], limit: int) -> None:
    if limit <= 0:
        return

    top_risks = report.get("risks", {}).get("top_risk_files", [])[:limit]
    if not top_risks:
        return

    print("Top risk files:")
    for item in top_risks:
        signals = ", ".join(item.get("signals", [])) or "none"
        print(f"  - {item['file']}: score {item['riskScore']} ({signals})")


def print_unresolved_imports(report: dict[str, Any], limit: int = 20) -> None:
    metrics = report.get("metrics", {})
    unresolved = metrics.get("unresolvedImports", [])
    total = int(metrics.get("unresolvedImportsTotal", len(unresolved)))
    if not unresolved:
        return

    shown = unresolved[:max(0, limit)]
    print(f"\n[unresolved] {total} import(s) could not be resolved:")
    for item in shown:
        print(f"  {item['file']}  →  {item['import']}")
    if total > limit:
        print(f"  … and {total - limit} more (use --show-unresolved=all to see all)")


def print_export_summary(export_result: dict) -> None:
    if export_result["jsonPath"]:
        print(f"[info] JSON report exported to {export_result['jsonPath']}")
    if export_result["mermaidPath"]:
        print(f"[info] Mermaid graph exported to {export_result['mermaidPath']}")
    if export_result["cytoscapePath"]:
        print(f"[info] Cytoscape data exported to {export_result['cytoscapePath']}")
    if export_result.get("sarifPath"):
        print(f"[info] SARIF report exported to {export_result['sarifPath']}")


def evaluate_quality_gates(report: dict[str, Any], args: argparse.Namespace) -> list[str]:
    metrics = report.get("metrics", {})
    risks = report.get("risks", {})
    architecture = report.get("architecture", {})

    cycle_count = int(metrics.get("circularDependencyCount", 0))
    layer_count = len(risks.get("layer_violations", []))
    god_count = len(risks.get("god_modules", []))
    explosion_count = len(risks.get("dependency_explosions", []))
    custom_rule_count = len(architecture.get("ruleViolations", []))
    health_score = int(architecture.get("health", {}).get("score", 100))

    failures: list[str] = []
    if args.fail_on_cycles and cycle_count > 0:
        failures.append(f"cycle gate failed: {cycle_count} circular dependencies found")
    if args.fail_on_layer_violations and layer_count > 0:
        failures.append(f"layer gate failed: {layer_count} layer violations found")
    if args.fail_on_god_modules and god_count > 0:
        failures.append(f"god-module gate failed: {god_count} god modules found")
    if args.fail_on_dependency_explosions and explosion_count > 0:
        failures.append(
            f"dependency-explosion gate failed: {explosion_count} dependency explosions found"
        )
    if getattr(args, "fail_on_custom_rules", False) and custom_rule_count > 0:
        failures.append(
            "custom-rule gate failed: "
            f"{custom_rule_count} custom architecture rule violations found"
        )
    if args.fail_on_risks and (
        cycle_count > 0
        or layer_count > 0
        or god_count > 0
        or explosion_count > 0
        or custom_rule_count > 0
    ):
        failures.append(
            "risk gate failed: detected cycles/layer violations/god modules/"
            "dependency explosions/custom rule violations"
        )
    if getattr(args, "min_health", None) is not None and health_score < int(args.min_health):
        failures.append(
            "health gate failed: "
            f"architecture health {health_score} is below {int(args.min_health)}"
        )

    min_rate = getattr(args, "min_resolution_rate", None)
    if min_rate is not None:
        resolution_rate = float(metrics.get("resolutionRate", 1.0))
        rate_pct = round(resolution_rate * 100)
        if rate_pct < int(min_rate):
            failures.append(
                f"resolution-rate gate failed: "
                f"import resolution {rate_pct}% is below {int(min_rate)}%"
            )

    quality = metrics.get("analysisQuality", {})
    min_coverage = getattr(args, "min_coverage", None)
    if min_coverage is not None:
        coverage_pct = round(float(quality.get("coverage", 1.0)) * 100)
        if coverage_pct < int(min_coverage):
            failures.append(
                f"coverage gate failed: {coverage_pct}% of source files parsed, "
                f"below {int(min_coverage)}%"
            )
    max_parse_failures = getattr(args, "max_parse_failures", None)
    if max_parse_failures is not None:
        parse_failures = int(quality.get("parseFailureCount", 0))
        if parse_failures > int(max_parse_failures):
            failures.append(
                f"parse-failure gate failed: {parse_failures} file(s) failed to parse "
                f"(limit {int(max_parse_failures)})"
            )

    if getattr(args, "fail_on_budget_violations", False):
        budget_failures = _evaluate_budget_violations(report, args)
        failures.extend(budget_failures)

    return failures


def _evaluate_budget_violations(report: dict[str, Any], args: argparse.Namespace) -> list[str]:
    """Check per-file coupling budgets from args (CLI overrides) or from the config."""
    nodes = report.get("nodes", [])
    failures: list[str] = []

    max_out = getattr(args, "max_outgoing_per_file", None)
    max_in = getattr(args, "max_incoming_per_file", None)

    # Fall back to budgets stored in the report if args don't carry them.
    config_budgets = report.get("_configBudgets", {})
    if max_out is None:
        max_out = config_budgets.get("max_outgoing_per_file")
    if max_in is None:
        max_in = config_budgets.get("max_incoming_per_file")

    violators: list[str] = []
    for node in nodes:
        if node.get("type") != "file":
            continue
        outgoing = int(node.get("outgoing", 0))
        incoming = int(node.get("incoming", 0))
        if max_out is not None and outgoing > int(max_out):
            violators.append(
                f"  {node['id']}: {outgoing} outgoing (limit {max_out})"
            )
        elif max_in is not None and incoming > int(max_in):
            violators.append(
                f"  {node['id']}: {incoming} incoming (limit {max_in})"
            )

    if violators:
        failures.append(
            f"budget gate failed: {len(violators)} file(s) exceed coupling limits\n"
            + "\n".join(violators[:10])
            + ("\n  … and more" if len(violators) > 10 else "")
        )
    return failures


def format_diff_output(base_ref: str, head_ref: str, diff_result: dict) -> str:
    edge_delta = diff_result["edges"]["delta"]
    cycle_delta = diff_result["cycles"]["delta"]
    complexity_delta_percent = diff_result["complexity"]["deltaPercent"]
    risk_summary = diff_result["riskSummary"]
    architecture_summary = diff_result.get("architecture", {})

    lines = [
        f"Comparing {base_ref} -> {head_ref}",
        f"{signed(edge_delta)} dependencies",
        f"{signed(cycle_delta)} circular dependencies",
        f"complexity {signed_float(complexity_delta_percent)}%",
        f"health {signed(int(architecture_summary.get('healthDelta', 0)))}",
        f"{signed(risk_summary['layerViolationsDelta'])} layer violations",
        f"{signed(risk_summary['godModulesDelta'])} god modules",
        f"{signed(risk_summary['dependencyExplosionsDelta'])} dependency explosions",
        f"{signed(int(architecture_summary.get('ruleViolationsDelta', 0)))} custom rule violations",
    ]
    if architecture_summary.get("styleChanged"):
        lines.append(
            "style "
            f"{architecture_summary.get('baseStyle', 'unknown')} -> "
            f"{architecture_summary.get('headStyle', 'unknown')}"
        )

    file_summary = diff_result.get("files", {})
    file_delta = int(file_summary.get("delta", 0))
    added_files = file_summary.get("added", [])
    removed_files = file_summary.get("removed", [])
    changed_files = file_summary.get("changed", [])

    if file_delta or added_files or removed_files or changed_files:
        lines.append(f"{signed(file_delta)} files")

    if changed_files:
        lines.append("Top file deltas:")
        for item in changed_files[:5]:
            lines.append(
                "  - "
                f"{item['file']}: "
                f"out {signed(int(item['outgoingDelta']))}, "
                f"in {signed(int(item['incomingDelta']))}, "
                f"complexity {signed_float(float(item['complexityDelta']) * 100)}%, "
                f"risk {signed(int(item['riskScoreDelta']))}"
            )
    return "\n".join(lines)


def print_diff_output(
    base_ref: str,
    head_ref: str,
    diff_result: dict,
    as_json: bool = False,
) -> None:
    if as_json:
        print(json.dumps(diff_result, indent=2))
        return

    print(format_diff_output(base_ref, head_ref, diff_result))


def print_history_output(history: dict, as_json: bool = False) -> None:
    if as_json:
        print(json.dumps(history, indent=2))
        return

    snapshots = history.get("snapshots", [])
    trend = history.get("trend", {})
    cycles = history.get("cycles", [])
    hotspots = history.get("hotspots", [])

    print(
        "History window: "
        f"{history.get('windowSize', 0)} snapshot(s) "
        f"from {history.get('ref', 'HEAD')}"
    )
    if snapshots:
        first = snapshots[0]
        last = snapshots[-1]
        print(
            f"Health {first['health']} -> {last['health']} "
            f"({signed(int(trend.get('healthDelta', 0)))})"
        )
        print(
            f"Cycles {first['cycles']} -> {last['cycles']} "
            f"({signed(int(trend.get('cycleDelta', 0)))})"
        )
        print(
            f"Dependencies {first['dependencies']} -> {last['dependencies']} "
            f"({signed(int(trend.get('dependencyDelta', 0)))})"
        )
        print(
            "Instability "
            f"{signed_float(float(trend.get('instabilityDeltaPercent', 0.0)))}%"
        )
        if trend.get("styleChanged"):
            print(
                "Style "
                f"{trend.get('fromStyle', 'unknown')} -> {trend.get('toStyle', 'unknown')}"
            )

    if cycles:
        print("Current cycle origins:")
        for item in cycles[:5]:
            introduced = item.get("introducedIn", {})
            owner = item.get("suspectedOwner", {})
            print(
                "  - "
                f"{' -> '.join(item.get('cycle', []))}: "
                f"introduced in {introduced.get('shortCommit', '?')} "
                f"({introduced.get('subject', 'unknown')})"
            )
            if owner:
                print(
                    "    "
                    f"last touched by {owner.get('author', 'unknown')} on "
                    f"{owner.get('file', 'unknown')} "
                    f"[{owner.get('shortCommit', '?')}]"
                )

    if hotspots:
        print("Architectural hotspots:")
        for hotspot in hotspots[:5]:
            touched = hotspot.get("lastTouched", {}) or {}
            signals = ", ".join(hotspot.get("signals", [])) or "none"
            print(
                "  - "
                f"{hotspot.get('file')}: score {hotspot.get('riskScore', 0)} "
                f"({signals})"
            )
            if touched:
                print(
                    "    "
                    f"last touched by {touched.get('author', 'unknown')} "
                    f"[{touched.get('shortCommit', '?')}]"
                )


def print_trace_report(result: dict, show_unreachable: bool = False) -> None:
    if "error" in result:
        print(f"[error] {result['error']}")
        return

    entry = result.get("entrypoint", "")
    reachable_count = int(result.get("reachableCount", 0))
    unreachable_count = int(result.get("unreachableCount", 0))
    total = int(result.get("totalFiles", 0))
    coverage = float(result.get("coveragePercent", 0.0))

    print(f"[trace] From: {entry}")
    print(f"Reachable: {reachable_count}/{total} files ({coverage:.1f}% coverage)")

    reachable = result.get("reachable", [])
    if reachable:
        print("Dependency tree:")
        for item in reachable:
            indent = "  " * int(item.get("depth", 0))
            depth_marker = "" if item["depth"] == 0 else "- "
            print(f"{indent}{depth_marker}{item['file']}")

    if show_unreachable and unreachable_count > 0:
        print(f"\nUnreachable ({unreachable_count}):")
        for file_path in result.get("unreachable", []):
            print(f"  - {file_path}")


def print_advise_report(result: dict) -> None:
    provider = result.get("provider", "?")
    model = result.get("model", "?")
    advice = result.get("advice", "No advice returned.")
    usage = result.get("usage", {})

    print(f"\n[advise] Architectural advice from {provider}/{model}")
    print(advice)

    if usage:
        in_tokens = usage.get("input_tokens", usage.get("prompt_tokens", 0))
        out_tokens = usage.get("output_tokens", usage.get("completion_tokens", 0))
        if in_tokens or out_tokens:
            print(f"\n[info] Tokens used: {in_tokens} in / {out_tokens} out")


def signed(value: int) -> str:
    return f"{value:+d}"


def signed_float(value: float) -> str:
    return f"{value:+.2f}"
