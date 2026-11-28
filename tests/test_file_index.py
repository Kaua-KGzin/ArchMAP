from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
from pathlib import Path

import pytest

from archmap.core.incremental import file_index as fi
from archmap.core.incremental.file_index import (
    INDEX_PATH,
    RACY_WINDOW_NS,
    FileIndex,
    IndexEntry,
    environment_key,
)

ENV = "env-1"
GOOD_ENTRY = {"type": "from", "module": "os", "names": ["path"]}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _entry(path: Path, text: str) -> IndexEntry:
    st = path.stat()
    return IndexEntry(st.st_size, st.st_mtime_ns, _sha(text), "python", [{"a": 1}], None)


def _write_index(root: Path, files: dict, saved_at: int, env: str = ENV, schema: int = 1) -> None:
    (root / ".archmap").mkdir(exist_ok=True)
    (root / INDEX_PATH).write_text(
        json.dumps({"schema": schema, "env": env, "savedAtNs": saved_at, "files": files}),
        encoding="utf-8",
    )


def _entry_json(e: IndexEntry) -> dict:
    return {
        "size": e.size,
        "mtimeNs": e.mtime_ns,
        "sha256": e.sha256,
        "language": e.language,
        "entries": e.entries,
    }


def _loaded(root: Path, file_id: str, entry: IndexEntry, saved_at: int) -> FileIndex:
    _write_index(root, {file_id: _entry_json(entry)}, saved_at)
    return FileIndex.load(root, ENV)


def test_stat_hit_does_not_read(tmp_path, monkeypatch):
    f = tmp_path / "a.py"
    f.write_bytes(b"x = 1\n")
    entry = _entry(f, "x = 1\n")
    idx = _loaded(tmp_path, "a.py", entry, entry.mtime_ns + 10_000_000_000)

    def boom(self):
        raise AssertionError("file was read")

    monkeypatch.setattr(Path, "read_bytes", boom)
    result = idx.lookup("a.py", f)
    assert result.entry == entry
    assert result.text is None


def test_same_content_new_mtime_is_hit(tmp_path):
    f = tmp_path / "a.py"
    f.write_bytes(b"x = 1\n")
    entry = _entry(f, "x = 1\n")
    idx = _loaded(tmp_path, "a.py", entry, entry.mtime_ns + 10_000_000_000)
    new_mtime = entry.mtime_ns + 5_000_000_000
    os.utime(f, ns=(new_mtime, new_mtime))
    result = idx.lookup("a.py", f)
    assert result.entry is not None
    assert result.text == "x = 1\n"
    assert result.sha256 == entry.sha256
    assert result.entry.mtime_ns == new_mtime


def test_changed_content_is_miss(tmp_path):
    f = tmp_path / "a.py"
    f.write_bytes(b"x = 1\n")
    entry = _entry(f, "x = 1\n")
    idx = _loaded(tmp_path, "a.py", entry, entry.mtime_ns + 10_000_000_000)
    f.write_bytes(b"x = 22\n")
    result = idx.lookup("a.py", f)
    assert result.entry is None
    assert result.text == "x = 22\n"


def test_racy_entry_is_rehashed(tmp_path):
    f = tmp_path / "a.py"
    f.write_bytes(b"aaaa\n")
    entry = _entry(f, "aaaa\n")
    idx = _loaded(tmp_path, "a.py", entry, entry.mtime_ns + RACY_WINDOW_NS // 2)
    f.write_bytes(b"bbbb\n")  # same size
    os.utime(f, ns=(entry.mtime_ns, entry.mtime_ns))
    result = idx.lookup("a.py", f)
    assert result.entry is None
    assert result.text == "bbbb\n"


def test_utf8_bom_is_stripped(tmp_path):
    f = tmp_path / "a.py"
    f.write_bytes(b"\xef\xbb\xbfx = 1\n")
    assert FileIndex(ENV).lookup("a.py", f).text == "x = 1\n"


def test_store_then_lookup_same_run_trusted(tmp_path):
    f = tmp_path / "a.py"
    f.write_bytes(b"x\n")
    idx = FileIndex(ENV)
    entry = _entry(f, "x\n")
    idx.store("a.py", entry)
    assert idx.lookup("a.py", f).entry == entry


@pytest.mark.parametrize(
    "content",
    [
        '{"schema": 1, "env": "env-1", "savedAtNs": 1, "files": {',
        json.dumps({"schema": 0, "env": ENV, "savedAtNs": 1, "files": {}}),
        json.dumps({"schema": 1, "env": "other", "savedAtNs": 1, "files": {}}),
        json.dumps({"schema": 1, "env": ENV, "savedAtNs": 1, "files": []}),
        json.dumps(
            {
                "schema": 1,
                "env": ENV,
                "savedAtNs": 1,
                "files": {
                    "a.py": {
                        "size": "x",
                        "mtimeNs": 1,
                        "sha256": "s",
                        "language": "python",
                        "entries": [],
                    }
                },
            }
        ),
        "[1, 2]",
    ],
)
def test_load_rejects_bad_files(tmp_path, content):
    (tmp_path / ".archmap").mkdir()
    (tmp_path / INDEX_PATH).write_text(content, encoding="utf-8")
    assert FileIndex.load(tmp_path, ENV)._files == {}


def test_load_rejects_invalid_utf8(tmp_path):
    (tmp_path / ".archmap").mkdir()
    (tmp_path / INDEX_PATH).write_bytes(b"\xff\xfe\x00bad")
    assert FileIndex.load(tmp_path, ENV)._files == {}


def test_load_rejects_oversized(tmp_path, monkeypatch):
    _write_index(tmp_path, {}, 1)
    monkeypatch.setattr(fi, "MAX_INDEX_BYTES", 5)
    assert FileIndex.load(tmp_path, ENV)._files == {}


def test_bad_entry_drops_only_that_entry(tmp_path):
    good = {"size": 1, "mtimeNs": 2, "sha256": "s", "language": "python", "entries": [GOOD_ENTRY]}
    bad = {"size": 1, "mtimeNs": 2, "sha256": "s", "language": "python"}
    _write_index(tmp_path, {"good.py": good, "bad.py": bad, "list.py": [1]}, 1)
    assert set(FileIndex.load(tmp_path, ENV)._files) == {"good.py"}


def test_save_roundtrip_and_retain(tmp_path):
    idx = FileIndex(ENV)
    a = IndexEntry(1, 2, "h1", "python", [{"k": "v"}], None)
    b = IndexEntry(3, 4, "h2", "go", None, "ValueError: boom")
    idx.store("a.py", a)
    idx.store("b.go", b)
    idx.save(tmp_path)
    loaded = FileIndex.load(tmp_path, ENV)
    assert loaded._files == {"a.py": a, "b.go": b}
    assert loaded._saved_at_ns > 0
    loaded.retain({"a.py"})
    assert set(loaded._files) == {"a.py"}


def test_save_with_stale_tmp_and_concurrent_writers(tmp_path):
    (tmp_path / ".archmap").mkdir()
    (tmp_path / ".archmap" / "files.json.tmp").write_text("junk")
    idx = FileIndex(ENV)
    idx.store("a.py", IndexEntry(1, 2, "h", "python", [GOOD_ENTRY], None))
    idx.save(tmp_path)
    threads = [threading.Thread(target=idx.save, args=(tmp_path,)) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert json.loads((tmp_path / INDEX_PATH).read_text())["files"]["a.py"]["sha256"] == "h"
    leftovers = [p.name for p in (tmp_path / ".archmap").iterdir() if p.name.endswith(".tmp")]
    assert leftovers == ["files.json.tmp"]


def test_save_over_cap_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(fi, "MAX_INDEX_BYTES", 10)
    idx = FileIndex(ENV)
    idx.store("a.py", IndexEntry(1, 2, "h", "python", [GOOD_ENTRY], None))
    idx.save(tmp_path)
    assert not (tmp_path / INDEX_PATH).exists()


def test_save_skips_unserialisable_entry(tmp_path):
    idx = FileIndex(ENV)
    idx.store("ok.py", IndexEntry(1, 2, "h", "python", [GOOD_ENTRY], None))
    idx.store("bad.py", IndexEntry(1, 2, "h", "python", [object()], None))
    idx.save(tmp_path)
    assert set(FileIndex.load(tmp_path, ENV)._files) == {"ok.py"}


def test_environment_key_changes(monkeypatch):
    base = {"analysis": {"ignore_dirs": ["a"], "limits": {"time_budget_seconds": 5}}}
    key = environment_key(base)
    same = {"analysis": {"ignore_dirs": ["a"], "limits": {"time_budget_seconds": 99}}}
    assert key == environment_key(same)
    assert key != environment_key({"analysis": {"ignore_dirs": ["b"], "limits": {}}})
    with monkeypatch.context() as m:
        m.setattr(sys, "version_info", (3, 99, 0, "final", 0))
        assert key != environment_key(base)
    monkeypatch.setattr(fi, "_grammar_versions", lambda: {"tree-sitter": "9.9.9"})
    assert key != environment_key(base)


def test_text_matches_read_text_universal_newlines(tmp_path):
    for name, data in (("crlf.py", b"a = 1\r\nb = 2\r\n"), ("cr.py", b"a = 1\rb = 2\r")):
        f = tmp_path / name
        f.write_bytes(data)
        result = FileIndex(ENV).lookup(name, f)
        assert result.text == f.read_text(encoding="utf-8-sig")
        assert result.sha256 == hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize("bad", [[1], [{"a": {}}], [{"a": [1]}], ["ok", None], [[]]])
def test_malformed_entries_are_dropped(tmp_path, bad):
    raw = {"size": 1, "mtimeNs": 2, "sha256": "s", "language": "python", "entries": bad}
    good = {"size": 1, "mtimeNs": 2, "sha256": "s", "language": "java"}
    good["entries"] = ["a.b", GOOD_ENTRY]
    _write_index(tmp_path, {"bad.py": raw, "good.java": good}, 1)
    assert set(FileIndex.load(tmp_path, ENV)._files) == {"good.java"}


def test_saved_at_is_run_start_not_save_time(tmp_path, monkeypatch):
    f = tmp_path / "a.py"
    f.write_bytes(b"aaaa\n")
    idx = FileIndex(ENV)  # run starts here, after the file was written
    result = idx.lookup("a.py", f)
    st = f.stat()
    digest = result.sha256 or ""
    idx.store("a.py", IndexEntry(st.st_size, st.st_mtime_ns, digest, "python", [], None))
    real = fi.time.time_ns
    monkeypatch.setattr(fi.time, "time_ns", lambda: real() + 10_000_000_000)
    idx.save(tmp_path)  # saved long after the run started
    monkeypatch.undo()
    f.write_bytes(b"bbbb\n")  # same size, same mtime tick
    os.utime(f, ns=(st.st_mtime_ns, st.st_mtime_ns))
    again = FileIndex.load(tmp_path, ENV).lookup("a.py", f)
    assert again.entry is None
    assert again.text == "bbbb\n"
