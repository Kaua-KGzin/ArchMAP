from __future__ import annotations

from collections import defaultdict

from archmap.utils.file_utils import normalize_file_id

# Absolute floors, the same for every project. A per-project percentile flagged
# the top decile of any codebase by construction, so the health penalties for
# god modules and explosions were always spent on projects past ~40 files.
GOD_MODULE_MIN_OUTGOING = 20
EXPLOSION_MIN_CONNECTIONS = 30
# A file whose dependencies are nearly all incoming (out / (in + out) at or
# below this) is a stable abstraction: fan-in is what it is for, not a risk.
STABLE_MAX_INSTABILITY = 0.1

LAYER_ORDER = {
    "cli": 5,
    "web-ui": 5,
    "api": 5,
    "interface": 5,
    "app": 4,
    "application": 4,
    "core": 3,
    "domain": 3,
    "exporters": 2,
    "adapters": 2,
    "infra": 2,
    "utils": 1,
    "shared": 1,
}


def build_layer_order(custom: dict[str, int] | None = None) -> dict[str, int]:
    merged = dict(LAYER_ORDER)
    if custom:
        merged.update(custom)
    return merged


def detect_architectural_risks(
    nodes: list[dict],
    edges: list[dict],
    cycles: list[list[str]],
    layer_order: dict[str, int] | None = None,
) -> dict:
    active_layer_order = build_layer_order(layer_order)
    all_file_nodes = [node for node in nodes if node.get("type") == "file"]
    file_ids = {node["id"] for node in all_file_nodes}
    # Vendored third-party code is not the project's to refactor: it stays in
    # the graph (and in layer checks) but is not ranked or used for thresholds.
    file_nodes = [node for node in all_file_nodes if not node.get("vendored")]

    god_threshold = GOD_MODULE_MIN_OUTGOING
    explosion_threshold = EXPLOSION_MIN_CONNECTIONS

    god_modules = [
        {"file": node["id"], "outgoing": int(node.get("outgoing", 0))}
        for node in file_nodes
        if int(node.get("outgoing", 0)) >= god_threshold
    ]

    dependency_explosions = [
        {
            "file": node["id"],
            "incoming": int(node.get("incoming", 0)),
            "outgoing": int(node.get("outgoing", 0)),
            "totalConnections": int(node.get("incoming", 0)) + int(node.get("outgoing", 0)),
        }
        for node in file_nodes
        if int(node.get("incoming", 0)) + int(node.get("outgoing", 0)) >= explosion_threshold
        and not _is_stable(node)
    ]

    layer_violations: list[dict] = []
    violations_by_file: dict[str, int] = defaultdict(int)
    for edge in edges:
        source: str | None = edge.get("source")
        target: str | None = edge.get("target")
        if source is None or target is None or source not in file_ids or target not in file_ids:
            continue

        source_layer = _detect_layer(source, active_layer_order)
        target_layer = _detect_layer(target, active_layer_order)
        source_rank = active_layer_order.get(source_layer) if source_layer else None
        target_rank = active_layer_order.get(target_layer) if target_layer else None
        if source_rank is None or target_rank is None:
            continue
        if source_layer == target_layer:
            continue

        if source_rank < target_rank:
            layer_violations.append(
                {
                    "source": source,
                    "target": target,
                    "sourceLayer": source_layer,
                    "targetLayer": target_layer,
                    "rule": "lower-level module should not depend on higher-level module",
                }
            )
            violations_by_file[source] += 1

    cycle_members = {node_id for cycle in cycles for node_id in cycle}
    god_map = {item["file"] for item in god_modules}
    explosion_map = {item["file"] for item in dependency_explosions}

    top_risk_files: list[dict] = []
    for node in file_nodes:
        file_id = node["id"]
        incoming = int(node.get("incoming", 0))
        outgoing = int(node.get("outgoing", 0))
        score, signals = _score_file(
            file_id, incoming, outgoing, cycle_members, god_map, explosion_map, violations_by_file
        )
        if score <= 0:
            continue

        top_risk_files.append(
            {
                "file": file_id,
                "riskScore": score,
                "dependents": incoming,
                "outgoing": outgoing,
                "signals": signals,
            }
        )

    top_risk_files.sort(key=lambda item: (-item["riskScore"], item["file"]))

    return {
        "god_modules": sorted(god_modules, key=lambda item: (-item["outgoing"], item["file"])),
        "layer_violations": layer_violations,
        "dependency_explosions": sorted(
            dependency_explosions,
            key=lambda item: (-item["totalConnections"], item["file"]),
        ),
        "top_risk_files": top_risk_files[:15],
        "thresholds": {
            "god_module_min_outgoing": god_threshold,
            "dependency_explosion_min_connections": explosion_threshold,
        },
    }


def _is_stable(node: dict) -> bool:
    incoming = int(node.get("incoming", 0))
    outgoing = int(node.get("outgoing", 0))
    total = incoming + outgoing
    return total > 0 and outgoing / total <= STABLE_MAX_INSTABILITY


def _score_file(
    file_id: str,
    incoming: int,
    outgoing: int,
    cycle_members: set[str],
    god_map: set[str],
    explosion_map: set[str],
    violations_by_file: dict[str, int],
) -> tuple[int, list[str]]:
    score = incoming * 2 + outgoing
    signals: list[str] = []
    if file_id in cycle_members:
        score += 10
        signals.append("circular_dependency")
    if file_id in god_map:
        score += 8
        signals.append("god_module")
    if file_id in explosion_map:
        score += 6
        signals.append("dependency_explosion")
    violations = violations_by_file.get(file_id, 0)
    if violations > 0:
        score += violations * 4
        signals.append(f"layer_violations:{violations}")
    return score, signals


def file_risk_scores(report: dict) -> dict[str, dict]:
    """``{file: {"riskScore", "signals"}}`` for every non-vendored file of ``report``.

    ``risks.top_risk_files`` keeps only 15 entries, so a file missing from it is
    not a file with no risk. This rebuilds the score from the complete lists the
    report stores (cycles, god modules, dependency explosions, layer violations)
    with the same rules as :func:`detect_architectural_risks`.
    """
    risks = report.get("risks") or {}
    cycle_members = {file_id for cycle in report.get("cycles", []) for file_id in cycle}
    god_map = {item["file"] for item in risks.get("god_modules", [])}
    explosion_map = {item["file"] for item in risks.get("dependency_explosions", [])}
    violations_by_file: dict[str, int] = defaultdict(int)
    for violation in risks.get("layer_violations", []):
        violations_by_file[violation["source"]] += 1
    scores: dict[str, dict] = {}
    for node in report.get("nodes", []):
        if node.get("type") != "file" or node.get("vendored"):
            continue
        score, signals = _score_file(
            node["id"],
            int(node.get("incoming", 0)),
            int(node.get("outgoing", 0)),
            cycle_members,
            god_map,
            explosion_map,
            violations_by_file,
        )
        scores[node["id"]] = {"riskScore": max(0, score), "signals": signals}
    # The analyzer's own entries win: identical on a full report, and the only
    # source when a report was trimmed or built by hand.
    for item in risks.get("top_risk_files", []):
        scores[item["file"]] = {
            "riskScore": int(item.get("riskScore", 0)),
            "signals": list(item.get("signals", [])),
        }
    return scores


def _detect_layer(file_id: str, layer_order: dict[str, int] | None = None) -> str | None:
    active = layer_order if layer_order is not None else LAYER_ORDER
    parts = [part for part in normalize_file_id(file_id).split("/") if part and part != "."]
    for part in parts:
        if part in active:
            return part
    return None
