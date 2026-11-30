from __future__ import annotations

from archmap.i18n import normalize_lang


def explain_project(nodes: list[dict], edges: list[dict], lang: str = "en") -> dict:
    lang = normalize_lang(lang)
    folder_counts: dict[str, int] = {}
    file_count = 0

    for node in nodes:
        if node.get("type") == "file":
            file_count += 1
            # Every folder of the path: a node's "folder" is only its first
            # segment, so `Shop.Api/Services/X.cs` showed no "services" at all.
            file_id = str(node.get("id", ""))
            folders = (
                file_id.split("/")[:-1] if "/" in file_id
                else str(node.get("folder", "")).split("/")
            )
            for part in folders:
                clean_part = part.lower().strip()
                if clean_part:
                    folder_counts[clean_part] = folder_counts.get(clean_part, 0) + 1

    # Pattern Detection
    has_api = any(
        k in folder_counts for k in ["api", "controllers", "routes", "handlers", "endpoints"]
    )
    has_logic = any(
        k in folder_counts
        for k in ["services", "logic", "use_cases", "app", "application"]
    )
    has_db = any(
        k in folder_counts
        for k in ["db", "database", "data", "models", "repository", "infra", "infrastructure"]
    )
    has_ui = any(
        k in folder_counts
        for k in ["ui", "web", "templates", "static", "components"]
    )
    has_cli = any(k in folder_counts for k in ["cli", "commands", "args"])

    # Architecture Classification
    architecture = "General Project"
    if has_api and has_logic and has_db:
        architecture = "Modular API (Layered)"
    elif has_ui and not has_api:
        architecture = "Web Application"
    elif has_cli and not has_ui:
        architecture = "CLI Tool"

    if "core" in folder_counts or "domain" in folder_counts:
        architecture = "Domain-Driven / Clean Architecture"

    # Narrative Generation
    simple = _generate_simple_narrative(
        has_api, has_logic, has_db, has_ui, has_cli, file_count, lang
    )
    technical = _generate_technical_narrative(folder_counts, lang)

    return {
        "simple": simple,
        "technical": technical,
        "architecture": architecture,
        "patterns": {
            "api": has_api,
            "logic": has_logic,
            "database": has_db,
            "ui": has_ui,
            "cli": has_cli
        }
    }


_SIMPLE: dict[str, dict[str, str]] = {
    "en": {
        "api": "an API for data exchange",
        "ui": "a visual interface for users",
        "cli": "a command-line tool",
        "and": " and ",
        "default": "a software project",
        "intro": "This project appears to be {desc}. ",
        "files": "It contains {count} files organised in structured folders. ",
        "separated": (
            "Business logic is kept apart from data storage, which is a good sign "
            "of organisation."
        ),
    },
    "pt": {
        "api": "uma API para troca de dados",
        "ui": "uma interface visual para usuários",
        "cli": "uma ferramenta de linha de comando",
        "and": " e ",
        "default": "um projeto de software",
        "intro": "Este projeto parece ser {desc}. ",
        "files": "Ele contém {count} arquivos organizados em pastas estruturadas. ",
        "separated": (
            "A lógica de negócio está separada do armazenamento de dados, "
            "o que é um bom sinal de organização."
        ),
    },
}

_TECHNICAL: dict[str, dict[str, str]] = {
    "en": {
        "controllers": "data entry (API/routes)",
        "api": "API endpoints",
        "services": "business rules and processes",
        "models": "data definitions",
        "database": "data persistence",
        "infra": "infrastructure details",
        "core": "the heart of the system (core logic)",
        "utils": "support tools",
        "cli": "command-line interface",
        "none": "Custom folder structure; no common patterns detected.",
        "split": "The project is split into:",
    },
    "pt": {
        "controllers": "entrada de dados (API/Rotas)",
        "api": "pontos de extremidade da API",
        "services": "regras de negócio e processos",
        "models": "definições de dados",
        "database": "persistência de dados",
        "infra": "detalhes de infraestrutura",
        "core": "o coração do sistema (lógica central)",
        "utils": "ferramentas de apoio",
        "cli": "interface de linha de comando",
        "none": "Estrutura de pastas personalizada sem padrões comuns detectados.",
        "split": "O projeto está dividido em:",
    },
}


def _generate_simple_narrative(
    has_api, has_logic, has_db, has_ui, has_cli, file_count, lang: str = "en"
) -> str:
    text = _SIMPLE[normalize_lang(lang)]
    parts = []
    if has_api:
        parts.append(text["api"])
    if has_ui:
        parts.append(text["ui"])
    if has_cli:
        parts.append(text["cli"])

    main_desc = text["and"].join(parts) if parts else text["default"]

    analysis = text["intro"].format(desc=main_desc)
    analysis += text["files"].format(count=file_count)

    if has_logic and has_db:
        analysis += text["separated"]

    return analysis


def _generate_technical_narrative(folder_counts, lang: str = "en") -> str:
    text = _TECHNICAL[normalize_lang(lang)]
    keys = ("controllers", "api", "services", "models", "database", "infra", "core", "utils", "cli")

    found = []
    for key in keys:
        if key in folder_counts:
            found.append(f"- {key} ({text[key]})")

    if not found:
        return text["none"]

    return text["split"] + "\n" + "\n".join(found[:5])
