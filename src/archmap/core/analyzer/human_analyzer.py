from __future__ import annotations

import os

from archmap.i18n import normalize_lang

# English is what the report stores; Portuguese is rendered on demand
# (`--lang pt` / ARCHMAP_LANG=pt). Keys are shared by both tables.
_TEXT: dict[str, dict[str, str]] = {
    "en": {
        "ok": "Your architecture looks well structured and easy to maintain.",
        "warning": (
            "Watch out: the project's complexity is growing and may make "
            "maintenance harder later on."
        ),
        "critical": (
            "Careful: the architecture is in an unstable state. "
            "Simple changes can break the system."
        ),
        "done": "Analysis complete.",
        "cycles.problem": "Files depend on each other in a circle (chicken-and-egg).",
        "cycles.action": "Break cycles by introducing interfaces or events.",
        "god.problem": "Some files try to do everything themselves ('god files').",
        "god.action": "Split {name} into smaller parts.",
        "layers.problem": "Layers are mixed (e.g. low-level code that knows interface details).",
        "layers.action": (
            "Move business logic into 'core' and technical details into 'infra' or 'utils'."
        ),
        "hubs.problem": "Some files are connected to almost everything in the project.",
        "hubs.action": "Simplify the dependency hubs and reduce the number of imports.",
        "none.problem": "No major problem detected in the current patterns.",
        "none.action": (
            "Keep following good practices and review dependencies when adding features."
        ),
    },
    "pt": {
        "ok": "Sua arquitetura parece estar bem estruturada e fácil de manter.",
        "warning": (
            "Atenção: A complexidade do projeto está aumentando "
            "e pode dificultar a manutenção futuramente."
        ),
        "critical": (
            "Cuidado: A arquitetura está em um estado instável. "
            "Mudanças simples podem quebrar o sistema."
        ),
        "done": "Análise concluída.",
        "cycles.problem": "Arquivos dependem uns dos outros em círculo (ovo e galinha).",
        "cycles.action": "Quebre ciclos criando interfaces ou usando eventos.",
        "god.problem": (
            "Alguns arquivos tentam fazer tudo sozinhos, tornando-se 'arquivos-divindades'."
        ),
        "god.action": "Divida {name} em partes menores.",
        "layers.problem": (
            "Ocorre uma mistura de camadas "
            "(ex: código de baixo nível conhecendo detalhes da interface)."
        ),
        "layers.action": (
            "Mova lógicas de negócio para o 'Core' e detalhes técnicos para 'Infra' ou 'Utils'."
        ),
        "hubs.problem": "Alguns arquivos estão conectados a 'quase tudo' no projeto.",
        "hubs.action": "Simplifique os hubs de dependência e reduza o número de imports.",
        "none.problem": "Nenhum grande problema detectado nos padrões atuais.",
        "none.action": (
            "Continue seguindo as boas práticas e revise as dependências "
            "ao adicionar novas funcionalidades."
        ),
    },
}


def analyze_human(report: dict, lang: str = "en") -> dict:
    text = _TEXT[normalize_lang(lang)]
    metrics = report.get("metrics", {})
    architecture = report.get("architecture", {})
    health = architecture.get("health") or metrics.get("health") or {}
    score = health.get("score", 100)

    # Same cut-offs as the health grade (architecture_analyzer._grade_for_score):
    # OK for A/B, warning for C/D, critical for F. From 70 it said "well
    # structured" to grade C projects.
    status = "ok"
    if score < 75:
        status = "warning"
    if score < 45:
        status = "critical"

    problems = []
    actions = []

    # 1. Circular dependencies
    if report.get("cycles", []):
        problems.append(text["cycles.problem"])
        actions.append(text["cycles.action"])

    # 2. God modules
    risks = report.get("risks", {})
    god_modules = risks.get("god_modules", [])
    if god_modules:
        problems.append(text["god.problem"])
        actions.append(text["god.action"].format(name=os.path.basename(god_modules[0]["file"])))

    # 3. Layer violations
    if risks.get("layer_violations", []):
        problems.append(text["layers.problem"])
        actions.append(text["layers.action"])

    # 4. Dependency explosions
    if risks.get("dependency_explosions", []):
        problems.append(text["hubs.problem"])
        actions.append(text["hubs.action"])

    # 5. Fallback for healthy projects
    if not problems:
        problems.append(text["none.problem"])
        actions.append(text["none.action"])

    return {
        "status": status,
        "message": text.get(status, text["done"]),
        "problems": problems[:3],  # Top 3 problems
        "actions": actions[:3],  # Top 3 actions
        "score": score,
    }
