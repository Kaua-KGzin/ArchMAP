# Incremental analysis (v1.8.0) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A repeat analysis reads and parses only the files that changed, and skips the graph analysis when the resolved graph inputs are unchanged, with reports identical to a full run.

**Architecture:** Layer 1 is a per-file index (`.archmap/files.json`) holding each file's stat, SHA-256 and raw `parser.parse` output; `parse_project` consults it, and resolution always re-runs. Layer 2 keys the existing report cache on a hash of the resolved analysis inputs, so `analyze_project` reuses the stored report when the graph comes out the same. The legacy parser and cache are removed.

**Tech Stack:** Python 3.11+ (project floor), stdlib only (`hashlib`, `json`, `importlib.metadata`), pytest, ruff, mypy, mkdocs.

**Spec:** `docs/superpowers/specs/2026-11-28-incremental-analysis-design.md`

## Global Constraints

- An incremental report equals a `use_cache=False` report for the same inputs, except `metrics.analysisQuality.timingsMs` and `metrics.analysisQuality.incremental`.
- A bad cache (truncated, wrong types, wrong schema, oversized) degrades to a full run: no exception, only `logger.debug`.
- Never `pickle`; plain JSON only, validated per entry.
- Atomic writes (temp file + `replace`), with a temp name unique per process; size caps: report cache 50 MB (existing), file index 100 MB.
- `_REPORT_SCHEMA` 4 → 5.
- The index environment key covers: ArchMAP version, index schema, `sys.version_info[:2]`, the `tree-sitter` core and every grammar distribution version (or `"absent"`), and `config["analysis"]` minus `limits`.
- C# files are read on every run (`csharp_index.build_index`); they still skip `parser.parse` on a hit.
- Plugin parsers (any parser whose exact type is not built in) are never cached.
- `projectRoot` is re-stamped with the current root whenever a stored report is served.
- `[analysis] cache = false` and `use_cache=False` disable both layers (no read, no write).
- A report the time budget reduced is never saved (unchanged rule).
- Goals 1–2 timings (~2–3 s body edit, ~6–7 s import edit on 20k files) are targets, measured, not gates.
- Every PR follows the repo's CLAUDE.md AI-assistance section rule.

## Review Focus

1. **Edit that keeps size and mtime** (coarse-mtime filesystems such as FAT on Android storage, or two writes in one tick): a stale entry must not be served. Entries whose `mtime_ns` is within 2 s of the index's `savedAtNs` are "racy" and always re-hashed (git's racy-index rule). Test in Task 2.
2. **Cached file becomes undecodable or oversized:** it must drop out of the graph and show up in diagnostics exactly as in a full run. Test in Task 5.
3. **Project moved or restored elsewhere (CI cache restore):** the report shows the new `projectRoot`, and content hashes still give hits. Test in Task 5.
4. **Two runs saving at once (MCP server + SessionStart hook):** neither crashes, and the file left behind is valid JSON. Each save uses a unique temp file. Test in Task 2.
5. **Plugin parser registered for an extension:** its files are parsed every run and never written to the index. Test in Task 3.

---

## File structure

- Create `src/archmap/core/incremental/__init__.py`: re-exports.
- Create `src/archmap/core/incremental/file_index.py`: layer 1 (`FileIndex`, `IndexEntry`, `Lookup`, `environment_key`).
- Create `src/archmap/core/incremental/reuse.py`: layer 2 key (`analysis_input_key`).
- Modify `src/archmap/core/parser/__init__.py`: discovery split from reading; index-aware read/parse; test files through the index; `incremental` stats.
- Modify `src/archmap/core/__init__.py`: orchestration (`analyze_project`).
- Modify `src/archmap/cache.py`: input key stored next to the report; `projectRoot` restamp.
- Delete `src/archmap/core/parser/project_parser.py`, `src/archmap/core/cache.py`, `tests/test_cache.py` (its useful cases move to the new tests).
- Modify `scripts/benchmark.py`, `scripts/perf_guard.py`, `.github/workflows/ci.yml`; create `.github/workflows/benchmark.yml`.
- Docs: `docs/performance.md`, `docs/changelog.md` + `CHANGELOG.md`, `docs/roadmap.md`, `docs/AGENTS.md`, `docs/github-action.md` (or wherever the Action is documented; find it with grep).

---

### Task 1: Remove the legacy parser and cache

**Files:**
- Delete: `src/archmap/core/parser/project_parser.py`, `src/archmap/core/cache.py`, `tests/test_cache.py`
- Modify: `tests/test_cpp_parser.py`, `tests/test_csharp_parser.py`, `tests/test_go_resolver.py`, `tests/test_java_parser.py`, `tests/test_php_parser.py`

**Interfaces:**
- Consumes: `archmap.core.parser.parse_project(project_path, virtual_files=..., config=..., parallel=...)`, unchanged.
- Produces: nothing new. After this task no module imports `archmap.core.parser.project_parser` or `archmap.core.cache`.

- [ ] **Step 1:** Switch every `from archmap.core.parser.project_parser import parse_project` in the five test files to `from archmap.core.parser import parse_project`. In `test_csharp_parser.py`, drop the duplicate alias.
- [ ] **Step 2:** Run `pytest tests/test_cpp_parser.py tests/test_csharp_parser.py tests/test_go_resolver.py tests/test_java_parser.py tests/test_php_parser.py -q`. Expected: PASS. If an assertion differs, the real parser is the reference. Fix the test only when the old expectation was legacy-only behaviour, and list each such change in the commit body.
- [ ] **Step 3:** Delete the three files. Run `grep -rn "project_parser\|core\.cache\b\|ParseCache\|archmap-cache" src tests`. Expected: no hits.
- [ ] **Step 4:** Run `pytest -q`, `ruff check src tests`, `mypy src/archmap --exclude "web-ui"`. Expected: all pass.
- [ ] **Step 5:** Commit `refactor(parser): remove the legacy project_parser and ParseCache`.

### Task 2: File index (layer 1 storage)

**Files:**
- Create: `src/archmap/core/incremental/__init__.py`, `src/archmap/core/incremental/file_index.py`
- Test: `tests/test_file_index.py`

**Interfaces:**
- Produces:
  ```python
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
      entries: list[Any] | None   # parser.parse output; None when failure is set
      failure: str | None         # "<ExcType>: <msg>" from parser.parse

  @dataclass(frozen=True)
  class Lookup:
      entry: IndexEntry | None    # reusable parse result, or None = must parse
      text: str | None            # decoded text (utf-8-sig) if the file was read
      size: int
      mtime_ns: int
      sha256: str | None          # set whenever the file was read

  def environment_key(config: Mapping[str, Any]) -> str
  class FileIndex:
      env_key: str
      def __init__(self, env_key: str) -> None
      @classmethod
      def load(cls, project_root: Path, env_key: str) -> "FileIndex"   # never raises
      def lookup(self, file_id: str, path: Path) -> Lookup              # raises OSError / UnicodeDecodeError like read_text
      def store(self, file_id: str, entry: IndexEntry) -> None          # thread-safe
      def retain(self, file_ids: Iterable[str]) -> None                 # drop everything else
      def save(self, project_root: Path) -> None                        # never raises
  ```
- On disk: `{"schema": 1, "env": <env_key>, "savedAtNs": <time.time_ns()>, "files": {file_id: {size, mtimeNs, sha256, language, entries|failure}}}`.

- [ ] **Step 1: Write the failing tests** in `tests/test_file_index.py`:
  - `test_stat_hit_does_not_read`: store an entry matching a file's stat, with `savedAtNs` set 10 s after its mtime. Patch `Path.read_bytes` to raise. `lookup(...).entry` is the stored entry and `.text is None`.
  - `test_same_content_new_mtime_is_hit`: touch the file with a new mtime. `lookup` gives `.entry` set, `.text` set, and `.sha256 == entry.sha256`.
  - `test_changed_content_is_miss`: `.entry is None`, `.text` is the new text.
  - `test_racy_entry_is_rehashed`: entry `mtime_ns` within `RACY_WINDOW_NS` of the loaded `savedAtNs`. The content changed but size and mtime are the same (use `os.utime` with `ns=`). `.entry is None`.
  - `test_load_rejects_bad_files`: parametrized over truncated JSON, `schema: 0`, a different `env`, `files` as a list, an entry with `size: "x"`, and a file bigger than the cap (monkeypatch `MAX_INDEX_BYTES` small). `load` returns an empty index and raises nothing. A bad entry inside a valid file drops only that entry.
  - `test_save_roundtrip_and_retain`: values survive save/load, and `retain({"a.py"})` drops the others.
  - `test_save_with_stale_tmp_and_concurrent_writers`: an existing `.archmap/files.json.tmp` does not break save. Two threads calling `save` at once leave valid JSON.
  - `test_save_over_cap_writes_nothing`.
  - `test_environment_key_changes`: the key differs when `analysis.ignore_dirs` changes, when `sys.version_info` changes (monkeypatch), and when the reported grammar version changes (monkeypatch the version helper). It is the same when only `analysis.limits.time_budget_seconds` changes.
- [ ] **Step 2:** Run `pytest tests/test_file_index.py -q`. Expected: FAIL (module missing).
- [ ] **Step 3: Implement `file_index.py`.**
  - `lookup` order: stat → if size and mtime match and the entry is not racy, hit without reading → else `read_bytes`, sha256, decode with `utf-8-sig` → if the hash matches, hit → else miss.
  - Grammar versions: `importlib.metadata.version(dist)` for `tree-sitter` and for each `tree_sitter_*` module in `ts_engine._GRAMMAR_LOADERS` (dist name = module name with `_` → `-`), `"absent"` on `PackageNotFoundError`, plus `ts_engine.language_available(name)` per grammar.
  - `store` takes a `threading.Lock`.
  - `save` writes through `tempfile.NamedTemporaryFile(dir=..., delete=False)`, then `os.replace`.
- [ ] **Step 4:** Run `pytest tests/test_file_index.py -q`. Expected: PASS. Also run `mypy`.
- [ ] **Step 5:** Commit `feat(incremental): per-file index with stat/hash lookup`.

### Task 3: Index-aware `parse_project`

**Files:**
- Modify: `src/archmap/core/parser/__init__.py`
- Test: `tests/test_parse_incremental.py`

**Interfaces:**
- Consumes: Task 2's `FileIndex`, `IndexEntry`, `Lookup`.
- Produces:
  - `parse_project(..., index: FileIndex | None = None)`. With `index=None`, behaviour is identical to today.
  - `ParsedProject["incremental"]: IncrementalStats`, present only when an index was passed:
    ```python
    class IncrementalStats(TypedDict):
        filesTotal: int   # source + test files considered
        filesRead: int
        filesParsed: int  # parser.parse actually called
    ```
  - `CACHEABLE_PARSERS: frozenset[type]`: the ten built-in parser classes, matched by exact type.

- [ ] **Step 1: Write the failing tests** in `tests/test_parse_incremental.py` (real files in `tmp_path`):
  - `test_second_run_parses_nothing`: python project. The second run with a reloaded index has `filesParsed == 0` and `filesRead == 0`, and `parsedFiles` equals the first run.
  - `test_body_edit_parses_one`: `filesParsed == 1`.
  - `test_new_file_resolves_old_import`: `a.py` has `import b` and is unresolved in run 1. Add `b.py`. Run 2 has the edge `a.py → b.py` and an empty `unresolvedImports` for `a.py`, and `a.py` was not re-parsed.
  - `test_csharp_files_are_read_but_not_parsed`: unchanged `.cs` files give `filesRead == count`, `filesParsed == 0`.
  - `test_plugin_parser_not_cached`: register a dummy parser subclass for a test extension in a fixture and unregister it after. Its file is parsed on every run and is absent from the saved index.
  - `test_parse_failure_is_cached`: monkeypatch `PythonParser.parse` to raise on one file. Run 2 restores the real method, keeps the file unchanged, still reports the same `parseFailures` entry, and does not parse it.
  - `test_test_files_use_index`: an unchanged `tests/test_x.py` is not re-parsed, and `testFiles` is equal across runs.
  - `test_without_index_is_unchanged`: `parse_project(root)` result (minus `timingsMs`) equals the result with an index on a cold run.
- [ ] **Step 2:** Run `pytest tests/test_parse_incremental.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
  - Split `_load_source_map`'s disk branch into discovery (paths + `oversized` diagnostics, unchanged order) and reading. Reading goes through `index.lookup` when an index is given, threaded as today above `_THREADED_READ_MIN_FILES`. The virtual-files branch is unchanged.
  - `_parse_file` takes the import entries from the hit and calls `parser.parse` only on a miss. On a miss with a cacheable parser, it `store`s the entry, recording a parse failure as `failure` (only `parser.parse` exceptions; resolution exceptions are never stored).
  - Resolution and `_import_known` always run.
  - `_parse_test_files` uses the same index (test file ids are distinct keys).
  - Finally `index.retain(all source + test ids seen)`.
- [ ] **Step 4:** Run `pytest tests/test_parse_incremental.py tests/test_parsers.py tests/test_parse_perf.py -q`. Expected: PASS.
- [ ] **Step 5:** Commit `feat(incremental): parse only changed files`.

### Task 4: Graph-analysis reuse in `analyze_project`

**Files:**
- Create: `src/archmap/core/incremental/reuse.py`
- Modify: `src/archmap/core/__init__.py`, `src/archmap/cache.py`
- Test: `tests/test_analysis_reuse.py`

**Interfaces:**
- Consumes: `parse_project(..., index=)`, `ParsedProject["incremental"]`, `FileIndex.load/save`, `environment_key`.
- Produces:
  - `analysis_input_key(parsed: ParsedProject, config: Mapping[str, Any]) -> str`. SHA-256 of canonical JSON (`sort_keys=True`, `separators=(",", ":")`) of:
    - for each parsed file, in `id` order: `id`, `language`, `dependencies` in their emitted order, `importsTotal`, `importsResolved`, `unresolvedImports`;
    - `diagnostics` minus `timingsMs`;
    - `testFiles`;
    - `_without_time_budget(config)`;
    - `__version__` and `_REPORT_SCHEMA`.
  - `archmap.cache`:
    - `save_cached_report(project_root, fingerprint, report, input_key: str | None = None)`;
    - `load_cached_report_by_input(project_root, input_key) -> dict | None`;
    - `load_cached_report` keeps its signature.
    - Both loaders return the report with `projectRoot` set to `str(project_root.resolve())`.
  - Report: `metrics.analysisQuality.incremental = {filesTotal, filesRead, filesParsed, graphAnalysisReused: bool}`. On reuse, `timingsMs` holds only this run's `discover` and `parse`.

- [ ] **Step 1: Write the failing tests** in `tests/test_analysis_reuse.py`:
  - `test_body_edit_reuses_graph_analysis`: patch `archmap.core.analyze_graph` with a counting wrapper. After a comment-only edit, the wrapper is not called, `graphAnalysisReused is True`, and the normalized report equals `analyze_project(root, use_cache=False)`.
  - `test_import_edit_reruns_graph_analysis`: the wrapper is called once, `graphAnalysisReused is False`, and the report equals the full run.
  - `test_reuse_timings_are_current`: on reuse, `timingsMs` keys are only `{"discover", "parse"}`.
  - `test_config_cache_false_disables_both_layers`: `.archmap.toml` with `[analysis]\ncache = false`. After two runs neither `.archmap/files.json` nor `.archmap/cache.json` exists.
  - `test_use_cache_false_writes_nothing`.
  - `test_reduced_run_not_saved_index_kept`: a tiny budget forces a reduction. The report cache has no entry for the key, and `files.json` exists and loads.
  - `test_report_schema_is_5`.
  - `test_moved_project_restamps_root`: copy the project directory, `.archmap/` included, to a new path. The run there gives `projectRoot == str(new.resolve())`, and the stat fingerprint misses, but `filesParsed == 0`.
- [ ] **Step 2:** Run `pytest tests/test_analysis_reuse.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement the flow in `analyze_project`.**
  1. `use_cache = use_cache and config["analysis"]["cache"]`.
  2. Stat fast path as today.
  3. `index = FileIndex.load(root, environment_key(config))`.
  4. `parse_project(..., index=index)`.
  5. `index.save(root)`.
  6. `key = analysis_input_key(...)`.
  7. On a hit from `load_cached_report_by_input`: set the parse timings and `incremental`, call `stamp_full_report`, `save_cached_report(root, fingerprint, report, key)`, and return.
  8. Otherwise run `analyze_graph` as today, add `incremental`, and save with the key unless reduced.

  With `use_cache` false, skip steps 2–3 and 5–7, and pass `index=None`.
- [ ] **Step 4:** Run `pytest tests/test_analysis_reuse.py tests/test_mcp_budget.py tests/test_mcp_server.py tests/test_cli_watch.py tests/test_budget.py -q`, then the full `pytest -q`. Expected: PASS.
- [ ] **Step 5:** Commit `feat(incremental): reuse the graph analysis when inputs are unchanged`.

### Task 5: Equivalence suite

**Files:**
- Test: `tests/test_incremental_equivalence.py`
- Fixtures: build the projects in code in `tmp_path`; no checked-in fixture tree.

**Interfaces:**
- Consumes: `analyze_project(root)` and `analyze_project(root, use_cache=False)`.
- Produces: helper `_normalized(report) -> dict`, which drops `metrics.analysisQuality.timingsMs` and `metrics.analysisQuality.incremental`.

- [ ] **Step 1: Write the parametrized test** `test_incremental_equals_full[lang-mutation]`. For each case: run once (warm), apply the mutation, then assert `_normalized(analyze_project(root)) == _normalized(analyze_project(root, use_cache=False))`.
  - Projects:
    - python package;
    - TypeScript with `tsconfig.json` `paths`;
    - Go with `go.mod`;
    - C# (two namespaces, body-level type use);
    - PHP with `composer.json` PSR-4.
  - Mutations:
    - `body_edit`, `add_import`, `remove_import`;
    - `add_file_resolving_old_import`, `delete_file`, `rename_file`;
    - `syntax_error`, then `fix_syntax_error` (two consecutive runs);
    - `edit_archmap_toml` (`ignore_dirs`), `add_test_file`, `remove_test_file`;
    - `make_undecodable` (write invalid UTF-8), `make_oversized` (`max_file_size_bytes` small, then grow the file);
    - `edit_resolver_config` (change `tsconfig` `paths`, `go.mod` module, `composer.json` autoload), applied to the matching language only.
  - Extra: `test_csharp_body_edit_changes_edges_like_full`, where editing a body changes which type is used and the edges match the full run.
- [ ] **Step 2:** Run `pytest tests/test_incremental_equivalence.py -q`. Expected: PASS. A failure here is a real bug in Tasks 2–4: fix it there with a focused test, never by loosening `_normalized`.
- [ ] **Step 3:** Commit `test(incremental): incremental report equals a full run`.

### Task 6: Benchmarks, perf guard and the CI baseline workflow

**Files:**
- Modify: `scripts/benchmark.py`, `scripts/perf_guard.py`, `.github/workflows/ci.yml`, `tests/test_benchmark_script.py`, `tests/test_perf_guard.py`
- Create: `.github/workflows/benchmark.yml`

**Interfaces:**
- Produces:
  - `benchmark.py` options:
    - `--markdown [PATH]` becomes a real argparse option (replaces the `sys.argv` check);
    - `--runner TAG` (default `local`);
    - `--incremental`.
  - Rows gain `machine: {python, platform, cpuCount, runner}`. Rows without one inherit the top-level `machine` with `runner: "windows-desktop"` when read.
  - With `--incremental`, each row gains `repeatSeconds: {"cached": s, "bodyEdit": s, "importEdit": s}`:
    - `cached`: unchanged re-run;
    - `bodyEdit`: one file gets an appended comment;
    - `importEdit`: one file gets a new import of an existing module.
    - Each is measured with the cache on, after one cold cached run.
  - `render_markdown` prints one table per `runner`, plus a "Repeat runs" table when `repeatSeconds` exists.
  - `perf_guard.py --runner TAG`: when given, the absolute check matches only rows whose `machine.runner == TAG`; without it, the behaviour is today's.
  - `benchmark.yml`: `workflow_dispatch`, `ubuntu-latest`, Python 3.13. Runs `python scripts/benchmark.py --sizes 1000,5000,20000 --language python --shape layered --repeat 2 --runner github-ubuntu-latest --incremental --json ubuntu.json` and the same for `--shape cycle` (no `--incremental`). Uploads both files as an artifact.
  - `ci.yml` perf-guard step adds `--runner github-ubuntu-latest`.

- [ ] **Step 1: Write the failing tests:**
  - `test_markdown_option_renders_tables_per_runner`;
  - `test_rows_without_machine_inherit_top_level`;
  - `test_incremental_flag_records_repeat_seconds` (size 50);
  - `test_guard_runner_tag_ignores_other_linux_rows`: a baseline with a `termux` Linux row and no `github-ubuntu-latest` row gives "skipped" with `--runner github-ubuntu-latest`;
  - `test_guard_without_runner_keeps_old_matching`.
- [ ] **Step 2:** Run `pytest tests/test_benchmark_script.py tests/test_perf_guard.py -q`. Expected: FAIL.
- [ ] **Step 3:** Implement the options, the rendering and the matching. Create `benchmark.yml`, with actions pinned by SHA like the other workflows.
- [ ] **Step 4:** Run the tests: PASS. Then run `python scripts/benchmark.py --sizes 20000 --shape layered --repeat 1 --no-memory --incremental` locally and paste the numbers into the commit body. Compare them with goals 1–2 (~2–3 s / ~6–7 s). If they miss, profile before optimising: the likely costs are the duplicate walk for the fingerprint and JSON load/dump of the index. Make the fix in Task 2/4 code with a test, as its own commit.
- [ ] **Step 5:** Commit `feat(bench): repeat-run benchmark, per-runner baseline rows and CI benchmark workflow`.

### Task 7: Docs

**Files:**
- Modify: `docs/performance.md`, `CHANGELOG.md` + `docs/changelog.md` (`[Unreleased]`), `docs/roadmap.md`, `docs/AGENTS.md`, the GitHub Action doc page, `docs/cli/analyze.md` (or wherever `--no-cache` is documented)

- [ ] **Step 1:** `performance.md`:
  - new "Repeat runs" section: what is cached, where it is stored (`.archmap/files.json`, `.archmap/cache.json`), what invalidates it, the C# exception, `--no-cache` / `[analysis] cache = false`, and the table generated from `--incremental` rows;
  - platform table: CI row "after the first benchmark dispatch", Termux row "measured on request";
  - "Measure on your device" subsection with the Termux command:
    `pkg install python git && git clone https://github.com/Kaua-KGzin/ArchMAP && cd ArchMAP && pip install -e . && python scripts/benchmark.py --sizes 1000,5000 --shape layered --repeat 2 --runner termux --incremental --json termux.json`
- [ ] **Step 2:** `CHANGELOG` `[Unreleased]`:
  - Added: incremental analysis, with the measured numbers from Task 6;
  - Changed: `[analysis] cache = false` now honoured everywhere; report schema 5;
  - Removed: legacy `project_parser` / `ParseCache`, noting that a stray `.archmap-cache.json` can be deleted.
- [ ] **Step 3:** `roadmap.md`: v1.8.0 marked in progress, and the three items carried over from v1.6.0 re-targeted to v1.9.0. `AGENTS.md`: one line saying repeat MCP calls are incremental. Action page: an optional `actions/cache` example for `.archmap/`, keyed on `runner.os` + ArchMAP version, and not enabled by default.
- [ ] **Step 4:** Run `mkdocs build --strict`. Expected: PASS.
- [ ] **Step 5:** Commit `docs: incremental analysis`.

### Task 8: Branch validation and PR

- [ ] **Step 1:** Run the full gate: `pytest --cov=archmap -q` (coverage ≥ 90 %), `ruff check src tests scripts`, `mypy src/archmap --exclude "web-ui"`, `mkdocs build --strict`, `archmap analyze src/archmap/ --fail-on-cycles`, and `python scripts/perf_guard.py --baseline benchmarks/baseline.json --files 5000 --shape cycle --max-ratio 2.0`. Expected: all pass.
- [ ] **Step 2:** Push `feat/incremental-analysis` and open a PR to `main`, filling the AI-assistance section per CLAUDE.md (session link, supervisor `@Kaua-KGzin`, UTC timeline from `git log --date=iso`, validation, limitations: C# still reads every file; the CI baseline row lands in the release PR).
- [ ] **Step 3:** Update `C:/Users/kauag/Documents/ArchMAP-video/PROXIMA-VERSAO.md` with the user-visible changes and the measured before/after numbers.

## After this plan (release PR, not part of it)

Once the PR is merged:

1. Dispatch `benchmark.yml` on `main` twice, commit the `github-ubuntu-latest` rows from the artifacts, and check that `--max-ratio 2.0` holds across both runs.
2. Add the Termux row if the supervisor has sent `termux.json`.
3. Version bump to 1.8.0, CHANGELOG `[1.8.0]`, tag, and the video folder.
