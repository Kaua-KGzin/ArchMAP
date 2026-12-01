"""Layer 1 of incremental analysis: a per-file parse index (``.archmap/files.json``).

Plain JSON, validated per entry, never pickle.  Every failure mode (bad file,
wrong schema, other environment, oversized) degrades to an empty index.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import importlib.metadata
import json
import logging
import os
import sys
import tempfile
import threading
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

INDEX_SCHEMA = 1
INDEX_PATH = Path(".archmap") / "files.json"
MAX_INDEX_BYTES = 100 * 1024 * 1024
RACY_WINDOW_NS = 2_000_000_000


@dataclass(frozen=True)
class IndexEntry:
    size: int
    mtime_ns: int
    sha256: str
    language: str
    entries: list[Any] | None  # parser.parse output; None when failure is set
    failure: str | None  # "<ExcType>: <msg>" from parser.parse


@dataclass(frozen=True)
class Lookup:
    entry: IndexEntry | None  # reusable parse result, or None = must parse
    text: str | None  # decoded text (utf-8-sig) if the file was read
    size: int
    mtime_ns: int
    sha256: str | None  # set whenever the file was read


def _dist_version(dist: str) -> str:
    try:
        return importlib.metadata.version(dist)
    except importlib.metadata.PackageNotFoundError:
        return "absent"


def _grammar_versions() -> dict[str, str]:
    """Versions of tree-sitter core and every grammar distribution, plus availability."""
    from archmap.core.parser import ts_engine

    versions = {"tree-sitter": _dist_version("tree-sitter")}
    for name, (module, _attr) in sorted(ts_engine._GRAMMAR_LOADERS.items()):
        dist = module.replace("_", "-")
        versions[dist] = _dist_version(dist)
        versions[f"available:{name}"] = str(ts_engine.language_available(name))
    return versions


def environment_key(config: Mapping[str, Any]) -> str:
    """Hash of everything that can change ``parser.parse`` output."""
    from archmap._version import __version__

    analysis = config.get("analysis") if isinstance(config, Mapping) else None
    if isinstance(analysis, Mapping):
        analysis = {k: v for k, v in analysis.items() if k != "limits"}
    payload = {
        "archmap": __version__,
        "schema": INDEX_SCHEMA,
        "python": list(sys.version_info[:2]),
        "grammars": _grammar_versions(),
        "analysis": analysis,
    }
    blob = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _valid_value(value: Any) -> bool:
    if value is None or isinstance(value, (str, int)):  # bool is an int
        return True
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def _valid_entries(entries: list[Any]) -> bool:
    """Shape of every built-in ``parser.parse`` output: strings or flat dicts."""
    for item in entries:
        if isinstance(item, str):
            continue
        if not isinstance(item, dict):
            return False
        if not all(isinstance(k, str) and _valid_value(v) for k, v in item.items()):
            return False
    return True


def _entry_from_json(raw: Any) -> IndexEntry | None:
    if not isinstance(raw, dict):
        return None
    size, mtime = raw.get("size"), raw.get("mtimeNs")
    digest, language = raw.get("sha256"), raw.get("language")
    if not (isinstance(size, int) and isinstance(mtime, int)) or isinstance(size, bool):
        return None
    if isinstance(mtime, bool) or not (isinstance(digest, str) and isinstance(language, str)):
        return None
    entries, failure = raw.get("entries"), raw.get("failure")
    if isinstance(failure, str) and entries is None:
        return IndexEntry(size, mtime, digest, language, None, failure)
    if isinstance(entries, list) and failure is None and _valid_entries(entries):
        return IndexEntry(size, mtime, digest, language, entries, None)
    return None


def _entry_to_json(entry: IndexEntry) -> dict[str, Any]:
    data: dict[str, Any] = {
        "size": entry.size,
        "mtimeNs": entry.mtime_ns,
        "sha256": entry.sha256,
        "language": entry.language,
    }
    if entry.failure is not None:
        data["failure"] = entry.failure
    else:
        data["entries"] = entry.entries
    return data


def _serialisable(entry: IndexEntry) -> bool:
    try:
        json.dumps(_entry_to_json(entry))
    except (TypeError, ValueError):
        return False
    return True


class FileIndex:
    def __init__(self, env_key: str) -> None:
        self.env_key = env_key
        self._files: dict[str, IndexEntry] = {}
        self._saved_at_ns = 0
        # Taken before any stat/read of this run; written as ``savedAtNs`` so a
        # file modified after our first look is always racy next time.
        self._started_ns = time.time_ns()
        self._trusted: set[str] = set()  # stored or hash-verified this run: never racy
        self._lock = threading.Lock()

    @classmethod
    def load(cls, project_root: Path, env_key: str) -> FileIndex:
        index = cls(env_key)
        try:
            path = project_root.resolve() / INDEX_PATH
            if path.stat().st_size > MAX_INDEX_BYTES:
                logger.debug("file index over size cap, ignored")
                return index
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("schema") != INDEX_SCHEMA:
                return index
            if data.get("env") != env_key:
                return index
            saved_at, files = data.get("savedAtNs"), data.get("files")
            if not isinstance(saved_at, int) or isinstance(saved_at, bool):
                return index
            if not isinstance(files, dict):
                return index
            loaded: dict[str, IndexEntry] = {}
            for file_id, raw in files.items():
                entry = _entry_from_json(raw)
                if entry is None:
                    logger.debug("file index: dropped bad entry %r", file_id)
                    continue
                loaded[str(file_id)] = entry
            index._files = loaded
            index._saved_at_ns = saved_at
        except FileNotFoundError:
            pass
        except (OSError, ValueError, RecursionError) as exc:  # UnicodeError is a ValueError
            logger.debug("file index unreadable: %s", exc)
            return cls(env_key)
        return index

    def _is_racy(self, file_id: str, entry: IndexEntry) -> bool:
        if file_id in self._trusted or not self._saved_at_ns:
            return False
        return entry.mtime_ns >= self._saved_at_ns - RACY_WINDOW_NS

    def lookup(self, file_id: str, path: Path, st: os.stat_result | None = None) -> Lookup:
        """Stored entry when ``path``'s stat (``st``, or a fresh one) still matches, else a read."""
        if st is None:
            st = path.stat()
        size, mtime_ns = st.st_size, st.st_mtime_ns
        entry = self._files.get(file_id)
        if (
            entry is not None
            and entry.size == size
            and entry.mtime_ns == mtime_ns
            and not self._is_racy(file_id, entry)
        ):
            return Lookup(entry, None, size, mtime_ns, None)
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        # Same text as ``read_text(encoding="utf-8-sig")`` (universal newlines);
        # the hash stays over the raw bytes.
        text = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
        if entry is not None and entry.sha256 == digest:
            refreshed = dataclasses.replace(entry, size=size, mtime_ns=mtime_ns)
            with self._lock:
                self._files[file_id] = refreshed
                self._trusted.add(file_id)
            return Lookup(refreshed, text, size, mtime_ns, digest)
        return Lookup(None, text, size, mtime_ns, digest)

    def store(self, file_id: str, entry: IndexEntry) -> None:
        with self._lock:
            self._files[file_id] = entry
            self._trusted.add(file_id)

    def retain(self, file_ids: Iterable[str]) -> None:
        keep = set(file_ids)
        with self._lock:
            self._files = {k: v for k, v in self._files.items() if k in keep}
            self._trusted &= keep

    def _dump(self, files: dict[str, IndexEntry]) -> bytes:
        return json.dumps(
            {
                "schema": INDEX_SCHEMA,
                "env": self.env_key,
                "savedAtNs": self._started_ns,
                "files": {k: _entry_to_json(v) for k, v in files.items()},
            }
        ).encode("utf-8")

    def save(self, project_root: Path) -> None:
        tmp_name: str | None = None
        try:
            with self._lock:
                files = dict(self._files)
            try:
                raw = self._dump(files)
            except (TypeError, ValueError):
                raw = self._dump({k: v for k, v in files.items() if _serialisable(v)})
            if len(raw) > MAX_INDEX_BYTES:
                logger.debug("file index over size cap, not written")
                return
            target = project_root.resolve() / INDEX_PATH
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                dir=target.parent, prefix=target.name + ".", suffix=".tmp", delete=False
            ) as handle:
                tmp_name = handle.name
                handle.write(raw)
            os.replace(tmp_name, target)
            tmp_name = None
        except (OSError, TypeError, ValueError) as exc:
            logger.debug("file index not saved: %s", exc)
        finally:
            if tmp_name is not None:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name)
