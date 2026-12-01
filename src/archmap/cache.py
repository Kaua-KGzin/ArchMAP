from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_CACHE_DIR = ".archmap"
_CACHE_FILE = "cache.json"
# Hard cap: refuse to write or read cache files larger than 256 MB (disk exhaustion).
# A 20,000-file report is ~42 MB, so a lower cap silently ends reuse on big projects.
_MAX_CACHE_BYTES = 256 * 1024 * 1024
# Bump when an analysis change must invalidate reports cached by the same version.
# 4: capped impactedFiles (impactedFilesTruncated) and the soft time budget.
# 5: incremental analysis (analysisQuality.incremental, the analysis-input key).
# 6: cycleDetails[].kind and metrics.entityCycleCount (entity navigation cycles).
# 7: absolute god-module / dependency-explosion thresholds (risks, health score).
# 8: a directory that is itself a Python package resolves `pkg.x` imports.
_REPORT_SCHEMA = 8


@dataclasses.dataclass(frozen=True)
class ProjectScan:
    """The discovery and stats behind a stat fingerprint.

    ``parse_project`` takes it on a cache miss instead of walking and
    stat'ing the project again. ``source_files`` is ``discover_source_files``'s
    result, ``test_files`` is ``discover_test_files``'s (file id -> path,
    nothing excluded) and ``stats`` holds each file's ``stat`` (absent when it
    failed). The stats are older than any read made from them, so a file
    edited in between looks changed next run, never unchanged.
    """

    fingerprint: str
    source_files: list[Path]
    test_files: dict[str, Path]
    stats: dict[Path, os.stat_result]


def compute_fingerprint(project_root: Path, config: Any) -> str:
    """Compute a stable fingerprint for cache invalidation (``scan_project``)."""
    return scan_project(project_root, config).fingerprint


def scan_project(project_root: Path, config: Any) -> ProjectScan:
    """Discover and stat the project's source and test files; fingerprint them.

    The fingerprint encodes the project config and the mtime+size of every
    source file so that any change — including config edits or file additions
    and deletions — causes a cache miss.

    The time budget is deliberately *not* part of it: a run the budget reduced
    is never written, so every cached report is a full one and can be served to
    any budget (the CLI, with none, and the MCP server, with 120 s, share one
    entry). ``[analysis.limits] time_budget_seconds`` is left out for the same
    reason.
    """
    from archmap._version import __version__
    from archmap.utils.file_utils import discover_source_files

    # The analyzer itself is part of the input: a report produced by an older
    # ArchMAP must not be served after an upgrade that changes the analysis.
    header = f"archmap {__version__} schema {_REPORT_SCHEMA}\n"
    config_blob = header + json.dumps(_without_time_budget(config), sort_keys=True, default=str)

    # Same ignore set the parser uses: a regenerated file in an ignored
    # directory is not an input to the report and must not force a re-run.
    analysis = config.get("analysis") if isinstance(config, dict) else None
    ignore_dirs = analysis.get("ignore_dirs") if isinstance(analysis, dict) else None
    gitignore = (
        bool(analysis.get("respect_gitignore", True)) if isinstance(analysis, dict) else False
    )
    discovered = discover_source_files(
        project_root, ignore_dirs or None, respect_gitignore=gitignore
    )
    source_files = sorted(discovered)
    # Test files feed metrics.testMapping, so they are inputs too.
    from archmap.core.analyzer.test_mapping import discover_test_files

    test_files = discover_test_files(project_root, analysis if isinstance(analysis, dict) else None)
    source_set = set(source_files)
    source_files += sorted(p for p in test_files.values() if p not in source_set)
    stats: dict[Path, os.stat_result] = {}
    file_meta_parts: list[str] = []
    for f in source_files:
        try:
            stat = f.stat()
            rel = f.relative_to(project_root).as_posix()
            file_meta_parts.append(f"{rel}:{stat.st_mtime_ns}:{stat.st_size}")
            stats[f] = stat
        except OSError:
            continue

    combined = config_blob + "\n" + "\n".join(file_meta_parts)
    return ProjectScan(
        fingerprint=hashlib.sha256(combined.encode("utf-8", errors="replace")).hexdigest(),
        source_files=discovered,
        test_files=test_files,
        stats=stats,
    )


def _without_time_budget(config: Any) -> Any:
    """``config`` minus ``analysis.limits.time_budget_seconds`` (not an input to a full report)."""
    if not isinstance(config, dict):
        return config
    analysis = config.get("analysis")
    if not isinstance(analysis, dict):
        return config
    limits = analysis.get("limits")
    if not isinstance(limits, dict) or "time_budget_seconds" not in limits:
        return config
    trimmed_limits = {k: v for k, v in limits.items() if k != "time_budget_seconds"}
    return {**config, "analysis": {**analysis, "limits": trimmed_limits}}


def file_stamp(path: Path) -> list[int] | None:
    """``[mtime_ns, size]`` of a regular file, ``None`` when there is none."""
    try:
        stat = path.stat()
    except (OSError, ValueError):
        return None
    if not path.is_file():
        return None
    return [stat.st_mtime_ns, stat.st_size]


def _resolver_inputs_unchanged(project_root: Path, recorded: Any) -> bool:
    """Whether every non-source file resolution read still has its stamp.

    The stat fingerprint covers source and test files only; ``go.mod``,
    ``tsconfig.json`` or ``composer.json`` (present or not) change edges too.
    A missing or malformed record is a miss.
    """
    if not isinstance(recorded, dict):
        return False
    for rel, stamp in recorded.items():
        if not isinstance(rel, str) or not (
            stamp is None
            or (
                isinstance(stamp, list)
                and len(stamp) == 2
                and all(isinstance(v, int) and not isinstance(v, bool) for v in stamp)
            )
        ):
            return False
        if file_stamp(project_root / rel) != stamp:
            return False
    return True


def load_cached_report(project_root: Path, fingerprint: str) -> dict | None:
    """Return the cached report if the stat fingerprint matches, otherwise None.

    The non-source files resolution read when the report was stored must be
    unchanged as well.
    """
    return report_for_fingerprint(project_root, load_cache_payload(project_root), fingerprint)


def load_cached_report_by_input(project_root: Path, input_key: str) -> dict | None:
    """Return the cached report if its analysis-input key matches, otherwise None."""
    return report_for_input_key(project_root, load_cache_payload(project_root), input_key)


def load_cache_payload(project_root: Path) -> dict | None:
    """The parsed ``.archmap/cache.json``; ``None`` when missing, over the cap or unreadable.

    One run reads the file once and asks ``report_for_fingerprint`` and
    ``report_for_input_key`` about the same payload: a 20,000-file report is
    ~42 MB of JSON.
    """
    cache_path = _cache_path(project_root)
    try:
        if cache_path.stat().st_size > _MAX_CACHE_BYTES:
            logger.debug("report cache over size cap, ignored")
            return None
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as exc:  # UnicodeError is a ValueError
        logger.debug("report cache unreadable: %s", exc)
        return None
    return data if isinstance(data, dict) else None


def report_for_fingerprint(
    project_root: Path, payload: dict | None, fingerprint: str
) -> dict | None:
    """The payload's report when its stat fingerprint and resolver inputs still match."""
    return _report_from(
        project_root, payload, "fingerprint", fingerprint, check_resolver_inputs=True
    )


def report_for_input_key(project_root: Path, payload: dict | None, input_key: str) -> dict | None:
    """The payload's report when its analysis-input key matches."""
    return _report_from(project_root, payload, "inputKey", input_key)


def _report_from(
    project_root: Path,
    data: dict | None,
    field: str,
    expected: str,
    *,
    check_resolver_inputs: bool = False,
) -> dict | None:
    """The stored report when ``field`` equals ``expected``; any bad cache is a miss.

    ``projectRoot`` is not an analysis input, so it is re-stamped with the
    current root: a moved checkout or a restored CI cache must not show the
    old path.
    """
    if data is None or data.get(field) != expected:
        return None
    if check_resolver_inputs and not _resolver_inputs_unchanged(
        project_root, data.get("resolverInputs")
    ):
        logger.debug("a resolver input changed, report cache not served")
        return None
    report = data.get("report")
    metrics = report.get("metrics") if isinstance(report, dict) else None
    quality = metrics.get("analysisQuality") if isinstance(metrics, dict) else None
    if not isinstance(report, dict) or not isinstance(quality, dict):
        logger.debug("report cache entry has the wrong shape, ignored")
        return None
    report["projectRoot"] = str(project_root.resolve())
    return report


def save_cached_report(
    project_root: Path,
    fingerprint: str,
    report: dict,
    input_key: str | None = None,
    resolver_inputs: dict[str, list[int] | None] | None = None,
) -> None:
    """Persist the report with its stat fingerprint and analysis-input key.

    ``resolver_inputs`` (non-source path -> ``file_stamp`` when read) must
    still match for the fingerprint to serve the report.

    Never raises: a cache that cannot be written only costs the next run time.
    """
    cache_path = _cache_path(project_root)
    tmp_name: str | None = None
    try:
        payload = json.dumps(
            {
                "fingerprint": fingerprint,
                "inputKey": input_key,
                "resolverInputs": resolver_inputs or {},
                "report": report,
            }
        ).encode("utf-8")
        if len(payload) > _MAX_CACHE_BYTES:
            logger.debug("report cache over size cap, not written")
            return
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        # A temp name unique per process, then an atomic replace: concurrent
        # runs (MCP + hook) never see a half-written file; the last one wins.
        with tempfile.NamedTemporaryFile(
            dir=cache_path.parent, prefix=cache_path.name + ".", suffix=".tmp", delete=False
        ) as handle:
            tmp_name = handle.name
            handle.write(payload)
        os.replace(tmp_name, cache_path)
        tmp_name = None
    except (OSError, TypeError, ValueError) as exc:
        logger.debug("report cache not saved: %s", exc)
    finally:
        if tmp_name is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)


def invalidate_cache(project_root: Path) -> None:
    """Remove the cache file if it exists."""
    try:
        _cache_path(project_root).unlink(missing_ok=True)
    except OSError:
        pass


def _cache_path(project_root: Path) -> Path:
    resolved = project_root.resolve()
    return resolved / _CACHE_DIR / _CACHE_FILE
