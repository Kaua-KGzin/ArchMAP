from __future__ import annotations

import json
import posixpath
import re
import weakref
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any, NotRequired, TypedDict

from archmap.core.parser.registry import Dependency
from archmap.utils.file_utils import JS_TS_EXTENSIONS, normalize_file_id

JS_TS_RESOLUTION_EXTENSIONS = sorted(JS_TS_EXTENSIONS | {".json"})


def _resolve_python_dependency(
    import_entry: Mapping[str, Any],
    file_id: str,
    file_ids: set[str],
    extra_roots: Sequence[str] = (),
    root_package: str | None = None,
) -> list[Dependency]:
    import_type = import_entry.get("type")
    module_name = str(import_entry.get("module", ""))

    if import_type == "import":
        internal_path = _find_python_absolute_module(
            module_name, file_ids, file_id, extra_roots, root_package
        )
        if internal_path:
            return [_make_file_dependency(internal_path)]

        package_name = _extract_package_name(module_name)
        return [_make_package_dependency(package_name)] if package_name else []

    if import_type == "from":
        if module_name.startswith("."):
            return _resolve_relative_python_from(
                module_name,
                [str(name) for name in import_entry.get("names", [])],
                file_id,
                file_ids,
            )

        internal_path = _find_python_absolute_module(
            module_name, file_ids, file_id, extra_roots, root_package
        )

        # Check each imported name as a potential submodule of module_name.
        # e.g. `from pkg import utils` may resolve to `pkg/utils.py`.
        submodule_deps: list[Dependency] = []
        for name in import_entry.get("names", []):
            if name == "*":
                continue
            sub_path = _find_python_absolute_module(
                f"{module_name}.{name}", file_ids, file_id, extra_roots, root_package
            )
            if sub_path:
                submodule_deps.append(_make_file_dependency(sub_path))

        if submodule_deps:
            return submodule_deps

        if internal_path:
            return [_make_file_dependency(internal_path)]

        package_name = _extract_package_name(module_name)
        return [_make_package_dependency(package_name)] if package_name else []

    return []


def _resolve_relative_python_from(
    module_path: str, imported_names: list[str], file_id: str, file_ids: set[str]
) -> list[Dependency]:
    dot_count = len(module_path) - len(module_path.lstrip("."))
    remainder = module_path[dot_count:]
    base_dir = normalize_file_id(posixpath.dirname(file_id))

    for _ in range(max(0, dot_count - 1)):
        base_dir = normalize_file_id(posixpath.dirname(base_dir))

    resolved: list[Dependency] = []

    if remainder:
        candidate = _safe_norm_join(base_dir, remainder.replace(".", "/"))
        internal = _find_python_module(candidate, file_ids)
        if internal:
            resolved.append(_make_file_dependency(internal))
    else:
        for imported_name in imported_names:
            if imported_name == "*":
                continue
            candidate = _safe_norm_join(base_dir, imported_name.replace(".", "/"))
            internal = _find_python_module(candidate, file_ids)
            if internal:
                resolved.append(_make_file_dependency(internal))

    return _dedupe_dependencies(resolved)


def _resolve_rust_path_by_prefix(
    base_dir: str, module_parts: list[str], file_ids: set[str]
) -> str | None:
    if not module_parts:
        return None

    for length in range(len(module_parts), 0, -1):
        candidate = _safe_norm_join(base_dir, *module_parts[:length])
        resolved = _find_rust_module(candidate, file_ids)
        if resolved:
            return resolved
    return None


def _infer_rust_source_root(file_id: str) -> str:
    parts = list(PurePosixPath(file_id).parts)
    if "src" in parts:
        index = parts.index("src")
        return normalize_file_id("/".join(parts[: index + 1]))
    return "."


def _infer_python_search_roots(file_id: str, file_ids: set[str]) -> list[str]:
    roots: list[str] = []

    for root in (
        _infer_python_source_root(file_id),
        _infer_python_package_root(file_id, file_ids),
    ):
        if root in {"", "."} or root in roots:
            continue
        roots.append(root)

    return roots


def _infer_python_source_root(file_id: str) -> str:
    parts = list(PurePosixPath(normalize_file_id(file_id)).parts)
    if "src" in parts:
        index = parts.index("src")
        return normalize_file_id("/".join(parts[: index + 1]))
    return "."


def _infer_python_package_root(file_id: str, file_ids: set[str]) -> str:
    current_dir = normalize_file_id(posixpath.dirname(file_id))
    top_package_dir = ""

    while current_dir not in {"", "."}:
        init_module = normalize_file_id(f"{current_dir}/__init__.py")
        if init_module not in file_ids:
            break

        top_package_dir = current_dir
        parent_dir = normalize_file_id(posixpath.dirname(current_dir))
        if parent_dir == current_dir:
            break
        current_dir = parent_dir

    if not top_package_dir:
        return "."

    return normalize_file_id(posixpath.dirname(top_package_dir))


def _find_python_absolute_module(
    module_name: str,
    file_ids: set[str],
    importer_file_id: str | None = None,
    extra_roots: Sequence[str] = (),
    root_package: str | None = None,
) -> str | None:
    if not module_name:
        return None

    base = normalize_file_id(module_name.replace(".", "/"))
    candidates = [base]

    # The analyzed directory is itself the package (`archmap analyze src/pkg`):
    # `pkg.cache` is `cache.py` and `pkg` is the root `__init__.py`.
    if root_package and (module_name == root_package or module_name.startswith(root_package + ".")):
        rest = module_name[len(root_package) + 1 :]
        if not rest:
            return "__init__.py" if "__init__.py" in file_ids else None
        candidates.append(normalize_file_id(rest.replace(".", "/")))

    if importer_file_id:
        for root in _infer_python_search_roots(importer_file_id, file_ids):
            candidate = _safe_norm_join(root, base)
            if candidate and candidate not in candidates:
                candidates.append(candidate)
    # Project-level roots (e.g. `src`) for importers outside every package,
    # such as tests/ without an __init__.py.
    for root in extra_roots:
        candidate = _safe_norm_join(root, base)
        if candidate and candidate not in candidates:
            candidates.append(candidate)

    for candidate in candidates:
        resolved = _find_python_module(candidate, file_ids)
        if resolved:
            return resolved

    return None


def _find_python_module(base_candidate: str, file_ids: set[str]) -> str | None:
    direct = normalize_file_id(f"{base_candidate}.py")
    if direct in file_ids:
        return direct

    init_module = normalize_file_id(f"{base_candidate}/__init__.py")
    if init_module in file_ids:
        return init_module

    return None


def _find_rust_module(base_candidate: str, file_ids: set[str]) -> str | None:
    direct = normalize_file_id(f"{base_candidate}.rs")
    if direct in file_ids:
        return direct

    nested = normalize_file_id(f"{base_candidate}/mod.rs")
    if nested in file_ids:
        return nested

    return None


_TS_EMITTED_SOURCES = {
    ".js": (".ts", ".tsx"),
    ".jsx": (".tsx",),
    ".mjs": (".mts",),
    ".cjs": (".cts",),
}
# Non-code files bundlers let source import (`import "./globals.css"`).
ASSET_EXTENSIONS = frozenset(
    {
        ".css",
        ".scss",
        ".sass",
        ".less",
        ".styl",
        ".pcss",
        ".svg",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".avif",
        ".ico",
        ".bmp",
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
        ".eot",
        ".mp3",
        ".mp4",
        ".webm",
        ".wav",
        ".ogg",
        ".html",
        ".md",
        ".mdx",
        ".txt",
        ".yaml",
        ".yml",
        ".toml",
        ".graphql",
        ".gql",
        ".wasm",
        ".glsl",
        ".vert",
        ".frag",
    }
)


def _find_matching_file(
    base_candidate: str, extensions: list[str], file_ids: set[str]
) -> str | None:
    normalized_base = normalize_file_id(base_candidate)
    if normalized_base in file_ids:
        return normalized_base

    suffix = Path(normalized_base).suffix.lower()
    if suffix in _TS_EMITTED_SOURCES:
        # ESM TypeScript imports the emitted name: `./util.js` is `util.ts`.
        stem = normalized_base[: -len(suffix)]
        for source_ext in _TS_EMITTED_SOURCES[suffix]:
            if f"{stem}{source_ext}" in file_ids:
                return f"{stem}{source_ext}"
        return None
    # Only a real extension ends the search: `user.service` / `app.module`
    # (NestJS, Angular) are dotted basenames that still need one appended.
    if suffix in extensions or suffix in ASSET_EXTENSIONS:
        return None

    for extension in extensions:
        with_extension = normalize_file_id(f"{normalized_base}{extension}")
        if with_extension in file_ids:
            return with_extension

    for extension in extensions:
        index_candidate = normalize_file_id(f"{normalized_base}/index{extension}")
        if index_candidate in file_ids:
            return index_candidate

    return None


def _extract_package_name(specifier: str) -> str | None:
    if not specifier:
        return None

    if specifier.startswith("@"):
        parts = specifier.split("/")
        if len(parts) >= 2:
            return f"{parts[0]}/{parts[1]}"
        return specifier

    return specifier.split("/", maxsplit=1)[0]


def _dedupe_dependencies(dependencies: list[Dependency]) -> list[Dependency]:
    seen: set[str] = set()
    deduped: list[Dependency] = []
    for dependency in dependencies:
        dependency_id = dependency.get("id")
        if not dependency_id or dependency_id in seen:
            continue
        seen.add(dependency_id)
        deduped.append(dependency)
    return deduped


def _make_file_dependency(file_id: str) -> Dependency:
    normalized = normalize_file_id(file_id)
    return {"id": normalized, "label": normalized, "type": "file"}


def _make_package_dependency(package_name: str) -> Dependency:
    name = package_name.strip()
    return {"id": f"pkg:{name}", "label": name, "type": "package"}


def _safe_norm_join(*parts: str) -> str:
    joined = "/".join(part for part in parts if part not in {"", "."})
    normalized = normalize_file_id(posixpath.normpath(joined or "."))

    if normalized.startswith("../") or normalized == "..":
        return ""
    return normalized


def _resolve_go_dependency(
    import_entries: list[Any],
    file_id: str,
    file_ids: set[str],
    module_name: str | None,
    replacements: dict[str, str] | None = None,
) -> list[Dependency]:
    resolved: list[Dependency] = []
    replacements = replacements or {}

    def _collect_dir(package_dir: str) -> bool:
        normalized_dir = normalize_file_id(package_dir).strip("/")
        found = False
        for fid in file_ids:
            if normalize_file_id(posixpath.dirname(fid)) == normalized_dir and fid.endswith(".go"):
                resolved.append(_make_file_dependency(fid))
                found = True
        return found

    for specifier in import_entries:
        if not isinstance(specifier, str) or not specifier:
            continue

        if module_name and (specifier == module_name or specifier.startswith(module_name + "/")):
            package_dir = "" if specifier == module_name else specifier[len(module_name) + 1 :]
            if _collect_dir(package_dir):
                continue

        # go.mod replace directive pointing at a local module path
        replaced_dir = _match_go_replacement(specifier, replacements)
        if replaced_dir is not None and _collect_dir(replaced_dir):
            continue

        resolved.append(_make_package_dependency(specifier))

    return _dedupe_dependencies(resolved)


def _match_go_replacement(specifier: str, replacements: dict[str, str]) -> str | None:
    """Map an import path to a local directory via go.mod replace, if any."""
    for old, target in replacements.items():
        if specifier == old or specifier.startswith(old + "/"):
            sub = "" if specifier == old else specifier[len(old) + 1 :]
            local = target.removeprefix("./")
            return _safe_norm_join(local, sub) if sub else _safe_norm_join(local)
    return None


def _resolve_php_dependency(
    import_entry: Mapping[str, Any],
    file_id: str,
    file_ids: set[str],
    psr4: dict[str, list[str]] | None = None,
) -> list[Dependency]:
    entry_type = import_entry.get("type")
    value = str(import_entry.get("value", "")).strip()

    if not value:
        return []

    if entry_type in ("require", "include"):
        base_dir = normalize_file_id(posixpath.dirname(file_id))
        candidate = _safe_norm_join(base_dir, value)

        match = _find_php_module(candidate, file_ids)
        if match:
            return [_make_file_dependency(match)]

        return [_make_package_dependency(value)]

    if entry_type == "use":
        # composer PSR-4 autoload takes precedence over heuristic suffix matching.
        psr4_match = _resolve_php_psr4(value, psr4 or {}, file_ids)
        if psr4_match:
            return [_make_file_dependency(psr4_match)]

        path_candidate = normalize_file_id(value.replace("\\", "/"))

        parts = path_candidate.split("/")
        for i in range(len(parts)):
            partial_path = "/".join(parts[i:])
            normalized_candidate = partial_path.casefold() + ".php"

            for fid in file_ids:
                if fid.casefold() == normalized_candidate or fid.casefold().endswith(
                    "/" + normalized_candidate
                ):
                    return [_make_file_dependency(fid)]

        match = _find_php_module(path_candidate, file_ids)
        if match:
            return [_make_file_dependency(match)]

        return [_make_package_dependency(value)]

    return []


def _resolve_php_psr4(namespace: str, psr4: dict[str, list[str]], file_ids: set[str]) -> str | None:
    """Resolve a PHP namespace via composer PSR-4 autoload prefixes.

    e.g. with {"App\\": "src/"}, ``App\\Models\\User`` -> ``src/Models/User.php``.
    Longest matching prefix wins, as PSR-4 mandates.
    """
    if not psr4:
        return None

    norm_ns = namespace.lstrip("\\")
    for prefix in sorted(psr4, key=len, reverse=True):
        clean_prefix = prefix.rstrip("\\")
        if clean_prefix and not (
            norm_ns == clean_prefix or norm_ns.startswith(clean_prefix + "\\")
        ):
            continue
        remainder = norm_ns[len(clean_prefix) :].lstrip("\\") if clean_prefix else norm_ns
        sub_path = remainder.replace("\\", "/")
        for base_dir in psr4[prefix]:
            candidate = _safe_norm_join(normalize_file_id(base_dir.rstrip("/")), sub_path)
            match = _find_php_module(candidate, file_ids)
            if match:
                return match
    return None


def _find_php_module(base_candidate: str, file_ids: set[str]) -> str | None:
    direct = normalize_file_id(f"{base_candidate}.php")
    if direct in file_ids:
        return direct
    if normalize_file_id(base_candidate) in file_ids:
        return normalize_file_id(base_candidate)
    return None


def _resolve_java_dependency(specifier: str, file_id: str, file_ids: set[str]) -> list[Dependency]:
    if not specifier:
        return []

    if specifier.startswith(("java.", "javax.", "sun.")):
        return [_make_package_dependency(specifier)]

    if specifier.endswith(".*"):
        package_prefix = specifier[:-2]
        package_dir = package_prefix.replace(".", "/")
        normalized_dir = normalize_file_id(package_dir).casefold()

        resolved: list[Dependency] = []
        for fid in file_ids:
            normalized_dirname = normalize_file_id(posixpath.dirname(fid)).casefold()
            if fid.endswith(".java") and normalized_dirname.endswith(normalized_dir):
                resolved.append(_make_file_dependency(fid))

        if resolved:
            return resolved
        return [_make_package_dependency(specifier)]

    segments = specifier.split(".")
    # Try the full path first, then progressively treat trailing segments as
    # inner classes: `com.example.Outer.Inner` may live in `com/example/Outer.java`.
    for cut in range(len(segments), 1, -1):
        path_candidate = normalize_file_id("/".join(segments[:cut])) + ".java"
        normalized_candidate = path_candidate.casefold()
        for fid in file_ids:
            if fid.casefold().endswith(normalized_candidate):
                return [_make_file_dependency(fid)]

    return [_make_package_dependency(specifier)]


# One-slot cache: a parse resolves every include against the same file set,
# so the basename index is built once per analysis instead of the old full
# scan per unresolved include (~100 s on a 4k-file C/C++ tree). The set object
# itself is kept and compared by identity, so a different set rebuilds.
_BASENAME_INDEX: tuple[set[str], int, dict[str, list[str]]] | None = None


def _files_by_basename(file_ids: set[str]) -> dict[str, list[str]]:
    global _BASENAME_INDEX
    cached = _BASENAME_INDEX
    if cached is not None and cached[0] is file_ids and cached[1] == len(file_ids):
        return cached[2]
    index: dict[str, list[str]] = {}
    for fid in file_ids:
        index.setdefault(posixpath.basename(fid), []).append(fid)
    _BASENAME_INDEX = (file_ids, len(file_ids), index)
    return index


def _resolve_cpp_dependency(
    import_entry: Mapping[str, Any], file_id: str, file_ids: set[str]
) -> list[Dependency]:
    entry_type = import_entry.get("type")
    value = str(import_entry.get("value", "")).strip()

    if not value:
        return []

    if entry_type == "system":
        return [_make_package_dependency(value)]

    if entry_type == "local":
        base_dir = normalize_file_id(posixpath.dirname(file_id))
        relative_candidate = _safe_norm_join(base_dir, value)

        if relative_candidate in file_ids:
            return [_make_file_dependency(relative_candidate)]

        absolute_candidate = normalize_file_id(value)
        if absolute_candidate in file_ids:
            return [_make_file_dependency(absolute_candidate)]

        # Fallback for projects that compile with -I include dirs: a header
        # included as "foo/bar.h" frequently lives at include/foo/bar.h or
        # src/foo/bar.h. Match by unique path suffix.
        suffix = "/" + absolute_candidate
        same_name = _files_by_basename(file_ids).get(posixpath.basename(absolute_candidate), ())
        suffix_matches = [fid for fid in same_name if fid.endswith(suffix)]
        if len(suffix_matches) == 1:
            return [_make_file_dependency(suffix_matches[0])]

        return [_make_package_dependency(value)]

    return []


def _resolve_csharp_dependency(
    specifier: str, file_id: str, file_ids: set[str]
) -> list[Dependency]:
    if not specifier:
        return []

    if specifier.startswith("static "):
        specifier = specifier[7:].strip()

    if specifier.startswith(("System.", "System;", "Microsoft.", "Microsoft;", "Newtonsoft.")):
        return [_make_package_dependency(specifier)]

    path_candidate = normalize_file_id(specifier.replace(".", "/"))

    parts = path_candidate.split("/")
    resolved: list[Dependency] = []

    for i in range(len(parts)):
        partial_path = "/".join(parts[i:])
        normalized_candidate = partial_path.casefold()

        for fid in file_ids:
            normalized_dirname = normalize_file_id(posixpath.dirname(fid)).casefold()
            if fid.endswith(".cs") and normalized_dirname.endswith(normalized_candidate):
                resolved.append(_make_file_dependency(fid))

        if not resolved:
            file_candidate = normalized_candidate + ".cs"
            for fid in file_ids:
                if fid.casefold() == file_candidate or fid.casefold().endswith(
                    "/" + file_candidate
                ):
                    resolved.append(_make_file_dependency(fid))

        if resolved:
            return resolved

    return [_make_package_dependency(specifier)]


class TsconfigAliases(TypedDict):
    """Resolved tsconfig/jsconfig module-resolution settings."""

    base_url: str
    paths: dict[str, list[str]]
    # Build output dir -> source dir, so `require("../dist/app.module")` from a
    # serverless entrypoint maps back to `src/app.module.ts`.
    out_dir: NotRequired[str]
    root_dir: NotRequired[str]
    # Directory `paths` targets are joined to (root-relative).
    paths_base: NotRequired[str]


def _strip_jsonc(text: str) -> str:
    """Remove // and /* */ comments and trailing commas from a JSONC document.

    tsconfig.json is JSON-with-comments; ``json.loads`` rejects both comments
    and trailing commas, so we sanitise them while preserving string contents.
    """
    out: list[str] = []
    i = 0
    n = len(text)
    in_string = False
    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    sanitised = "".join(out)
    # Drop trailing commas before } or ]
    return re.sub(r",(\s*[}\]])", r"\1", sanitised)


_TSCONFIG_NAMES = ("tsconfig.json", "jsconfig.json")


_MAX_EXTENDS_DEPTH = 16


class _TsconfigIndex:
    """Per-project tsconfig/jsconfig lookup, memoised by directory and file.

    Mirrors how TypeScript picks a config for a source file: the nearest
    ``tsconfig.json``/``jsconfig.json`` walking up from the file's directory,
    with relative ``extends`` chains merged (child options override parent
    ones). Every path option is rebased to the project root against the
    config that declares it, as ``tsc`` does. Package ``extends``
    (``@tsconfig/node20``) are skipped: they live in ``node_modules`` and
    never carry project aliases.
    """

    def __init__(self, get_file_content: Callable[[str], str | None]) -> None:
        self._read = get_file_content
        self._by_dir: dict[str, TsconfigAliases | None] = {}
        self._by_config: dict[str, TsconfigAliases | None] = {}
        self._raw: dict[str, dict[str, Any] | None] = {}

    def for_file(self, file_id: str) -> TsconfigAliases | None:
        directory = normalize_file_id(posixpath.dirname(file_id))
        directory = "" if directory == "." else directory
        return self._for_dir(directory)

    def _for_dir(self, directory: str) -> TsconfigAliases | None:
        if directory in self._by_dir:
            return self._by_dir[directory]
        result: TsconfigAliases | None = None
        found = False
        for name in _TSCONFIG_NAMES:
            config_id = posixpath.join(directory, name) if directory else name
            if self._load_raw(config_id) is not None:
                result = self._aliases(config_id)
                found = True
                break
        if not found and directory:
            parent = posixpath.dirname(directory)
            result = self._for_dir("" if parent == "." else parent)
        self._by_dir[directory] = result
        return result

    def _load_raw(self, config_id: str) -> dict[str, Any] | None:
        if config_id not in self._raw:
            self._raw[config_id] = self._parse(self._read(config_id))
        return self._raw[config_id]

    @staticmethod
    def _parse(raw: str | None) -> dict[str, Any] | None:
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            try:
                data = json.loads(_strip_jsonc(raw))
            except json.JSONDecodeError:
                return None
        return data if isinstance(data, dict) else None

    def _aliases(self, config_id: str) -> TsconfigAliases | None:
        if config_id not in self._by_config:
            self._by_config[config_id] = _aliases_from_options(self._merged(config_id))
        return self._by_config[config_id]

    def _merged(self, config_id: str) -> dict[str, Any]:
        """Effective options, each path option already rebased to the root."""
        chain: list[tuple[str, dict[str, Any]]] = []
        seen: set[str] = set()
        current: str | None = config_id
        while current and current not in seen and len(chain) < _MAX_EXTENDS_DEPTH:
            seen.add(current)
            data = self._load_raw(current)
            if data is None:
                break
            chain.append((current, data))
            current = _relative_extends(current, data.get("extends"))

        merged: dict[str, Any] = {}
        for cfg_id, data in reversed(chain):  # base first, child overrides
            cfg_dir = posixpath.dirname(cfg_id)
            options = data.get("compilerOptions")
            if isinstance(options, dict):
                for key in ("baseUrl", "outDir", "rootDir"):
                    value = options.get(key)
                    if isinstance(value, str):
                        merged[key] = _rebase(cfg_dir, value)
                paths = options.get("paths")
                if isinstance(paths, dict):
                    merged["paths"] = paths
                    merged["pathsDir"] = cfg_dir
            include = data.get("include")
            if isinstance(include, list):
                merged["include"] = [
                    _rebase(cfg_dir, item) for item in include if isinstance(item, str)
                ]
        return merged


def _relative_extends(config_id: str, extends: Any) -> str | None:
    """The project file a config ``extends``, or None for package/absent ones.

    TypeScript 5 allows a list; only the first relative entry is followed,
    which covers the common single-base layout.
    """
    candidates = extends if isinstance(extends, list) else [extends]
    for item in candidates:
        if isinstance(item, str) and item.startswith((".", "/")):
            target = _rebase(posixpath.dirname(config_id), item)
            return target if target.endswith(".json") else target + ".json"
    return None


def _rebase(config_dir: str, value: str) -> str:
    joined = posixpath.normpath(posixpath.join(config_dir, value.replace("\\", "/")))
    return "" if joined == "." else joined.lstrip("/")


def _aliases_from_options(merged: dict[str, Any]) -> TsconfigAliases | None:
    # A baseUrl that is the project root itself rebases to "", which would
    # read as "unset"; keep it truthy so bare specifiers still try the root.
    base_url = (merged["baseUrl"] or ".") if "baseUrl" in merged else ""
    raw_paths = merged.get("paths") or {}
    paths: dict[str, list[str]] = {}
    for alias, targets in raw_paths.items():
        if not isinstance(alias, str) or not isinstance(targets, list):
            continue
        string_targets = [t for t in targets if isinstance(t, str)]
        if string_targets:
            paths[alias] = string_targets

    result: TsconfigAliases = {"base_url": base_url, "paths": paths}
    if paths:
        # `paths` targets resolve against baseUrl when it is set, otherwise
        # against the config that declares them (TypeScript 4.1+).
        result["paths_base"] = base_url if "baseUrl" in merged else merged.get("pathsDir", "")
    out_dir = merged.get("outDir")
    if out_dir:
        root_dir = merged.get("rootDir")
        if root_dir is None:
            # tsc infers rootDir from `include`; the common `src/**/*` layout.
            include = merged.get("include") or []
            first = include[0] if include else ""
            root_dir = first.split("*", 1)[0].rstrip("/") if "*" in first else ""
        result["out_dir"] = out_dir
        result["root_dir"] = root_dir

    if not base_url and not paths and "out_dir" not in result:
        return None
    return result


_TSCONFIG_INDEXES: weakref.WeakKeyDictionary[Callable[..., Any], _TsconfigIndex] = (
    weakref.WeakKeyDictionary()
)


def _tsconfig_aliases_for(
    file_id: str, get_file_content: Callable[[str], str | None] | None
) -> TsconfigAliases | None:
    """tsconfig settings that apply to ``file_id``, read once per project.

    The index is keyed on the ``get_file_content`` callable, which
    ``parse_project`` creates once per run, so configs are cached for one
    analysis and dropped with it.
    """
    if get_file_content is None:
        return None
    try:
        index = _TSCONFIG_INDEXES.get(get_file_content)
    except TypeError:  # not weak-referenceable
        return _TsconfigIndex(get_file_content).for_file(file_id)
    if index is None:
        index = _TsconfigIndex(get_file_content)
        _TSCONFIG_INDEXES[get_file_content] = index
    return index.for_file(file_id)


def _resolve_alias_specifier(
    specifier: str, aliases: TsconfigAliases, file_ids: set[str]
) -> Dependency | None:
    """Resolve a bare specifier against tsconfig paths/baseUrl, if possible."""
    base_url = aliases["base_url"].strip("/")
    paths_base = aliases.get("paths_base", base_url).strip("/")

    def _try(candidate: str) -> Dependency | None:
        normalized = normalize_file_id(candidate.lstrip("/"))
        if not normalized:
            return None
        match = _find_matching_file(normalized, JS_TS_RESOLUTION_EXTENSIONS, file_ids)
        return _make_file_dependency(match) if match else None

    # paths aliases take precedence (e.g. "@app/*": ["src/*"])
    for alias, targets in aliases["paths"].items():
        for target in targets:
            if alias.endswith("*") and target.endswith("*"):
                prefix = alias[:-1]
                if specifier.startswith(prefix):
                    tail = specifier[len(prefix) :]
                    mapped = target[:-1] + tail
                    candidate = posixpath.join(paths_base, mapped) if paths_base else mapped
                    dep = _try(candidate)
                    if dep:
                        return dep
            elif alias == specifier:
                candidate = posixpath.join(paths_base, target) if paths_base else target
                dep = _try(candidate)
                if dep:
                    return dep

    # baseUrl-relative resolution for non-aliased bare specifiers
    if base_url:
        dep = _try(posixpath.join(base_url, specifier))
        if dep:
            return dep
    return None


def _resolve_js_ts_dependency(
    specifier: str,
    file_id: str,
    file_ids: set[str],
    aliases: TsconfigAliases | None = None,
) -> Dependency | None:
    if specifier.startswith(".") or specifier.startswith("/"):
        if specifier.startswith("/"):
            base_candidate = normalize_file_id(specifier.lstrip("/"))
        else:
            base_dir = normalize_file_id(posixpath.dirname(file_id))
            base_candidate = _safe_norm_join(base_dir, specifier)

        if not base_candidate:
            return None

        match = _find_matching_file(base_candidate, JS_TS_RESOLUTION_EXTENSIONS, file_ids)
        if match:
            return _make_file_dependency(match)
        out_dir = aliases.get("out_dir") if aliases else None
        if aliases and out_dir and (base_candidate + "/").startswith(out_dir + "/"):
            tail = base_candidate[len(out_dir) :].lstrip("/")
            source = posixpath.join(aliases.get("root_dir", ""), tail)
            match = _find_matching_file(source, JS_TS_RESOLUTION_EXTENSIONS, file_ids)
            if match:
                return _make_file_dependency(match)
        return None

    if aliases is not None:
        alias_dep = _resolve_alias_specifier(specifier, aliases, file_ids)
        if alias_dep:
            return alias_dep

    package_name = _extract_package_name(specifier)
    if package_name:
        return _make_package_dependency(package_name)
    return None


def _resolve_rust_dependency(
    import_entry: Mapping[str, Any], file_id: str, file_ids: set[str]
) -> list[Dependency]:
    entry_type = import_entry.get("type")

    if entry_type == "mod":
        module_name = import_entry.get("module", "").strip()
        if not module_name:
            return []
        base_dir = normalize_file_id(posixpath.dirname(file_id))
        candidate = _safe_norm_join(base_dir, module_name)
        resolved = _find_rust_module(candidate, file_ids)
        return [_make_file_dependency(resolved)] if resolved else []

    if entry_type == "extern":
        crate_name = import_entry.get("crate", "").strip()
        return [_make_package_dependency(crate_name)] if crate_name else []

    if entry_type != "use":
        return []

    use_path = import_entry.get("path", "")
    source_root = _infer_rust_source_root(file_id)

    if use_path.startswith("crate::"):
        parts = [part for part in use_path.removeprefix("crate::").split("::") if part]
        resolved = _resolve_rust_path_by_prefix(source_root, parts, file_ids)
        return [_make_file_dependency(resolved)] if resolved else []

    if use_path.startswith("self::"):
        parts = [part for part in use_path.removeprefix("self::").split("::") if part]
        base_dir = normalize_file_id(posixpath.dirname(file_id))
        resolved = _resolve_rust_path_by_prefix(base_dir, parts, file_ids)
        return [_make_file_dependency(resolved)] if resolved else []

    if use_path.startswith("super::"):
        parts = [part for part in use_path.split("::") if part]
        base_dir = normalize_file_id(posixpath.dirname(file_id))
        while parts and parts[0] == "super":
            parts.pop(0)
            base_dir = normalize_file_id(posixpath.dirname(base_dir))

        resolved = _resolve_rust_path_by_prefix(base_dir, parts, file_ids)
        return [_make_file_dependency(resolved)] if resolved else []

    parts = [part for part in use_path.split("::") if part]
    resolved = _resolve_rust_path_by_prefix(source_root, parts, file_ids)
    if resolved:
        return [_make_file_dependency(resolved)]

    package_name = parts[0] if parts else ""
    return [_make_package_dependency(package_name)] if package_name else []


def _format_import_entry(entry: Any) -> str:
    """Return a human-readable string for a raw import entry from any parser."""
    if isinstance(entry, dict):
        specifier = (
            entry.get("module")
            or entry.get("path")
            or entry.get("crate")
            or entry.get("value")
            or ""
        )
        return str(specifier)
    return str(entry)
