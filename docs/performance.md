# Performance and predictable cost

ArchMAP is meant to cost what you expect on any project size: you can ask for
a prediction before a run, watch progress during it, and cap the time it may
take. This page covers all three, plus the measured numbers.

## Measured numbers

The table below is generated from `benchmarks/baseline.json`, never typed by
hand:

```bash
python scripts/benchmark.py --markdown
```

Each cell is the wall time of one uncached analysis (best of two runs) and the
peak memory of a separate run. Memory is a `tracemalloc` peak of Python
allocations, not the process RSS, so the operating system will report more.

**Scenario: Windows 11 desktop, 12 CPUs, Python 3.14, synthetic projects, no
cache.** This is the only machine measured so far. Rows from the CI runner
(`ubuntu-latest`) and from other machines will be added once they are
measured; until then, do not read these as promises for your hardware. Use
`--estimate`, which calibrates to the machine it runs on.

<!-- generated: python scripts/benchmark.py --markdown -->

| Scenario | 1,000 files | 5,000 files | 20,000 files | 50,000 files |
|---|---|---|---|---|
| python, cycle | 1.3 s / 8 MB | 3.7 s / 40 MB | 17.8 s / 156 MB | 61.6 s / 396 MB |
| python, hub | 0.7 s / 7 MB | 2.6 s / 36 MB | 12.7 s / 178 MB | 38.1 s / 637 MB |
| python, layered | 0.6 s / 5 MB | 2.1 s / 27 MB | 13.2 s / 123 MB | 35.2 s / 424 MB |
| typescript, cycle | 1.2 s / 8 MB | 3.0 s / 40 MB | 16.3 s / 163 MB | 55.0 s / 399 MB |
| typescript, hub | 0.7 s / 7 MB | 2.7 s / 36 MB | 14.2 s / 186 MB | 34.4 s / 641 MB |
| typescript, layered | 0.6 s / 6 MB | 2.3 s / 26 MB | 13.2 s / 131 MB | 42.0 s / 432 MB |

<!-- end generated -->

Shapes: `layered` is a typical layered application, `hub` has a few
heavily-imported modules, and `cycle` is the worst case for impact analysis
(a large strongly connected component). Larger and denser graphs cost more:
the reach sets behind impact analysis can take memory that grows with the
square of the node count (about V&sup2;/8 bits) on very large, deeply layered
graphs, so the 50,000-file rows are the ones to watch.

| Platform | Status |
|---|---|
| Windows desktop (above) | Measured |
| CI, `ubuntu-latest` | After the first benchmark dispatch. The CI perf guard checks scaling instead (see below) |
| Termux / Android | Measured on request (see "Measure on your device" below) |

### Measure on your device

To add a row for your own machine, run the benchmark on it. On Termux:

```bash
pkg install python git && git clone https://github.com/Kaua-KGzin/ArchMAP && cd ArchMAP && pip install -e . && python scripts/benchmark.py --sizes 1000,5000 --shape layered --repeat 2 --runner termux --incremental --json termux.json
```

`termux.json` holds the rows, tagged with a `runner`, so a Termux row is never
mistaken for the CI reference. Share it to have it added to
`benchmarks/baseline.json`.

## Repeat runs: incremental analysis

The first run on a project is a full analysis. Later runs reuse what did not
change. Two layers are stored under `.archmap/` in the project:

| Layer | File | What it holds |
|---|---|---|
| Per-file parse index | `.archmap/files.json` | For each source file: size, mtime, SHA-256 and the raw parse result. A file whose content is unchanged is not parsed again |
| Report cache | `.archmap/cache.json` | The full report, keyed on a stat fingerprint of the project and on a hash of the resolved analysis inputs |

Three cases, from cheapest to dearest:

1. **Nothing changed.** The stat fingerprint matches and the stored report is
   served without reading any file. Right after an edit this case waits one
   run: see "What invalidates it".
2. **A file changed, but the resolved graph is the same** (for example a body
   edit that adds or removes no import). Only the changed file is read and
   parsed. Import resolution still runs for every file; because the graph it
   produces is identical, the stored graph analysis is reused.
3. **The graph changed** (an import was added or removed, a file was added,
   renamed or deleted). Only the changed files are re-parsed, and the graph
   analysis runs again.

An incremental report is identical to a `--no-cache` report for the same
inputs. Only `metrics.analysisQuality.timingsMs` and
`metrics.analysisQuality.incremental` (files total, read and parsed) differ.

**What invalidates it.** A file's index entry is reused only while its size and
mtime match, or its SHA-256 is unchanged. Files modified within 2 s of the
index being saved are always re-hashed. The same rule applies to the stored
report: when a source file or resolver input was modified within 2 s of the
run's scan, the report is saved without its stat fingerprint, so the next run
re-checks the files instead of taking the fast path, and arms it again once
they are older. A same-size edit that leaves the mtime unchanged is therefore
not missed on filesystems whose timestamp tick is 2 s or finer (HFS+, FAT,
exFAT and the usual Linux, macOS and Windows filesystems). The whole index is dropped when the ArchMAP
version, the Python minor version, the tree-sitter and grammar versions or the
`[analysis]` configuration (except `[analysis.limits]`) change. The stored
report is not served when its schema changes (now 5), when the analysis inputs
change, or when a file the import resolvers read changes: `cache.json` records
those `resolverInputs` (for example `go.mod` and `composer.json`) and editing
one invalidates the fast path. A report reduced by a time budget is never
saved.

**The C# exception.** C# resolution depends on the whole `using` list and on a
project-wide index, so `.cs` files are read on every run. They still skip the
parse itself when their content is unchanged. Plugin parsers are never cached:
their files are parsed on every run.

**Size limits.** A cache that is too large, truncated or from another version
is ignored and the run is a normal full analysis, with no error. The report
cache is capped at 256 MB (a 20,000-file report is about 42 MB, a 50,000-file
one about 100 MiB) and the file index at 100 MB.

**Turn it off.** `archmap analyze --no-cache`, or `cache = false` under
`[analysis]` in `.archmap.toml`, disables both layers everywhere (nothing is
read or written), including `watch`, `serve` and the MCP server. Add
`.archmap/` to `.gitignore`; both files are plain JSON and safe to delete.

### Measured repeat runs

20,000 files, `layered` shape, Windows 11, 12 CPUs, Python 3.14.7, cache on:

| Run | Time |
|---|---|
| Nothing changed | 1.9 s |
| One file, body edit | 4.3 s |
| One file, import edit | 8.3 s |
| For comparison: ArchMAP 1.7.0, any edit | about 11 s |

These come from `python scripts/benchmark.py --incremental` runs recorded by
hand, not from the generated table above: `benchmarks/baseline.json` does not
hold `--incremental` rows yet. When it does, `python scripts/benchmark.py
--markdown` prints them as a "Repeat runs" table. The CI runner and Termux have
no repeat-run row yet.

The goals for this release were about 2-3 s for a body edit and 6-7 s for an
import edit. They were targets, not guarantees, and the measured numbers do not
reach them. What remains is work every run still does: the stat walk over the
whole tree before any file is parsed, import resolution for every file, and
reading and writing the report cache. A single-file edit is cheaper than a full
run, but not instant.

## Predict a run: `--estimate`

```bash
archmap analyze . --estimate
```

Nothing is analyzed. ArchMAP counts the source files, runs a ~100-file
calibration (at most 0.5 s) to learn how fast this machine is, and prints an
expected time with a range, an expected peak Python heap (a `tracemalloc`
peak, not the process RSS), and any reductions a
`--time-budget` would force:

```text
[estimate] 125 source files (python 118 · javascript 7), 1.4 MB
[estimate] expected time: <1 s (range <1 s – <1 s) on this machine
[estimate] expected peak Python heap (tracemalloc): ~1 MB
[estimate] no analysis was run. Remove --estimate to analyze.
```

For scripts, `archmap analyze . --estimate --format json` writes the estimate
as JSON on stdout, and nothing else. (A normal `analyze --format json` writes
the report to the `--out` file, so stdout JSON-only applies to the estimate.)

The estimate charges per file and per KB, per language: the per-file term
comes from the synthetic benchmark grid, the per-KB term from real code
(Python, TypeScript, C#). Languages not measured yet use the C# row, the
slowest, so they err on the slow side. Checked on five real projects (three
not used for the fit), every analysis landed inside the printed range; it is
accurate to roughly a factor of two. The range is the honest part of it; the
worst case is a project made of large dependency cycles, which costs more per
file than the fit assumes.

## Watch a run: progress line

On a terminal, a run that is expected to take more than 5 seconds prints a
progress line on **stderr** with an ETA:

```text
[archmap] parse 4,210/12,345 · ~25 s left
[archmap] centrality · ~6 s left
```

The ETA covers the whole run, not just parsing: while parsing it is the parse
time left (from the measured rate) plus the estimate for the stages after it;
each later stage (`cycles`, `impact`, `risk`, `testMapping`, `centrality`,
`findings`) then shows its name and what the estimate gives it and the stages
after it, so the ETA keeps going down. A closed or broken stderr only silences
the line; it never stops the analysis.

It appears only when stderr is a TTY, only when the estimate is over 5 s, and
never with `--quiet`. Pipes, CI logs and the MCP server never get it, so
machine-readable output is unaffected.

## Cap a run: the time budget

```bash
archmap analyze . --time-budget 60
```

```toml
# .archmap.toml
[analysis.limits]
time_budget_seconds = 60
```

`0` means no limit everywhere; a negative value is rejected. Where the budget
comes from, in order of precedence:

| Surface | Order |
|---|---|
| CLI (`analyze`, `diff`) | `--time-budget` > `[analysis.limits]` in `.archmap.toml` > no limit |
| Other commands (`check`, `watch`, `serve`, ...) | `[analysis.limits]` in `.archmap.toml` > no limit |
| MCP server | tool argument `time_budget` > `[analysis.limits]` > **120 s default** |
| Python API (`archmap.analyze_project`) | `time_budget=` > `[analysis.limits]` > no limit |

`archmap diff` and the MCP `diff_architecture` tool analyze two git refs; each
ref gets half of the budget.

The budget is **soft**: parsing is never cut short, and some other stages
never check it, so a run can overshoot. What it does is reduce the optional
precision of the later stages when the run is running out of time:

- **Impact lists are dropped.** `impactCount`, `risk` and cycles stay exact;
  the `impactedFiles` list of the affected files is left empty and the node is
  marked `impactedFilesTruncated: true`.
- **Centrality is sampled** to 64 files, or skipped when no time is left.

Nothing is reduced silently:

- Every reduction becomes a `QUAL-*` finding (category `budget_reduction`)
  that names the stage and how to lift the limit.
- Every CLI command that runs an analysis (`analyze`, `diff`, `explain`,
  `risk`, `trace`, `advise`, `watch`, `serve`, `memory`, `expose`, ...) prints
  a `[budget] ...` line on stderr per reduction, never on stdout and never with
  `--quiet`. `diff` prefixes each line with the git ref.
- The MCP response carries a `notice` field saying what was reduced and how to
  get a full run. While the 120 s MCP default is the active budget, the
  `notice` is there even when nothing was reduced, so the caller knows a limit
  applies and how to change it.
- `metrics.analysisQuality.budget` and `.reductions` record it in the report.
- A reduced run is never written to the cache, so the next run without the
  budget starts from a full analysis. Because only full reports are cached, the
  cache key does not include the budget: the CLI (no budget) and the MCP server
  (120 s) share one cache entry, and a cache hit is re-stamped with the budget
  of the current call.

### MCP: 120 s by default

The MCP server applies a 120 s budget when nothing else is set, so a
conversation is never stuck behind a huge analysis. Raise it, or lift it, per
call with the `time_budget` argument (`0` = no limit), or for the project in
`.archmap.toml`. Tools that run a full analysis accept `time_budget`; see
[archmap mcp](cli/mcp.md).

## Impact lists and `impactedFilesTruncated`

Stored `impactedFiles` lists are always capped at 200 entries
(`IMPACT_LIST_CAP`), regardless of any budget; `impactCount` and `risk` are
always exact. A capped list is flagged `impactedFilesTruncated: true`. The full
list is computed on demand where you ask for a specific file:

- the MCP `impact_analysis` tool,
- `archmap expose`,
- `archmap risk --json`,
- `archmap analyze --impact PATH`.

## The CI perf guard

`scripts/perf_guard.py` runs in CI on changes under `src/` and fails when
analysis gets slower in a way that matters:

1. **Scaling** (machine independent): analysis of a 4,000-file project must
   take at most 6x as long as 1,000 files (`--max-scaling`). Linear growth is
   about 4x; an accidental quadratic step is about 16x.
2. **Absolute**: compared with the matching row of `benchmarks/baseline.json`
   (`--max-ratio`, default 2.0), only when the file holds a row measured on the
   same platform. Today it holds Windows rows only, so on CI this check prints
   `no same-platform baseline, skipped`. It activates once a CI-measured row is
   committed.

```bash
python scripts/perf_guard.py --baseline benchmarks/baseline.json --files 5000 --shape cycle
```
