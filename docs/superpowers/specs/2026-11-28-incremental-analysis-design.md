# v1.8.0 — Incremental analysis — design

- **Date:** 2026-11-28
- **Status:** draft, builder check done, awaiting supervisor approval
- **Supervisor:** @Kaua-KGzin
- **Scope picked by the supervisor (2026-11-28):** option A — incremental
  analysis + Termux numbers + CI baseline row. The three items carried over
  from v1.6.0 (Hypothesis parser tests, GraphML/DOT export, PR report
  follow-ups) move to v1.9.0.
- **Approach picked by the supervisor (2026-11-28):** approach 1 below.

## Intent

ArchMAP is run over and over on the same project: by an agent through the MCP
server after every edit, by `archmap watch`, by the `SessionStart` hook, and in
CI on every push. Today the only cache is the whole report, keyed on the
mtime+size of every file, so **any** change to any file re-runs everything.
v1.7.0 made the cost of a run predictable; v1.8.0 makes the *repeat* run cheap,
so large projects stay fast on every run, not just the first.

Measured before this work (20,000-file synthetic `python`/`layered` project,
Windows 11, 12 CPUs, Python 3.14, warm OS file cache):

| Run | Time |
|---|---|
| First (cold) analysis | ~12 s |
| Nothing changed (report cache hit) | 2.1 s (of which the fingerprint walk + stat is 1.7 s) |
| One file edited | **11 s** — a full re-run |

Stage split of a full run: read files (`discover` stage) ~2.5 s, parse ~1.5 s,
centrality ~2.2 s, impact ~1.0 s, risk ~0.3 s, the rest < 0.2 s. Splitting the
parse stage on 5,000 files: `parser.parse` 0.13 s / resolution 0.11 s
(python), 0.78 s / 0.28 s (typescript) — resolution is 20–30 % of parse time.

## Goals

1. **Edit that does not change any import** (the common case: a function
   body, a comment): on the 20k project, ~2–3 s instead of 11 s. Only the
   changed files are read and parsed; the graph analysis is reused.
2. **Edit that changes imports:** only the changed files are read and parsed;
   the graph analysis runs in full. ~6–7 s instead of 11 s on the 20k project.
3. **Correct by construction.** An incremental report must be identical to a
   full (`--no-cache`) report for the same inputs, except timing fields and
   the new `incremental` stats. This is tested, not assumed.
4. **CI checkouts benefit too.** A fresh checkout has new mtimes but the same
   content; a content hash lets those files skip parsing when the cache
   directory is restored (e.g. by `actions/cache`).
5. **Termux numbers** on the Performance page (measured on the supervisor's
   device).
   Goals 1 and 2 are **targets, not gates** (builder's call after the
   builder check): measure first, optimise (e.g. derive the stat fingerprint
   from the index, cheaper JSON) only where the measured number misses.
6. **CI baseline row** (`ubuntu-latest`) committed to
   `benchmarks/baseline.json`, which turns on the perf guard's absolute check.

## Non-goals

- Incremental graph algorithms (updating cycles / impact / centrality only
  around a change). Betweenness-style centrality is global; an exact
  incremental version is hard and a near-miss would make reports diverge from
  full runs. Revisit after 1.8 if the import-change case still matters.
- Caching *resolved* dependencies (approach 2). Resolution is cheap and
  depends on the whole file set and on files the resolvers read (`tsconfig`,
  `go.mod`, `package.json`, …); invalidating it correctly is exactly what the
  legacy cache got wrong.
- Git-based change detection (`git diff`). Stat + hash works without git and
  in every surface.
- Caching the base-ref analysis of `archmap diff` / the PR report across runs
  (it runs in a temporary worktree). It benefits for free if the worktree
  path is stable, but no work is planned for it.
- A cache shared between machines or users.

## Anti-goals (failure even if it "works")

- A report that differs from a full run because of the cache (stale edges,
  stale unresolved imports, stale parse failures, stale test mapping).
- A corrupt, truncated or hostile cache file crashing the analysis or being
  trusted: a bad cache must degrade to a full run, silently except for a
  `logger.debug`.
- An analysis slower than today on a cold run or on a project where nothing is
  cached (cache bookkeeping must be cheap: hashing is only done for files
  whose stat changed).
- Unbounded disk use.

## Approaches considered

1. **Per-file cache of raw imports + reuse of the graph analysis when the
   graph is unchanged. — picked.** Per file: size, `mtime_ns`, SHA-256 of the
   content, and the parser output (import entries; plain dicts/strings, JSON
   safe) or the parse failure. Resolution always re-runs for every file, so it
   can never be stale. If the resolved inputs to the graph analysis are
   identical to the last full run, the previous analysis is reused.
2. **Same, but cache resolved dependencies**, invalidated by a hash of the
   file-id set and of every file a resolver reads. Saves a further ~0.5–1 s on
   20k files; rejected because the invalidation is error-prone (it is the bug
   class found in the legacy cache) and the gain is small.
3. **Approach 1 + incremental graph algorithms.** Would bring the
   import-change case to ~2–3 s too; rejected for 1.8 (see non-goals).

## Design

### Current state (what changes)

- `archmap/core/__init__.py::analyze_project`: computes
  `compute_fingerprint` (walk + stat every source and test file), returns the
  cached report on a hit, otherwise `parse_project` → `build_graph` →
  `analyze_graph` and saves the report (`.archmap/cache.json`, ≤ 50 MB,
  atomic write; reduced-by-budget reports are never saved).
- `archmap/core/parser/__init__.py::parse_project`: `_load_source_map` reads
  **every** source file, then parses each (threads), then
  `_parse_test_files` reads and parses every test file. No per-file cache.
- **Legacy, to be removed:** `archmap/core/parser/project_parser.py` (an
  older `parse_project`) and `archmap/core/cache.py` (`ParseCache`, keyed on
  float mtime, stored at `<root>/.archmap-cache.json`). Only tests import them
  (`tests/test_cache.py`, `test_cpp_parser.py`, `test_csharp_parser.py`,
  `test_go_resolver.py`, `test_java_parser.py`, `test_php_parser.py`). It
  caches *resolved* dependencies keyed only on the file's own mtime, so adding
  a file never re-resolves the files that import it. Those tests move to the
  real `archmap.core.parser.parse_project`; the two modules are deleted. A
  stray `.archmap-cache.json` in a user's project is left alone (it is not
  ours to delete) — mention in the CHANGELOG that it can be removed.

### Layer 1 — file index (`.archmap/files.json`)

One entry per source **and** test file, keyed by file id (posix path relative
to the root):

```text
{ size, mtime_ns, sha256, language, entries | failure }
```

- `entries`: the list returned by `parser.parse(source)` (JSON-serialisable
  for every built-in parser: `TypedDict`s and strings).
- `failure`: `"<ExceptionType>: <message>"` when `parser.parse` raised, so a
  cached failure is reported again in `analysisQuality.parseFailures` exactly
  as a full run would.

Lookup per discovered file (discovery itself — the directory walk with the
ignore rules — always runs; it is cheap, 0.18 s for 20k files):

1. `stat()`; if `size` and `mtime_ns` match the entry → reuse `entries`,
   **do not read the file**.
2. Else read it; if `sha256` matches → reuse `entries`, update the stored
   `mtime_ns`.
3. Else parse it and store the new entry.

Files that disappeared drop out of the index. Plugin parsers (not in the
built-in set) are not cached: their output is not guaranteed serialisable;
they are parsed every time, as today.

**Content is still needed for resolution** in a few resolvers, through
`get_file_content`, which already reads from disk on demand (TS `tsconfig`
paths, Go `go.mod`, PHP `composer.json`, …); that stays. No resolver reads the
in-memory source map (`file_content_map`); only `_parse_file` and the
test-file loop do, and both move to the index.

**C# is the exception (builder's call after the builder check).**
`csharp_index.build_index` reads **every** `.cs` file through
`get_file_content` on every run (namespaces, types and identifiers used in
each body), and `CSharpParser.resolve` / `is_import_known` depend on it, so a
C# body edit can correctly change edges. Caching those facts would be caching
resolver inputs, which approach 2 rejected. So in 1.8 C# files still get the
parse-skip from the index but are **read on every run**; C# is exempt from
the read-avoidance test and from goal 1's timing. The graph-reuse layer still
applies when the edges come out the same. Documented on the Performance page.

**Invalidation of the whole index** (start empty): different ArchMAP version,
different index schema number, different Python version (`sys.version_info[:2]`; the Python parser's output
depends on it), different tree-sitter availability or grammar versions (every
built-in parser except Python and the generic one tries
`ts_engine.try_extract` first and falls back to regex, so its output depends
on which grammars are installed — the key records each grammar's package
version, or "absent"), different parser-relevant config
(`max_file_size_bytes`, language/parser options — the builder lists which
config keys affect `parser.parse` output; when unsure, include the whole
`analysis` section minus `limits`), or an unreadable/invalid file.

### Layer 2 — reuse of the graph analysis

After resolution, compute an **analysis-input key**: SHA-256 of the canonical
JSON of

- every parsed file's `id`, `language`, sorted `dependencies`, and
  `importsTotal` / `importsResolved` / `unresolvedImports`;
- parse failures and other parse diagnostics that end up in the report;
- `testFiles` (id + dependencies);
- the analysis config (`risks.layer_order`, `architecture.rules`, budgets,
  …) — whatever `analyze_graph` and the post-processing in `analyze_project`
  read;
- ArchMAP version + report schema.

The existing report cache (`.archmap/cache.json`) stores this key next to the
report. If the key matches, the stored report is reused (stamped with the
current budget via `stamp_full_report`, as today) and `analyze_graph` is
skipped. If not, `analyze_graph` runs and the new report + key are saved. The
existing stat fingerprint stays as the **fast path** in front of everything
(nothing changed → no parse at all, ~2 s as today); the builder may derive it
from the file index instead of a second walk if that is simpler and faster.

A report the time budget reduced is still never saved, and a reduced run never
updates the file index entries it did not finish (entries it did finish are
fine to keep: they are per-file facts).

Parse failures: the cached `failure` is only a `parser.parse` exception.
Resolution exceptions land in the same `parseFailures` list today (same
`try`), but resolution re-runs every time, so they are recomputed, never
cached; the two must not be conflated.

### Report changes

`metrics.analysisQuality` gains:

```json
"incremental": {
  "filesTotal": 20000,
  "filesRead": 1,
  "filesParsed": 1,
  "graphAnalysisReused": true
}
```

`timingsMs` reflects the stages that actually ran in *this* run; a reused
graph analysis reports no `cycles`/`impact`/… timings (the builder decides the
exact shape; it must not show the old run's timings as if they were current).
`projectRoot` (absolute) is not part of the analysis-input key: on reuse it is
always re-stamped with the current root (a restored CI cache or a moved
checkout must not show the old path). Report schema number bumps (`_REPORT_SCHEMA` 4 → 5).

### Surfaces

- **CLI:** on by default wherever the cache is used today. `--no-cache`
  (only on `archmap analyze` today) bypasses both layers (no read, no write).
  `[analysis] cache = false` is parsed by the config but today only the legacy
  parser reads it; 1.8 **wires it into `analyze_project`** so it disables both
  layers on every surface (`watch`, `serve`, `check`, MCP), which have no flag
  of their own. No new flags on the other commands.
- **MCP server:** unchanged API; it benefits automatically. Its in-memory
  fingerprint check keeps working.
- **`archmap watch`:** currently calls `analyze_project` without the cache
  flag; it benefits automatically.
- **GitHub Action:** add an *optional*, documented `actions/cache` example for
  `.archmap/` keyed on the ArchMAP version; not on by default in `action.yml`
  (restoring a cache into the user's workspace is their choice).
- **`virtual_files` (web UI uploads / API):** no disk cache, as today.

### Safety

- The index is data, never code: plain JSON, validated per entry (types,
  sizes); anything off → treat the entry as a miss. Never `pickle`.
- Size cap like the report cache (refuse to write above a cap — builder picks
  it, e.g. 100 MB) and atomic write (temp + replace).
- Paths in the index are only used as dictionary keys against the discovered
  file set; the index is never used to decide which files to open.
- Concurrent runs (MCP + hook): last writer wins; atomic replace keeps the
  file valid. No locking.

### Termux numbers

- The supervisor runs, on his Android device under Termux, one command the
  builder provides (based on `scripts/benchmark.py`, small sizes such as
  1,000 / 5,000 files, one shape, with a JSON output), and sends back the
  output. The builder adds the row to `benchmarks/baseline.json` with its
  machine description and regenerates the Performance table.
- If the numbers don't arrive before the release, the page keeps "not yet"
  and the release proceeds; the supervisor decides.

### CI baseline row

- A `workflow_dispatch` workflow (or a manual job in `ci.yml`) runs
  `scripts/benchmark.py` on `ubuntu-latest` and uploads the JSON as an
  artifact; the row is committed from it, never typed by hand. Once present,
  `scripts/perf_guard.py`'s absolute check is active for `ubuntu-latest`.
  `perf_guard.baseline_seconds` today matches by platform family only and
  takes the first row; rows carry no per-row `machine`. The new rows **must**
  carry a per-row `machine` (platform, CPU count, Python, and a `runner` tag
  such as `github-ubuntu-latest` / `termux`), and the guard matches on the
  `runner` tag (`github-ubuntu-latest` in CI), so a Termux row, which also
  reports `Linux-…`, can never be taken as the CI reference.
  The builder checks the guard's tolerance (`--max-ratio`) against runner
  noise across at least two runs before relying on it.

### Benchmarks and docs

- `scripts/benchmark.py` gains an incremental scenario: after the cold run,
  edit one file's body (no import change) and re-run; then change one import
  and re-run. Rows record the three times.
- Performance page: new "Repeat runs" section with the generated numbers;
  CHANGELOG `[1.8.0]`; roadmap updated (1.8.0 released, the carried-over items
  re-targeted to v1.9.0); `docs/AGENTS.md` mention for MCP.

## Testing

- **Equivalence (the main test):** for a set of mutations on fixture projects
  — edit body, add import, remove import, add file that a previous unresolved
  import now resolves to, delete a file, rename a file, introduce a syntax
  error, fix it, change `.archmap.toml`, add/remove a test file — the
  incremental report equals the `--no-cache` report (ignoring timings and
  `incremental`). Covers the languages with resolvers that read other files
  (TS `tsconfig` paths, Go `go.mod`, C# project files).
- Environment key: the index is discarded when the recorded tree-sitter
  grammar availability/versions or Python version differ from the current
  ones.
- C#: a body edit that changes identifier usage changes edges exactly as a
  full run does.
- `[analysis] cache = false` disables both layers in `analyze_project`.
- Index robustness: truncated JSON, wrong types, wrong schema, huge entries →
  full run, no exception.
- Read avoidance: with an unchanged file, it is not opened (patch/spy on the
  read path).
- Same content, new mtime (CI checkout) → not re-parsed.
- Budget: reduced run does not save the report; index stays valid.
- Migrated legacy parser tests pass against `archmap.core.parser`.
- Existing gates: pytest coverage ≥ current, ruff, mypy, mkdocs `--strict`,
  self-check, perf guard.

## Left to the builder

- Module layout (suggestion: `archmap/core/incremental/` or extend
  `archmap/cache.py`), exact JSON shapes, cap sizes.
- Which config keys feed each key (document the list in code).
- Whether the stat fast path is derived from the index or kept as today.
- Exact `timingsMs` shape on reuse.
- How to split the work into PR-sized tasks; one PR for the feature, one for
  the release, as in 1.6 / 1.7.
