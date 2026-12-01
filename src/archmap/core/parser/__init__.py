from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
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
from archmap.core.parser.python_parser import PythonParser
from archmap.core.parser.registry import Dependency, registry
from archmap.core.parser.resolvers import _dedupe_dependencies, _format_import_entry
from archmap.core.parser.rust_parser import RustParser
from archmap.core.parser.ts_parser import TSParser
from archmap.utils.file_utils import (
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
    root_kwargs = _root_package_kwargs(project_root)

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
                    parser.resolve(
                        [entry], file_id, file_ids, get_file_content=get_file_content, **root_kwargs
                    )
                    for entry in import_entries
                ]
                dependencies = merge(per_entry)
            else:
                dependencies = parser.resolve(
                    import_entries,
                    file_id,
                    file_ids,
                    get_file_content=get_file_content,
                    **root_kwargs,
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
                            [entry],
                            file_id,
                            file_ids,
                            get_file_content=get_file_content,
                            **root_kwargs,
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
                **_root_package_kwargs(project_root),
            )
        except Exception:  # noqa: BLE001 - a broken test file must not stop analysis
            continue
        file_deps = sorted(
            {d["id"] for d in deps if d.get("type") == "file" and d["id"] in file_ids}
        )
        tests.append({"id": test_id, "dependencies": file_deps})
    return tests


def _root_package_kwargs(project_root: Path) -> dict[str, str]:
    """``python_root_package`` when the analyzed directory is a package itself."""
    if project_root.is_dir() and (project_root / "__init__.py").is_file():
        return {"python_root_package": project_root.name}
    return {}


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
