from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from archmap.core.analyzer.architecture_analyzer import analyze_architecture
from archmap.core.analyzer.centrality import (
    betweenness_centrality,
    build_centrality_findings,
    summarize_centrality,
)
from archmap.core.analyzer.complexity_analyzer import (
    annotate_nodes_with_complexity,
    summarize_complexity,
    summarize_coupling,
    summarize_critical_files,
)
from archmap.core.analyzer.cycle_detector import enrich_cycles, find_circular_dependencies
from archmap.core.analyzer.entity_cycles import mark_cycle_kinds
from archmap.core.analyzer.findings import build_code_findings, finding_key
from archmap.core.analyzer.human_analyzer import analyze_human
from archmap.core.analyzer.impact_analyzer import calculate_all_impacts
from archmap.core.analyzer.project_explainer import explain_project
from archmap.core.analyzer.quality import build_analysis_quality, build_quality_findings
from archmap.core.analyzer.risk_analyzer import detect_architectural_risks
from archmap.core.analyzer.test_mapping import (
    build_test_findings,
    build_test_mapping,
    is_test_file,
    summarize_test_mapping,
)
from archmap.core.perf.budget import CENTRALITY_REDUCED_SAMPLES, Budget
from archmap.core.perf.estimate import projected_stage_seconds
from archmap.core.perf.timing import StageTimer
from archmap.types import ImpactResult
from archmap.utils.file_utils import is_vendored_path


def analyze_graph(
    graph: dict,
    layer_order: dict[str, int] | None = None,
    forbidden_rules: list[str] | None = None,
    allowed_rules: list[str] | None = None,
    timer: StageTimer | None = None,
    budget: Budget | None = None,
) -> dict:
    timer = timer if timer is not None else StageTimer()
    # Only a budget with a limit can reduce anything; ``None``/``0`` runs in full.
    active = budget if budget is not None and budget.active else None
    file_nodes = [node for node in graph["nodes"] if node.get("type") == "file"]
    for node in file_nodes:
        if is_vendored_path(node["id"]):
            node["vendored"] = True
    file_node_ids = [node["id"] for node in file_nodes]
    file_node_set = set(file_node_ids)
    adjacency = _build_file_adjacency(file_node_ids, graph["edges"], file_node_set)

    with timer.stage("cycles"):
        cycles = find_circular_dependencies(file_node_ids, adjacency)
    cycle_membership = _build_cycle_membership(cycles)
    nodes = annotate_nodes_with_complexity(graph["nodes"], cycle_membership)
    edges = _annotate_edges(graph["edges"], cycle_membership)

    with timer.stage("impact"):
        impacts = calculate_all_impacts(
            [node["id"] for node in nodes],
            edges,
            should_stop=active.exhausted if active is not None else None,
        )
        for node in nodes:
            node["impact"] = impacts[node["id"]]
    if active is not None:
        _record_impact_reduction(active, impacts.values())

    incoming_counts = {node["id"]: int(node.get("incoming", 0)) for node in nodes}
    enriched = enrich_cycles(cycles, adjacency, incoming_counts)
    entity_cycle_count = mark_cycle_kinds(enriched, adjacency, graph.get("projectRoot"))

    import_stats = graph.get("importStats", {})
    _total_i = int(import_stats.get("total", 0))
    _resolved_i = int(import_stats.get("resolved", 0))
    resolution_rate = round(min(_resolved_i / _total_i, 1.0), 3) if _total_i > 0 else 1.0
    # Cap unresolved list at 200 entries to keep the report payload manageable.
    _unresolved_raw: list[dict] = import_stats.get("unresolved", [])
    unresolved_imports = _unresolved_raw[:200]

    metrics = {
        "filesAnalyzed": len(file_nodes),
        "vendoredFiles": sum(1 for node in file_nodes if node.get("vendored")),
        "totalDependencies": len(graph["edges"]),
        "externalDependencies": len([node for node in nodes if node.get("type") == "package"]),
        "circularDependencyCount": len(cycles),
        "entityCycleCount": entity_cycle_count,
        "resolutionRate": resolution_rate,
        "unresolvedImports": unresolved_imports,
        "unresolvedImportsTotal": len(_unresolved_raw),
        "complexity": summarize_complexity(nodes),
        "coupling": summarize_coupling(nodes),
        "criticalFiles": summarize_critical_files(nodes),
    }

    with timer.stage("risk"):
        risks = detect_architectural_risks(nodes, edges, cycles, layer_order=layer_order)
        architecture = analyze_architecture(
            nodes,
            edges,
            cycles,
            risks,
            layer_order=layer_order,
            forbidden_rules=forbidden_rules,
            allowed_rules=allowed_rules,
            entity_cycle_count=entity_cycle_count,
        )
    metrics["architectureHealthScore"] = architecture["health"]["score"]
    metrics["architectureStyle"] = architecture["detectedStyle"]["name"]
    metrics["architectureRuleViolations"] = len(architecture["ruleViolations"])
    quality = build_analysis_quality(graph.get("diagnostics"), graph.get("parsedFiles", []))
    metrics["analysisQuality"] = quality

    with timer.stage("testMapping"):
        test_mapping, test_file_count = _map_tests(graph, file_node_ids, edges)
        for node in nodes:
            if node["id"] in test_mapping:
                node["testedBy"] = test_mapping[node["id"]]
        metrics["testMapping"] = summarize_test_mapping(test_mapping, test_file_count)

    with timer.stage("centrality"):
        measured = {**quality.get("timingsMs", {}), **timer.as_dict()}
        betweenness, centrality_meta = _run_centrality(
            file_node_ids,
            [(e["source"], e["target"]) for e in edges if e.get("target") in file_node_set],
            active,
            measured,
        )
        for node in nodes:
            if node["id"] in betweenness:
                node["betweenness"] = round(betweenness[node["id"]], 6)
        metrics["centrality"] = summarize_centrality(betweenness, centrality_meta)

    if active is not None:
        quality["budget"] = active.describe()
        quality["reductions"] = list(active.reductions)

    with timer.stage("findings"):
        findings = build_code_findings(enriched, risks, architecture)
        findings.extend(build_quality_findings(quality))
        findings.extend(build_test_findings(test_mapping, risks, test_file_count))
        findings.extend(build_centrality_findings(betweenness, centrality_meta))
        for finding in findings:
            finding["key"] = finding_key(finding)

    # Stage timings join the parse-phase ones already in the quality block.
    quality["timingsMs"] = {**quality.get("timingsMs", {}), **timer.as_dict()}

    return {
        "projectRoot": graph["projectRoot"],
        "nodes": nodes,
        "edges": edges,
        "metrics": metrics,
        "cycles": cycles,
        "cycleDetails": enriched,
        "risks": risks,
        "architecture": architecture,
        "findings": findings,
        "insights": analyze_human(
            {
                "metrics": metrics,
                "architecture": architecture,
                "cycles": cycles,
                "risks": risks,
            }
        ),
        "explanation": explain_project(nodes, edges),
    }


def _record_impact_reduction(budget: Budget, impacts: Iterable[ImpactResult]) -> None:
    dropped = sum(1 for r in impacts if r["impactCount"] and not r["impactedFiles"])
    if dropped:
        budget.record(
            "impact",
            "exhausted",
            f"impacted-file lists left out for {dropped} node(s) after the budget ran out "
            "(impactedFilesTruncated); impactCount and risk stay exact",
        )


def _run_centrality(
    file_node_ids: list[str],
    edges: list[tuple[str, str]],
    budget: Budget | None,
    measured_ms: dict[str, float],
) -> tuple[dict[str, float], dict[str, Any]]:
    """Betweenness, reduced when a time budget says it does not fit."""
    if budget is None:
        return betweenness_centrality(file_node_ids, edges)
    n = len(set(file_node_ids))
    if budget.exhausted():
        budget.record(
            "centrality",
            "exhausted",
            "skipped because the budget was used up before it started "
            "(no betweenness scores or GRAPH-* bottleneck findings)",
        )
        return {}, {"method": "skipped", "nodes": n, "connectedPairs": 0}

    expected = projected_stage_seconds(measured_ms)["centrality"]
    remaining = budget.remaining() or 0.0
    sampled = n > CENTRALITY_REDUCED_SAMPLES and not budget.allows("centrality", expected)
    limits = (
        {"exact_limit": CENTRALITY_REDUCED_SAMPLES, "samples": CENTRALITY_REDUCED_SAMPLES}
        if sampled
        else {}
    )
    scores, meta = betweenness_centrality(
        file_node_ids, edges, should_stop=budget.exhausted, **limits
    )
    if meta.get("stoppedEarly") and not meta.get("sourcesProcessed"):
        # Nothing was computed: that is a skip, not an early stop.
        budget.record(
            "centrality",
            "exhausted",
            "skipped because the budget ran out before the first source file "
            "(no betweenness scores or GRAPH-* bottleneck findings)",
        )
        return {}, {"method": "skipped", "nodes": n, "connectedPairs": 0}
    details: list[str] = []
    if sampled:
        details.append(
            f"ran on a {CENTRALITY_REDUCED_SAMPLES}-file sample of {n} files "
            f"(projected {expected:.2f} s, {remaining:.2f} s left)"
        )
    if meta.get("stoppedEarly"):
        details.append(
            f"stopped after {meta['sourcesProcessed']} source file(s) when the budget ran out "
            "(partial scores; no GRAPH-* bottleneck findings)"
        )
    if details:
        budget.record("centrality", "projected" if sampled else "exhausted", "; ".join(details))
    return scores, meta


def _map_tests(
    graph: dict, file_node_ids: list[str], edges: list[dict]
) -> tuple[dict[str, list[str]], int]:
    """Tests from both places they live: outside the graph (``testFiles``,
    from ignored ``tests/`` dirs) and inside it (``foo.spec.ts`` next to
    ``foo.ts``, Maven ``src/test/java``), whose import edges are graph edges.
    """
    file_set = set(file_node_ids)
    test_deps: dict[str, list[str]] = {
        t["id"]: list(t.get("dependencies", [])) for t in graph.get("testFiles", [])
    }
    for fid in file_node_ids:
        if is_test_file(fid):
            test_deps.setdefault(fid, [])
    for edge in edges:
        source, target = edge.get("source"), edge.get("target")
        if source in test_deps and target in file_set:
            test_deps[source].append(target)
    return build_test_mapping(file_node_ids, test_deps), len(test_deps)


def _build_file_adjacency(
    file_node_ids: list[str], edges: list[dict], file_node_set: set[str]
) -> dict[str, list[str]]:
    adjacency: dict[str, list[str]] = {node_id: [] for node_id in file_node_ids}

    for edge in edges:
        source = edge["source"]
        target = edge["target"]
        if source not in file_node_set or target not in file_node_set:
            continue
        adjacency[source].append(target)

    return adjacency


def _build_cycle_membership(cycles: list[list[str]]) -> dict[str, int]:
    membership: dict[str, int] = {}
    for index, cycle in enumerate(cycles):
        for node_id in cycle:
            membership[node_id] = index
    return membership


def _annotate_edges(edges: list[dict], cycle_membership: dict[str, int]) -> list[dict]:
    annotated = []
    for edge in edges:
        source = edge["source"]
        target = edge["target"]
        is_circular = (
            source in cycle_membership
            and target in cycle_membership
            and cycle_membership[source] == cycle_membership[target]
        )
        annotated.append(
            {
                **edge,
                "isCircular": is_circular,
            }
        )
    return annotated
