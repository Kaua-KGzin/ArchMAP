"""Layer 2 of incremental analysis: when may a stored graph analysis be reused.

The analysis-input key covers everything ``build_graph``, ``analyze_graph`` and
the post-processing in ``analyze_project`` read, except what a reuse re-stamps
(``projectRoot``, the time budget) or refreshes (``timingsMs``).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

from archmap.cache import _REPORT_SCHEMA, _without_time_budget
from archmap.core.parser import ParsedProject


def analysis_input_key(parsed: ParsedProject, config: Mapping[str, Any]) -> str:
    """SHA-256 of the resolved analysis inputs of ``parsed`` under ``config``."""
    from archmap import __version__

    files = [
        {
            "id": entry["id"],
            "language": entry["language"],
            # Emitted order: deterministic for identical inputs.
            "dependencies": entry["dependencies"],
            "importsTotal": entry.get("importsTotal", 0),
            "importsResolved": entry.get("importsResolved", 0),
            "unresolvedImports": entry.get("unresolvedImports", []),
        }
        for entry in sorted(parsed["parsedFiles"], key=lambda item: item["id"])
    ]
    diagnostics = {
        k: v for k, v in (parsed.get("diagnostics") or {}).items() if k != "timingsMs"
    }
    blob = json.dumps(
        {
            "files": files,
            "diagnostics": diagnostics,
            "testFiles": parsed.get("testFiles", []),
            "config": _without_time_budget(dict(config)),
            "version": __version__,
            "schema": _REPORT_SCHEMA,
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(blob.encode("utf-8", errors="replace")).hexdigest()
