import re
from typing import Any

from archmap.core.parser.registry import Dependency, ParserPlugin

IMPORT_EXPORT_RE = re.compile(
    r"""\b(?:import|export)\s+(?:type\s+)?(?:[^"'()]*?\s+from\s+)?["']([^"']+)["']"""
)
REQUIRE_RE = re.compile(r"""\brequire\(\s*["']([^"']+)["']\s*\)""")
DYNAMIC_IMPORT_RE = re.compile(r"""\bimport\(\s*["']([^"']+)["']\s*\)""")


class JSParser(ParserPlugin):
    language = "javascript"
    extensions = [".js", ".jsx", ".mjs", ".cjs"]

    _TS_LANGUAGE = "javascript"

    def parse(self, source_code: str) -> list[str]:
        from archmap.core.parser import ts_engine

        ts_result = ts_engine.try_extract(self._TS_LANGUAGE, source_code)
        if ts_result is not None:
            return ts_result
        return self._parse_with_regex(source_code)

    def _parse_with_regex(self, source_code: str) -> list[str]:
        from archmap.core.parser._text import strip_comments

        cleaned = strip_comments(source_code, string_delims=('"', "'", "`"))
        imports: set[str] = set()
        for pattern in (IMPORT_EXPORT_RE, REQUIRE_RE, DYNAMIC_IMPORT_RE):
            for match in pattern.finditer(cleaned):
                specifier = match.group(1).strip()
                if specifier:
                    imports.add(specifier)
        return sorted(imports)

    def resolve(
        self, import_entries: list[Any], file_id: str, file_ids: set[str], **kwargs: Any
    ) -> list[Dependency]:
        from archmap.core.parser.resolvers import _resolve_js_ts_dependency, _tsconfig_aliases_for

        aliases = _tsconfig_aliases_for(file_id, kwargs.get("get_file_content"))

        resolved: list[Dependency] = []
        for specifier in import_entries:
            if isinstance(specifier, str):
                dep = _resolve_js_ts_dependency(specifier, file_id, file_ids, aliases)
                if dep:
                    resolved.append(dep)
        return resolved

    def is_import_known(self, entry: Any, file_id: str, file_ids: set[str], **kwargs: Any) -> bool:
        """Stylesheet/asset imports are handled by the bundler, not unresolved code."""
        from pathlib import PurePosixPath

        from archmap.core.parser.resolvers import ASSET_EXTENSIONS

        if not isinstance(entry, str):
            return False
        path = entry.split("?", 1)[0]
        return PurePosixPath(path).suffix.lower() in ASSET_EXTENSIONS
