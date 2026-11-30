from __future__ import annotations

import json
import os
import posixpath
import re
import weakref
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any, NotRequired, TypedDict, TypeVar, cast

__all__ = ["CACHEABLE_PARSERS", "IncrementalStats", "ParsedFile", "ParsedProject", "parse_project"]

from archmap.cache import ProjectScan, file_stamp
from archmap.core.analyzer.quality import ParseDiagnostics, empty_diagnostics
from archmap.core.incremental.file_index import FileIndex, IndexEntry, Lookup
from archmap.core.parser import plugins as plugins  # noqa: F401
from archmap.core.parser.cpp_parser import CParser, CppParser
from archmap.core.parser.csharp_parser import CSharpParser
from archmap.core.parser.go_parser import GoParser
from archmap.core.parser.java_parser import JavaParser
from archmap.core.parser.js_parser import JSParser
from archmap.core.parser.php_parser import PHPParser
from archmap.core.parser.python_parser import PythonImportEntry, PythonParser
from archmap.core.parser.registry import Dependency, registry
from archmap.core.parser.rust_parser import RustImportEntry, RustParser
from archmap.core.parser.ts_parser import TSParser
from archmap.utils.file_utils import (
    JS_TS_EXTENSIONS,
    discover_source_files,
    normalize_file_id,
    to_file_id,
)

# Register all parsers
registry.register(PythonParser())
registry.register(JSParser())
registry.register(TSParser())
registry.register(RustParser())
registry.register(GoParser())
registry.register(PHPParser())
registry.register(JavaParser())
registry.register(CParser())
registry.register(CppParser())
registry.register(CSharpParser())

JS_TS_RESOLUTION_EXTENSIONS = sorted(JS_TS_EXTENSIONS | {".json"})

# Below this many files, source files are read on the calling thread.
_THREADED_READ_MIN_FILES = 64


def _concat_entries(per_entry: list[list[Dependency]]) -> list[Dependency]:
    return [dep for deps in per_entry for dep in deps]


def _dedupe_entries(per_entry: list[list[Dependency]]) -> list[Dependency]:
    return _dedupe_dependencies(_concat_entries(per_entry))


# How a parser's whole-list ``resolve`` relates to resolving each entry on its
# own, for the built-in parsers where that was checked: most just concatenate
# per-entry results; Go also drops repeated ids, keeping the first. Keyed on
# the exact class, so a plugin subclass that overrides ``resolve`` (and C#,
# whose result depends on the whole ``using`` list) keeps the whole-list call.
_ENTRYWISE_MERGE: dict[type, Callable[[list[list[Dependency]]], list[Dependency]]] = {
    PythonParser: _concat_entries,
    JSParser: _concat_entries,
    TSParser: _concat_entries,
    RustParser: _concat_entries,
    PHPParser: _concat_entries,
    JavaParser: _concat_entries,
    CParser: _concat_entries,
    CppParser: _concat_entries,
    GoParser: _dedupe_entries,
}

# Parsers whose ``parse`` output the file index may store and reuse, matched
# by exact type: a plugin (even a subclass of one of these) is parsed every run.
CACHEABLE_PARSERS: frozenset[type] = frozenset(
    {
        PythonParser,
        JSParser,
        TSParser,
        RustParser,
        GoParser,
        PHPParser,
        JavaParser,
        CParser,
        CppParser,
        CSharpParser,
    }
)


class ParsedFile(TypedDict):
    id: str
    label: str
    type: str
    language: str
    dependencies: list[Dependency]
    importsTotal: NotRequired[int]
    importsResolved: NotRequired[int]
    unresolvedImports: NotRequired[list[str]]


class TestFile(TypedDict):
    """A test file kept out of the graph, with the project files it imports."""

    id: str
    dependencies: list[str]


class IncrementalStats(TypedDict):
    """How much work the file index saved; present only when one was used."""

    filesTotal: int  # source + test files considered
    filesRead: int  # files whose content had to be read (index miss or racy stat)
    filesParsed: int  # files ``parser.parse`` was actually called on


class ParsedProject(TypedDict):
    projectRoot: str
    parsedFiles: list[ParsedFile]
    diagnostics: NotRequired[ParseDiagnostics]
    testFiles: NotRequired[list[TestFile]]
    incremental: NotRequired[IncrementalStats]
    # Non-source files resolution looked up (go.mod, tsconfig.json, ...), even
    # absent ones, with their stat stamp when read: inputs of the report the
    # stat fingerprint does not cover. Present only when an index was used.
    resolverInputs: NotRequired[dict[str, list[int] | None]]


class _CachedParseFailure(Exception):
    """A ``parser.parse`` failure replayed from the file index."""

    def __init__(self, failure: str) -> None:
        super().__init__(failure)
        self.failure = failure


def _is_cacheable(parser: Any) -> bool:
    return type(parser) in CACHEABLE_PARSERS


def _parser_for(file_id: str) -> Any:
    language = registry.get_language_by_ext(Path(file_id).suffix.lower())
    return registry.get_parser(language) if language else None


def _read_with_index(
    index: FileIndex, file_id: str, path: Path, st: os.stat_result | None = None
) -> Lookup:
    """Index lookup for files a cacheable parser handles; a plain read otherwise.

    ``st`` is a ``stat`` of ``path`` the caller already took, reused by the
    index fast path. Raises ``OSError`` / ``UnicodeDecodeError`` exactly like
    ``read_text``.
    """
    if _is_cacheable(_parser_for(file_id)):
        return index.lookup(file_id, path, st)
    text = path.read_text(encoding="utf-8-sig")
    return Lookup(None, text, 0, 0, None)


def _cached_parse(
    parser: Any,
    language: str,
    file_id: str,
    lookup: Lookup,
    index: FileIndex,
    parsed: list[str],
) -> list[Any]:
    """Import entries for one file: from the index on a hit, else ``parser.parse``.

    A miss with a cacheable parser stores the result, or the ``parse``
    exception as ``failure``; a stored failure is raised again as
    ``_CachedParseFailure`` so it is reported exactly as before.
    """
    hit = lookup.entry
    if hit is not None:
        if hit.failure is not None:
            raise _CachedParseFailure(hit.failure)
        return hit.entries or []
    assert lookup.text is not None  # a miss always carries the text it read
    parsed.append(file_id)  # list.append is atomic: safe from worker threads
    digest = lookup.sha256 if _is_cacheable(parser) else None
    try:
        entries = parser.parse(lookup.text)
    except Exception as exc:
        if digest is not None:
            failure = f"{type(exc).__name__}: {exc}"
            index.store(
                file_id,
                IndexEntry(lookup.size, lookup.mtime_ns, digest, language, None, failure),
            )
        raise
    if digest is not None:
        index.store(
            file_id, IndexEntry(lookup.size, lookup.mtime_ns, digest, language, entries, None)
        )
    return entries


def parse_project(
    project_path: str | Path,
    virtual_files: dict[str, str] | None = None,
    config: Any = None,
    parallel: bool = True,
    on_file_done: Callable[[], None] | None = None,
    on_discovered: Callable[[int], None] | None = None,
    index: FileIndex | None = None,
    scan: ProjectScan | None = None,
) -> ParsedProject:
    """Parse every source file of a project and resolve its imports.

    With ``index``, unchanged files reuse their stored ``parser.parse``
    output instead of being read and parsed again (resolution always runs),
    the index is updated in memory (saving it is the caller's job), and the
    result carries ``incremental`` stats. The index is ignored for
    ``virtual_files``, which have no on-disk identity.

    ``scan`` (index path only) is ``scan_project``'s discovery for the same
    root and ``config``: its file lists and stats are used instead of walking
    and stat'ing the project again.
    """
    import concurrent.futures
    import logging
    import time

    logger = logging.getLogger(__name__)
    project_root = Path(project_path).resolve()
    if config is None and virtual_files is None:
        from archmap.config import load_project_config

        config = load_project_config(project_root)
    if virtual_files is not None:
        index = None
    diagnostics = empty_diagnostics()
    started = time.perf_counter()
    file_content_map: dict[str, str] = {}
    lookups: dict[str, Lookup] = {}
    parsed_ids: list[str] = []
    if index is None:
        file_content_map = _load_source_map(
            project_root, virtual_files, config=config, diagnostics=diagnostics
        )
        file_ids = set(file_content_map)
    else:
        active_index = index
        lookups = _read_discovered(
            project_root,
            config,
            diagnostics,
            lambda file_id, path, st: _read_with_index(active_index, file_id, path, st),
            scan=scan,
        )
        file_ids = set(lookups)
    discovered_at = time.perf_counter()
    if on_discovered is not None:
        on_discovered(len(file_ids))

    resolver_inputs: dict[str, list[int] | None] = {}

    def get_file_content(path: str) -> str | None:
        if virtual_files is not None:
            return virtual_files.get(path)
        content_path = project_root / path
        if path not in file_ids and path not in resolver_inputs:
            # Stamped before the read: a file edited meanwhile looks changed
            # next run, never unchanged. Dict assignment is thread-safe.
            resolver_inputs[path] = file_stamp(content_path)
        try:
            if content_path.is_file():
                return content_path.read_text(encoding="utf-8")
        except OSError:
            pass
        return None

    def _parse_one(file_id: str) -> ParsedFile | None:
        try:
            return _parse_file(file_id)
        finally:
            if on_file_done is not None:
                on_file_done()

    def _parse_file(file_id: str) -> ParsedFile | None:
        ext = Path(file_id).suffix.lower()
        language = registry.get_language_by_ext(ext)
        if not language:
            return None
        parser = registry.get_parser(language)
        if not parser:
            return None
        merge = _ENTRYWISE_MERGE.get(type(parser))
        per_entry: list[list[Dependency]] = []
        try:
            if index is None:
                import_entries = parser.parse(file_content_map[file_id])
            else:
                import_entries = _cached_parse(
                    parser, language, file_id, lookups[file_id], index, parsed_ids
                )
            if merge is not None:
                # Each entry is resolved once; the per-entry results both
                # build the dependency list and flag unresolved imports.
                per_entry = [
                    parser.resolve([entry], file_id, file_ids, get_file_content=get_file_content)
                    for entry in import_entries
                ]
                dependencies = merge(per_entry)
            else:
                dependencies = parser.resolve(
                    import_entries, file_id, file_ids, get_file_content=get_file_content
                )
        except Exception as exc:
            logger.error("Failed to parse %s: %s", file_id, exc)
            if isinstance(exc, _CachedParseFailure):
                error = exc.failure
            else:
                error = f"{type(exc).__name__}: {exc}"
            # list.append is atomic under the GIL, so worker threads can share it.
            diagnostics["parseFailures"].append(
                {"file": file_id, "language": language, "error": error}
            )
            return None

        if merge is None:
            # Parsers whose whole-list result is not a merge of per-entry
            # results (C#, plugins) are asked about each entry separately.
            for entry in import_entries:
                try:
                    per_entry.append(
                        parser.resolve(
                            [entry], file_id, file_ids, get_file_content=get_file_content
                        )
                    )
                except Exception:
                    per_entry.append([])

        unresolved_imports: list[str] = []
        for entry, entry_deps in zip(import_entries, per_entry, strict=True):
            if not entry_deps and not _import_known(
                parser, entry, file_id, file_ids, get_file_content
            ):
                unresolved_imports.append(_format_import_entry(entry))

        return {
            "id": file_id,
            "label": file_id,
            "type": "file",
            "language": language,
            "dependencies": dependencies,
            "importsTotal": len(import_entries),
            "importsResolved": len(import_entries) - len(unresolved_imports),
            "unresolvedImports": unresolved_imports,
        }

    parsed_files: list[ParsedFile] = []

    if parallel and len(file_ids) > 1:
        max_workers = min(os.cpu_count() or 4, 8)
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            for result in executor.map(_parse_one, sorted(file_ids)):
                if result:
                    parsed_files.append(result)
    else:
        for file_id in sorted(file_ids):
            result = _parse_one(file_id)
            if result:
                parsed_files.append(result)

    parsed_files.sort(key=lambda x: x["id"])
    # Worker threads append in completion order: sort so the report and the
    # analysis-input key are the same for the same inputs.
    diagnostics["parseFailures"].sort(key=lambda item: (item["file"], item["error"]))
    finished = time.perf_counter()
    diagnostics["timingsMs"] = {
        "discover": round((discovered_at - started) * 1000, 1),
        "parse": round((finished - discovered_at) * 1000, 1),
    }

    project: ParsedProject = {
        "projectRoot": str(project_root),
        "parsedFiles": parsed_files,
        "diagnostics": diagnostics,
    }
    test_lookups: dict[str, Lookup] = {}
    if virtual_files is None and project_root.is_dir():
        project["testFiles"] = _parse_test_files(
            project_root,
            file_ids,
            config,
            get_file_content,
            index=index,
            test_lookups=test_lookups,
            parsed_ids=parsed_ids,
            scan=scan if index is not None else None,
        )
    if index is not None:
        project["resolverInputs"] = dict(sorted(resolver_inputs.items()))
        seen = {**lookups, **test_lookups}
        project["incremental"] = {
            "filesTotal": len(seen),
            "filesRead": sum(1 for lookup in seen.values() if lookup.text is not None),
            "filesParsed": len(parsed_ids),
        }
        # Plugin-parsed files are read directly, never stored: keep them out.
        index.retain(fid for fid in seen if _is_cacheable(_parser_for(fid)))
    return project


def _parse_test_files(
    project_root: Path,
    file_ids: set[str],
    config: Any,
    get_file_content: Callable[[str], str | None],
    index: FileIndex | None = None,
    test_lookups: dict[str, Lookup] | None = None,
    parsed_ids: list[str] | None = None,
    scan: ProjectScan | None = None,
) -> list[TestFile]:
    """Test files outside the graph (``tests/`` is ignored), with their imports.

    They are resolved like any project file, so ``from pkg.core import x``
    in ``tests/`` finds ``src/pkg/core.py``, but they never become nodes: a
    test file is evidence about the code, not part of its architecture.
    Failures are skipped quietly; test files do not count toward
    ``analysisQuality``.

    With ``index``, test files go through it like source files (their ids
    never collide with source ids); each lookup is recorded in
    ``test_lookups`` and each file actually parsed in ``parsed_ids``.
    ``scan`` supplies the test files and their stats instead of a new walk.
    """
    from archmap.config import DEFAULT_MAX_FILE_SIZE_BYTES
    from archmap.core.analyzer.test_mapping import discover_test_files

    analysis = (config or {}).get("analysis", {})
    max_size = int(analysis.get("max_file_size_bytes", DEFAULT_MAX_FILE_SIZE_BYTES))
    contents: dict[str, str] = {}
    lookups = test_lookups if test_lookups is not None else {}
    parsed = parsed_ids if parsed_ids is not None else []
    if scan is not None:
        found = {fid: p for fid, p in scan.test_files.items() if fid not in file_ids}
    else:
        found = discover_test_files(project_root, analysis, exclude=file_ids)
    for file_id, path in found.items():
        if not registry.get_language_by_ext(path.suffix.lower()):
            continue
        try:
            st = scan.stats.get(path) if scan is not None else None
            if st is None and max_size > 0:
                st = path.stat()
            if st is not None and max_size > 0 and st.st_size > max_size:
                continue
            if index is None:
                contents[file_id] = path.read_text(encoding="utf-8-sig")
            else:
                lookups[file_id] = _read_with_index(index, file_id, path, st)
        except (UnicodeDecodeError, OSError):
            continue

    test_ids = set(contents) if index is None else set(lookups)
    known_ids = file_ids | test_ids
    python_roots = _python_project_roots(file_ids)
    tests: list[TestFile] = []
    for test_id in sorted(test_ids):
        language = registry.get_language_by_ext(Path(test_id).suffix.lower())
        parser = registry.get_parser(language) if language else None
        if language is None or parser is None:
            continue
        try:
            if index is None:
                entries = parser.parse(contents[test_id])
            else:
                entries = _cached_parse(parser, language, test_id, lookups[test_id], index, parsed)
            deps = parser.resolve(
                entries,
                test_id,
                known_ids,
                get_file_content=get_file_content,
                python_search_roots=python_roots,
            )
        except Exception:  # noqa: BLE001 - a broken test file must not stop analysis
            continue
        file_deps = sorted(
            {d["id"] for d in deps if d.get("type") == "file" and d["id"] in file_ids}
        )
        tests.append({"id": test_id, "dependencies": file_deps})
    return tests


def _python_project_roots(file_ids: set[str]) -> list[str]:
    """Directories holding the project's top-level Python packages (``src``).

    A source file finds its own package root by walking up ``__init__.py``
    files; a test in ``tests/`` has none, so it is given these instead.
    """
    from archmap.core.parser.resolvers import _infer_python_package_root

    roots = {
        _infer_python_package_root(fid, file_ids)
        for fid in file_ids
        if fid.endswith("/__init__.py")
    }
    return sorted(r for r in roots if r not in {"", "."})


def _load_source_map(
    project_root: Path,
    virtual_files: dict[str, str] | None,
    config: Any = None,
    diagnostics: ParseDiagnostics | None = None,
) -> dict[str, str]:
    from archmap.config import DEFAULT_MAX_FILE_SIZE_BYTES

    diag = diagnostics if diagnostics is not None else empty_diagnostics()

    if virtual_files is not None:
        max_file_size_bytes = DEFAULT_MAX_FILE_SIZE_BYTES
        if config:
            max_file_size_bytes = config.get("analysis", {}).get(
                "max_file_size_bytes", DEFAULT_MAX_FILE_SIZE_BYTES
            )
        source_map: dict[str, str] = {}
        for file_id, content in virtual_files.items():
            normalized = normalize_file_id(file_id)
            ext = Path(normalized).suffix.lower()
            if not registry.get_language_by_ext(ext):
                continue
            diag["discovered"] = diag.get("discovered", 0) + 1
            if max_file_size_bytes > 0 and len(content.encode("utf-8")) > max_file_size_bytes:
                diag["oversized"].append(normalized)
                continue
            source_map[normalized] = content
        return source_map

    return _read_discovered(
        project_root,
        config,
        diag,
        lambda _file_id, path, _st: path.read_text(encoding="utf-8-sig"),
    )


_Read = TypeVar("_Read")
_OVERSIZED = object()


def _read_discovered(
    project_root: Path,
    config: Any,
    diag: ParseDiagnostics,
    read: Callable[[str, Path, os.stat_result | None], _Read],
    scan: ProjectScan | None = None,
) -> dict[str, _Read]:
    """Discover the project's source files and ``read`` each one (file id -> result).

    ``read`` gets the ``stat`` taken for the size check (``None`` when there
    is no size limit), so a caller comparing stats need not take another.
    With ``scan``, its source list and stats replace discovery and the stat.

    ``read`` may raise ``OSError`` / ``UnicodeDecodeError``; the file is then
    recorded under ``decodeErrors``. Oversized files (by ``stat``) are never
    passed to ``read`` and are recorded under ``oversized``, in discovery order.
    """
    from archmap.config import DEFAULT_MAX_FILE_SIZE_BYTES

    max_file_size_bytes = DEFAULT_MAX_FILE_SIZE_BYTES
    extra_ignored_dirs: list[str] = []
    respect_gitignore = True
    if config:
        max_file_size_bytes = config.get("analysis", {}).get(
            "max_file_size_bytes", DEFAULT_MAX_FILE_SIZE_BYTES
        )
        extra_ignored_dirs = config.get("analysis", {}).get("ignore_dirs", [])
        respect_gitignore = bool(config.get("analysis", {}).get("respect_gitignore", True))

    # Size filtering happens here rather than in discover_source_files so that
    # skipped files are counted instead of silently vanishing from the graph.
    if scan is not None:
        paths = scan.source_files
    else:
        paths = discover_source_files(
            project_root,
            extra_ignored_dirs=extra_ignored_dirs,
            respect_gitignore=respect_gitignore,
        )
    stats = scan.stats if scan is not None else {}
    file_ids = [to_file_id(project_root, p) for p in paths]

    def _read(item: tuple[str, Path]) -> object:
        """``read`` result; ``_OVERSIZED`` when too big; ``None`` when unreadable."""
        file_id, file_path = item
        try:
            st = stats.get(file_path)
            if st is None and max_file_size_bytes > 0:
                st = file_path.stat()
            if st is not None and max_file_size_bytes > 0 and st.st_size > max_file_size_bytes:
                return _OVERSIZED
            return read(file_id, file_path, st)
        except (UnicodeDecodeError, OSError):
            return None

    # Reading is I/O-bound and, on Windows, the first open of a file waits on
    # the real-time scanner; threads overlap those waits, which makes a cold
    # read several times faster. Bookkeeping stays sequential, in discovery
    # order, so the result and diagnostics are unchanged.
    items = list(zip(file_ids, paths, strict=True))
    if len(paths) >= _THREADED_READ_MIN_FILES:
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor() as executor:
            results = list(executor.map(_read, items))
    else:
        results = [_read(item) for item in items]

    source_map: dict[str, _Read] = {}
    for file_id, result in zip(file_ids, results, strict=True):
        diag["discovered"] = diag.get("discovered", 0) + 1
        if result is _OVERSIZED:
            diag["oversized"].append(file_id)
        elif result is None:
            diag["decodeErrors"].append(file_id)
        else:
            source_map[file_id] = cast(_Read, result)
    return source_map


def _import_known(
    parser: Any, entry: Any, file_id: str, file_ids: set[str], get_file_content: Any
) -> bool:
    """Let a parser vouch for an import that resolves to no edge (e.g. a C#
    ``using`` of a project namespace none of whose types the file uses)."""
    check = getattr(parser, "is_import_known", None)
    if check is None:
        return False
    try:
        return bool(check(entry, file_id, file_ids, get_file_content=get_file_content))
    except Exception:
        return False


def _resolve_dependencies(
    file_id: str,
    language: str,
    imports: list[Any],
    file_ids: set[str],
) -> list[Dependency]:
    # This is kept for compatibility with existing plugins that were
    # refactored to call this. Eventually logic moves into the plugins.
    parser = registry.get_parser(language)
    if parser:
        return parser.resolve(imports, file_id, file_ids)
    return []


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


def _resolve_python_dependency(
    import_entry: PythonImportEntry, file_id: str, file_ids: set[str]
) -> list[Dependency]:
    import_type = import_entry.get("type")
    module_name = import_entry.get("module", "")

    if import_type == "import":
        internal_path = _find_python_absolute_module(module_name, file_ids)
        if internal_path:
            return [_make_file_dependency(internal_path)]

        package_name = _extract_package_name(module_name)
        return [_make_package_dependency(package_name)] if package_name else []

    if import_type == "from":
        if module_name.startswith("."):
            return _resolve_relative_python_from(
                module_name,
                import_entry.get("names", []),
                file_id,
                file_ids,
            )

        internal_path = _find_python_absolute_module(module_name, file_ids)

        # Check each imported name as a potential submodule of module_name.
        # e.g. `from pkg import utils` may resolve to `pkg/utils.py`.
        submodule_deps: list[Dependency] = []
        for name in import_entry.get("names", []):
            if name == "*":
                continue
            sub_path = _find_python_absolute_module(f"{module_name}.{name}", file_ids)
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


def _resolve_rust_dependency(
    import_entry: RustImportEntry, file_id: str, file_ids: set[str]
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


def _find_python_absolute_module(module_name: str, file_ids: set[str]) -> str | None:
    if not module_name:
        return None
    base = normalize_file_id(module_name.replace(".", "/"))
    return _find_python_module(base, file_ids)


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
