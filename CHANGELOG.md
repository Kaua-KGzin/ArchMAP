# Changelog

All notable changes to this project are documented in this file.

## [Unreleased]

### Fixed
- **Analyzing a directory that is itself a Python package lost almost every
  internal edge.** `archmap analyze src/archmap` read `from archmap.cache
  import ...` as the external package `pkg:archmap.cache`: the graph kept 2
  internal edges out of 322, still reported a 100% resolution rate, and
  `--fail-on-cycles` could not see cycles. This repository's own CI self-check
  runs exactly that command, so it could never fail. When the analyzed
  directory has an `__init__.py`, imports of its own name now resolve inside
  it (`pkg.cache` -> `cache.py`, `pkg` -> `__init__.py`); other packages are
  unaffected (`requests.utils` stays external even next to a `utils.py`).
  Report cache schema 8.
- **ArchMAP's own 13-file import cycle**, through `archmap/__init__.py`,
  `cache.py` and `core/parser/__init__.py`, is gone (health on this
  repository 58 -> 70). The version lives in `archmap/_version.py` (hatch and
  `scripts/check_tag_version.py` read it there), so the cache and the file
  index stamp their output without importing the package root. The import
  resolvers that `core/parser/__init__.py` and `core/parser/resolvers.py`
  both defined are one module now: 14 functions were copied byte for byte,
  and of the 4 that differed one copy was never called. The Python resolver
  test exercised the unused copy; it now tests the one the parser runs.

## [1.9.0] - 2026-12-01

### Changed
- **EF Core entity cycles weighed like code cycles.** Entities that reference
  each other from both ends of a relation (`Sale.Customer` /
  `Customer.Sales`) form a dependency cycle, the intended shape of an EF
  model. On a 242-file C#/TypeScript solution they were 3 of 6 cycles, each a
  high-severity finding. A cycle whose members are linked only by
  auto-property navigation properties is now an *entity navigation cycle*:
  `kind: "entity"` in `cycleDetails`, `metrics.entityCycleCount`, a
  low-severity finding, and 3 health points instead of 12 (code and entity
  cycles still share the 30-point cap, listed as separate drivers). Any other
  use of the other entity (a method call, a static member) keeps it a code
  cycle. C# only for now. `--fail-on-cycles` still counts every cycle.
- **The web UI opens big graphs grouped by folder.** A 242-file solution's
  file graph (389 nodes, 1,222 edges) was an unreadable hairball. Above 150
  files the Graph view now starts with one node per folder, cut at the
  shallowest depth that gives at least 8 folders (the first segment alone was
  just the solution's top-level projects), with edges summed per
  folder pair. Clicking a folder opens its files, or its sub-folders while it
  still has over 150 files (a 4,410-file project with a vendored C library
  opens in 0.5 s); a toolbar button switches between folders and all files.
- `improve` no longer flattens sub-folders of a file that is already in the
  right group (`src/auth/api/index.ts` stays `auth/api/index.ts` instead of
  `auth/api-index.ts`); only `src/`-style wrappers are still dropped.
- **`archmap risk` showed "Risk score: 0, Signals: none" for most files**, and
  the PR report's per-file `riskScoreDelta` was wrong for the same reason. Both
  looked a file up in `risks.top_risk_files`, which keeps only 15 entries, and
  read "missing" as "no risk": on a real 242-file project a file in a confirmed
  cycle scored 0 (it scores 33, `circular_dependency`), and a file entering or
  leaving the list showed its whole score as the change. A new
  `file_risk_scores(report)` rebuilds any file's score from the complete lists
  the report already stores, with the analyzer's own rules (no cache change);
  on two real projects it matches the top-15 entries exactly.
- **The CLI narrative is English by default.** `analyze`, `explain` and `serve`
  printed English output with a Portuguese summary and insights ("Cuidado: A
  arquitetura está em um estado instável"). They are now English; `--lang pt`
  or `ARCHMAP_LANG=pt` renders them in Portuguese, headings included. The
  report stores English, and the text is rendered from the report's data at
  print time, so a cached report never prints stale or mixed-language text.
- `archmap diff` and `archmap history` take the repository path positionally,
  like every other command (`archmap history .`, `archmap diff main HEAD .`);
  `--repo` still works, and giving two different paths is an error.
- `archmap context`: a matching file too big for the remaining budget now
  comes as an excerpt (line ranges around its matches, counted at their own
  size) instead of being skipped or, when it was the best file, being the whole
  answer. On ArchMAP itself, "impact analysis is slow on big graphs" used to
  return one 10,553-token file; it now returns 8 files in budget, with
  `impact_analyzer.py` second. New fields: `excerpt`, `fileTokens`.

### Performance
- **`archmap audit` skips code rules a file cannot match.** On a 4,410-file
  C project (a vendored ffmpeg) the audit took 36 s, 10.6 s of it in six C
  rules that found 46 matches: each pattern starts with a lookbehind, so the
  regex engine tried every position of the 70 MB instead of jumping to
  `strcpy` or `system`. Each rule now carries the literals one of which every
  match must contain, derived from its parsed pattern (40 of 42 rules), and is
  not run on a file without them. Same findings on 5,339 files from three
  projects; the rule scan went from 12.4 s to 2.9 s and the audit to 23 s.
- **`archmap audit` 18.9 s -> 5.3 s on a real 308-file repository** (with the
  gitignore fix above). The secret scan skips a rule when the literal every
  match of it contains (`AKIA`, `sk-ant-`, `://`...) is absent from the file:
  identical findings on 1,214 real files, 4.5x faster. `strip_comments` jumps
  between quotes and comment openers instead of walking every character:
  identical output (equivalence test against the old scanner on random and real
  sources), 13x faster; it is also used by the C#, Java, JS, Rust, PHP and C++
  regex parsers, so the parse stage of a C#-heavy project got about 18 % faster.

### Fixed
- **Health score: most projects past ~40 files lost 30 points by
  construction.** God modules and dependency explosions were the files above
  the project's own 90th percentile, so the top decile of any codebase was
  flagged and both penalties hit their caps: a 199-file C#/TypeScript
  solution had 23 "god modules" with 8 imports each, and `--fail-on-god-modules`
  failed on any project of that size. The thresholds are now absolute (20
  outgoing dependencies; 30 connections in total), and a stable file whose
  connections are at least 90% incoming (an enums or constants file) is no
  longer an explosion. The solution above now lists 6 god modules and 4
  explosions (its composition root with 59 imports, two services with ~30)
  and keeps its score; four other projects went 63 -> 78, 64 -> 87,
  70 -> 100 and 80 -> 99. Cached reports are invalidated (report schema 7).
- **Maven/Gradle and Jest tests counted as production code.** Only `tests/`
  and .NET test projects were skipped, so `src/test/java/...Test.java` and
  `__tests__/` files entered the graph: on a 66-file Spring Boot project they
  were 3 of the 11 god modules. `test/` and `__tests__/` are now skipped too,
  and still read for test-to-source mapping.
- **This repository's own `.archmap.toml` had its layer order upside down**
  (`cli = 1 ... utils = 7`, where lower means more foundational), so every
  `cli -> core` import was one of 86 reported layer violations. Now 0.
- **.NET test projects counted as production code.** `tests/` was skipped,
  but a test project such as `Acme.Api.Tests/` was not, so its files entered
  the graph. On a 242-file C#/TypeScript solution, 46 test files were 10 of
  the 26 god modules and 7 of the 27 dependency explosions, and lowered the
  health score (34; 39 without them). Folders ending in `.Tests`, `.Test`,
  `.UnitTests`, `.IntegrationTests` or `.Specs` are now skipped like
  `tests/`, and still read for test-to-source mapping.
- **`archmap context` on big repositories: slow, and led by hub headers.**
  On a 4,410-file project with a vendored C library, every call took 12.9 s
  (the analysis itself 1.3 s) and the top results were library headers with
  scores up to 6.5x the best match: a neighbor's shares from the ~1,100 files
  importing it were summed. A neighbor's score is now capped at its best
  matching neighbor's share, so it never outranks the files that bring it in.
  Only identifiers containing a task term are tokenized (found with
  `str.find` on the lowercased text), and BM25 length normalisation counts
  bytes: the same call now takes 2.7 s, with the project's own matching
  modules first. Rankings on a 242-file C#/TS solution are unchanged.
- **`explain` called a grade C project "well structured".** The insight said
  "Status: OK - Your architecture looks well structured" from a score of 70,
  while the health grade only calls 75 and up healthy (B); a 4,410-file
  project at 70/100 (C, 519 god modules) got both. The status now follows the
  grade: OK for A/B, warning for C/D, critical for F.
- **`archmap context` (and the MCP `get_relevant_context` tool) ranked the
  file named after the task too low.** On a real 242-file C#/TypeScript
  project, "change how receipts are printed on the TCP printer" put
  `TcpPrinterLink.cs` 12th, behind a frontend types file, and the default
  8,000-token answer left it out; "add a field to the sale return flow" put
  `SaleReturn.cs` 43rd. Three causes, each fixed and covered by a test:
  path terms were mixed into the body text, where BM25 saturation and length
  normalisation drowned them (now a separate bonus); adjacent task words did
  not match compound identifiers ("sale return" now also searches
  `salereturn`, matching `SaleReturn` and `sale_return`), and language
  keywords such as `return` were dropped from the task; and the neighbor share
  was also added to files that already matched, floating widely imported
  modules up (now only non-matching neighbors get it). The target file is now
  first in all five tasks measured on that project (was 12, 1, 43, 4, 3) and
  in four of six on ArchMAP's own source (the other two are second; was
  1, 6, 4, 1, 4, 4).
- **`archmap audit` reported code sinks in files git ignores.** It is git-aware
  for secrets (a secret in an uncommitted file is reported as local, at lower
  severity) but ran code and data-flow checks on every file, so a gitignored
  build bundle got a medium `CODE` finding and an untracked tooling script a
  high one. Code and data-flow checks now cover only the files git can commit
  (tracked, or new and not ignored); secrets are still reported everywhere.
  On a real 308-file repository the audit went from 18.9 s to 8 s and from 13
  to 11 findings, both removed findings being false positives.
- **`archmap improve` (and the map in `archmap explain`) misread .NET solutions.**
  A project folder such as `Archlab.Backend/` was taken for a file because of
  the dot, so on a real 242-file solution 199 files fell into a made-up
  `shared` group, another group was named `archlab`, and 240 files were to be
  moved, flattened and lowercased out of their projects. Now only the last
  path segment is a file; a file already in its group keeps its sub-folders
  and the folder's spelling; a token found in most paths (a solution prefix)
  no longer votes for a group; and test files stay in their test folder or
  test project. That solution now gets its five real projects as groups and
  no moves.
- **`archmap explain` contradicted itself.** It printed "Detected style:
  modular_monolith" and, a few lines below, "Style: General Project ... no
  common patterns" for a real .NET solution with `Services/`, `Domain/`,
  `Endpoints/` and `Data/` folders. The summary read only each file's
  top-level folder, so it never saw those. It now reads every folder of the
  path, knows `endpoints` (API) and `data` (persistence), prints the analyzer's
  style as "Style" and its own folder heuristic as "Folder layout".
- `archmap context` no longer pads the token budget with neighbors far less
  relevant than the best file (below 15 % of its score; measured on two real
  projects, every such pick was a neighbor with no match of its own, mostly an
  `__init__.py`). Files that match the task themselves are always eligible.
- **`analyze --estimate` was 3-9x too low on real projects.** Its coefficients
  came only from tiny synthetic Python/TypeScript files, with the per-KB term
  fixed at 0 and no C# row, so a 242-file C#/TS app got "<1 s (range <1 s -
  <1 s)" for a 1.3 s analysis. The per-KB term is now measured on real code
  (Python, TypeScript, C#), JavaScript uses the TypeScript row, and unmeasured
  languages use the C# row. On five real projects, three of them not used for
  the fit, the old estimate missed all five and the new one puts all five in
  range. `scripts/fit_estimate.py` keeps these measured terms when it refits.
- `archmap temporal` cut long paths on the right, printing
  `Archlab.Backend/Services/SaleService.c` and `.../Migrations/PdvDbContex`:
  the file name, the part that tells files apart, was what went. Long paths
  are now cut on the left (`…ab.Backend/Services/SaleService.cs`).

## [1.8.0] - 2026-11-30

### Added
- **Incremental analysis.** A repeat run reads and parses only the files that
  changed, and reuses the stored graph analysis when the resolved graph is the
  same. Two plain-JSON layers live under `.archmap/`: a per-file parse index
  (`files.json`, capped at 100 MB) and the report cache (`cache.json`). The
  report is identical to a `--no-cache` run apart from
  `metrics.analysisQuality.timingsMs` and `.incremental`. Measured on 20,000
  files (layered, Windows 11, 12 CPUs, Python 3.14.7): unchanged 1.9 s, one-file
  body edit 4.3 s, import edit 8.3 s; 1.7.0 took about 11 s for any edit. The
  goals were about 2-3 s and 6-7 s: they were targets and are not met; the
  remaining cost is the stat walk before parsing and import resolution.
  C# files are still read every run, and plugin parsers are never cached. The
  stored report is also not served when a file the import resolvers read
  (`resolverInputs`, such as `go.mod`) changes. See
  [Performance](performance.md).
- **`scripts/benchmark.py --incremental`, `--runner TAG`, `--markdown [PATH]`**
  time repeat runs and keep per-runner baseline rows; a manual benchmark
  workflow runs on the CI runner. `perf_guard.py --runner` compares only rows
  from the same runner.

### Changed
- `[analysis] cache = false` is now honoured everywhere (CLI, `watch`, `serve`,
  MCP and the Python API).
- The report cache schema is now 5 and its size cap is 256 MB (was 50 MB, which
  stopped caching around 20,000 files).
- Parse failures are listed in a deterministic (sorted) order.

### Removed
- The legacy `project_parser` module and `ParseCache`. A stray
  `.archmap-cache.json` left by older versions is no longer read and can be
  deleted.

### Fixed
- **A same-size edit within one filesystem timestamp tick could be served a
  stale cached report** (pre-existing). The stat fingerprint is no longer
  stored while a source file or resolver input is less than 2 s older than the
  scan; the next run re-checks those files and re-arms the fast path.

## [1.7.0] - 2026-11-27

### Added
- **`archmap analyze --estimate`** predicts time (with a range), the peak
  Python heap (a `tracemalloc` peak, labelled as such) and the reductions a
  budget would force, without analyzing anything. Text by
  default; `--estimate --format json` prints JSON only on stdout. The estimate
  calibrates to the current machine (at most 0.5 s).
- **Progress line with an ETA** on stderr for runs expected to take more than
  5 s. The ETA covers the whole run (parsing plus the later stages, each shown
  by name with a shrinking ETA). Only on a TTY and never with `--quiet`; piped
  output and the MCP server never get it. A closed stderr never aborts a run.
- **Soft time budget**: `archmap analyze --time-budget SECONDS` and
  `[analysis.limits] time_budget_seconds` in `.archmap.toml` (`0` = no limit,
  negative rejected; the CLI flag wins over the config). Parsing is never cut
  short, so a run can overshoot. When time runs out, impacted-file lists are
  dropped (`impactCount` and `risk` stay exact) and centrality is sampled to 64
  files or skipped. Every reduction is announced: a `QUAL-*` finding (category
  `budget_reduction`), a `[budget] ...` line on stderr for every CLI command
  that runs an analysis (`analyze`, `diff`, `explain`, `risk`, `watch`,
  `serve`, `memory`, ...; never on stdout, never with `--quiet`), and
  `metrics.analysisQuality.budget` / `reductions`. Reduced runs are never cached.
- **`archmap diff --time-budget`**, and `diff` honours `[analysis.limits]`: each
  of the two git refs gets half of the budget.
- **MCP: 120 s default time budget**, a `time_budget` argument on the eleven
  analysis tools, `diff_architecture` included (`0` = no limit; argument >
  `.archmap.toml` > default), and a `notice` in the response whenever something
  was reduced or the 120 s default is the active budget.
- **Per-stage timings** in `metrics.analysisQuality.timingsMs` (`discover`,
  `parse`, `cycles`, `impact`, `risk`, `testMapping`, `centrality`, `findings`).
- `scripts/benchmark.py --markdown` renders the saved baseline as a table, and
  `scripts/perf_guard.py` guards against regressions in CI (scaling ratio, plus
  an absolute check once a same-platform baseline row exists).
- New [Performance](https://kaua-kgzin.github.io/ArchMAP/performance/) page.

### Changed
- **Impact analysis is computed on strongly connected components**, so a large
  cycle no longer costs a BFS per file. Impact stage on 5,000 cyclic files:
  13,661 ms -> 28.7 ms (1,000 files: 636.7 ms -> 5.2 ms). Results are identical.
- **`impactedFiles` is capped at 200 entries** (`IMPACT_LIST_CAP`), always.
  `impactCount` and `risk` stay exact and a capped list is flagged
  `impactedFilesTruncated`. The full list is returned on demand by the MCP
  `impact_analysis` tool, `archmap expose`, `archmap risk --json` and
  `archmap analyze --impact`.
- **Faster discovery and parsing**: parse -63 % warm; discover -55 % warm and
  -84 % cold (about 5.1 s -> 0.8 s on 2,000 fresh files, by overlapping file
  reads). 20,000 layered files: 14.65 s -> 8.28 s.
- **The analysis cache schema is now 4.** Caches written by older versions are
  invalidated and rebuilt on the first run; nothing to do on your side.
  The time budget is not part of the cache key: only full reports are cached,
  so the CLI and the MCP server share one cache entry instead of overwriting
  each other (a hit is re-stamped with the current call's budget).

## [1.6.0] - 2026-11-25

### Security
- **The Docker image no longer runs as root.** It now runs as an unprivileged
  `archmap` user (UID 1000). Cache writes into the mounted project were already
  best-effort, so a read-only or foreign-owned mount still analyzes; pass
  `--user "$(id -u):$(id -g)"` to run as yourself (see Installation).
- **CI tokens are read-only by default.** `ci.yml` and `publish.yml` now declare
  `permissions: contents: read`; the PyPI job keeps only `id-token: write`.
- **Docker release actions pinned by commit SHA** (`login`, `metadata`,
  `setup-buildx`, `build-push`), like the PyPI and GitHub Release actions
  already were. Dependabot keeps them current.
- **New `docker-smoke` CI job** builds the image on every PR, checks it is not
  root, and analyzes a read-only mounted project, so a broken Dockerfile shows up
  before a release tag instead of during one.
- Personal Claude Code files (`.claude/settings.local.json`, `.claude/projects/`)
  are no longer tracked; they held local permissions and absolute paths.
- **The ArchMAP GitHub Action (`action.yml`) pins its own dependencies by
  commit SHA** (`actions/setup-python` v7.1.0, `github/codeql-action/upload-sarif`
  v4.39.4). It runs inside other people's workflows, so a moved upstream tag
  could otherwise change what runs there. Same versions as before; Dependabot
  keeps them current.

### Added
- **PR report: the architecture delta as one pull-request comment.** The
  GitHub Action's new `comment: "true"` input analyzes the PR's base commit
  (via `git worktree`, same ArchMAP version) and posts, then keeps editing, one
  comment with health and grade base → head, tested-file ratio, new and
  resolved findings, new structural bottlenecks and files that lost their
  tests. It also lands in the job summary. It runs when a quality gate failed
  the analysis, and never fails the job itself: fork and Dependabot PRs
  (read-only token) get the summary and a warning. Needs
  `pull-requests: write`; see `docs/github-action.md`.
- **`archmap diff --format {text,json,markdown}` and `--out`.** `markdown` is
  the PR comment, so the same report works outside GitHub. `--json` stays as an
  alias of `--format json`.
- **Findings in the JSON report, with a stable `key`.** `archmap analyze --out`
  now writes `findings`. Each has a `key` (category plus file, source/target
  edge, or sorted cycle members) that matches the same finding across runs,
  unlike the positional `ARCH-001` IDs. Comparing two snapshots lists new and
  resolved findings, the tested-file ratio and lost test coverage
  (`findingsComparable`, `findings`, `bottlenecks`, `tests`, `grades`); a
  snapshot from 1.5.0 or older still compares, with `findingsComparable: false`.
- **`archmap-version: source`** in the GitHub Action installs the ArchMAP that
  ships with the action instead of the PyPI release.
- **Structural bottlenecks: betweenness centrality on the file graph.** Fan-in
  and fan-out (and therefore `riskScore`) count who touches a file, not how
  many dependency chains pass *through* it. Every file node now carries
  `betweenness`, the share of connected import chains whose shortest route
  crosses it; `metrics.centrality` gives the method, `connectedPairs` and the
  top 10; and files on at least 10% of the chains become `GRAPH-*` findings
  (`structural_bottleneck`, at most 5, test files excluded). It is pure Python
  (Brandes), exact up to 1000 files and deterministically sampled above that:
  1-24 ms on 59-239 file projects and 347 ms on a 4411-file C/C++ tree. Risk
  scores and health are unchanged. Real hits include a .NET API class on
  32.5% of the chains, a React `Layout` on 30.1% and a NestJS `app.module.ts`
  on 21.4%. .NET test projects (`*.Tests`, `*.UnitTests`,
  `*.IntegrationTests`) now count as test directories for test mapping.
- **Test mapping: which files have a test, and which important ones do not.**
  `tests/` used to be skipped entirely, so ArchMAP could rank a file as the
  riskiest in the project without knowing that no test touched it. Test files
  are now read, but not graphed, and mapped to the files they import or are
  named after (`test_foo.py`, `foo_test.go`, `foo.spec.ts`, `FooTest.java`, ...).
  New outputs: `testedBy` on each file node, `metrics.testMapping`
  (`testFiles`, `testedFiles`, `untestedFiles`, `testedRatio`), and `TEST-*`
  findings (`untested_critical_file`, confidence 0.7) for up to 10 top-risk
  files with no test. MCP `list_findings` accepts `domain: "testing"`. Risk
  scores and architecture health are unchanged, as reports on six real repos
  confirm. Python tests resolve against the project's top-level package
  roots, so `from pkg.x import y` in `tests/` finds `src/pkg/x.py`: on ArchMAP
  itself 97 of 101 test files resolve, and 84 of 117 source files are mapped.
  Test files are part of the report-cache fingerprint.
- **`analyze` honours `.gitignore`** (`[analysis] respect_gitignore`, on by
  default). Only a fixed list of directories and `ignore_dirs` used to be
  skipped, so framework build output, fetched vendored trees and tool
  folders entered the graph whenever their names were not on that list.
  Across 16 local repos that removed, for example, 244 Next.js bundle files
  from `.next/` in one monorepo (349 -> 102 analysed files), 124 files of a
  downloaded `godot-cpp`, .NET `obj/` output and `.claude/skills`; repos with
  no such directories are unchanged. ArchMAP asks git itself
  (`ls-files --others --ignored --exclude-standard --directory`), so nested
  `.gitignore` files and negations match `git status`. Fully ignored
  directories are pruned unwalked, and tracked files are always kept. Outside
  a git work tree this does nothing; the call costs about 30-50 ms. `expose`
  is unaffected, because its endpoint scan reads git-ignored `.env` files on
  purpose.

### Fixed
- **`archmap diff --snapshot-a/--snapshot-b` crashed on reports written by
  `archmap analyze --out`** (`AttributeError: 'str' object has no attribute
  'get'`): the export stores full nodes under `detailed`. Snapshots are now
  normalized on load. The documented snapshot mode had no test; a round trip
  analyze → diff now covers it.
- The analysis cache schema is bumped, so reports cached by the same version
  are recomputed with the new finding `key`.

## [1.5.0] - 2026-11-21

### Added
- **Network observation snapshots + `archmap network diff`** — `netscan` and
  `expose` results were fire-and-forget: every run re-scanned from scratch
  and there was no way to ask "what changed since last time" the way
  `archmap diff` already answers that for code. `archmap netscan`/`archmap
  expose` now accept `--snapshot`, which stores the report verbatim under
  `<path>/.archmap/network/` (same `.archmap/` convention `archmap memory`
  writes into), one timestamp-named JSON file per scan, pruned to the 30
  newest. Opt-in on purpose — a scan writing into your project by default
  would be a surprise.
- **`archmap network diff` / `archmap network list`** — diffs two stored
  snapshots: ports opened and closed, services and risk levels that changed
  on a port that stayed open, hosts that appeared or disappeared, and
  `[network.rules]` drift violations that are new or resolved. Snapshots are
  referenced as `latest`, `previous`, an age index, or a file path
  (`--from`/`--to`). Because both report shapes are normalized into one
  observation per `host:port/protocol` first, a bare `netscan` snapshot and
  a correlated `expose` snapshot of the same target diff cleanly against
  each other. `--fail-on-new-ports` makes it a CI gate; `--json`/`--out`
  give the machine-readable diff.
- **`archmap memory` network section** — when the project has a stored
  network snapshot, the digest now folds in its drift violations and
  notable exposed services, so an AI agent's session-start context covers
  network exposure without a separate command or MCP call. "Notable" means
  the network rates the port risky, correlation rated the finding
  `high`/`critical`, a config literal in the codebase points at it
  (confidence ≥ 0.7), or it breaks a declared `[network.rules]` boundary —
  a `/24` with fifty boring open ports can't crowd out the code-side
  digest. The section carries the snapshot's `capturedAt` so an agent can
  judge staleness, and is absent entirely for projects that never scan;
  `--no-network` opts out even when a snapshot exists.
- **Public helpers** — `archmap.core.exposure` now exports `save_snapshot`,
  `list_snapshots`, `load_snapshot`, `resolve_snapshot`, `latest_snapshot`,
  and `diff_network_snapshots`.

- **Network exposure view in the web UI** — the last open item of the
  v1.5.0 slice. `[network.rules]` drift and `NET-*` findings came only from
  `archmap expose`, and `archmap serve` only ever runs `analyze`, so they had
  no surface in the browser. A new **Network exposure** view reads the
  latest snapshot stored by `--snapshot` and diffs it against the previous
  one. It shows hosts, open ports (most urgent first: drift, then
  high/critical), `NET-*` IDs, confidence, drift violations, ports *new*
  since the last scan, and ports closed since then. The view **never scans**:
  a scan started from an HTTP handler would block the UI and turn the server
  into a port scanner for anyone who can reach it. It is served by a
  **local-only POST `/api/network`**, the same guard as the toolkit
  endpoints, because a network's hosts and open ports must not be readable
  from another machine when `serve` binds `0.0.0.0` (Docker). The list is
  capped at 500 ports, and the summary still counts every port. Translated
  into all 6 UI languages.

### Fixed
- **File discovery walked every ignored directory before discarding it.**
  `analyze`, the report cache and `expose`'s endpoint scanner listed the whole
  tree with `rglob("*")` (plus one `is_file()` call per entry) and only then
  dropped `node_modules`, `.git`, `.venv` and the configured `ignore_dirs`. On
  a NestJS project with 97 source files and ~29k files in `node_modules`, 86%
  of an 11.5 s `analyze` was spent there, and a cache hit still cost 5-10 s
  because the fingerprint repeated the walk. Ignored directories are now
  pruned before they are listed (`walk_project_files`): the same project
  analyses in 0.76 s and a cache hit takes 0.37 s, with byte-identical
  reports. The cache fingerprint also honours `analysis.ignore_dirs`, so a
  regenerated file in an ignored directory no longer forces a re-analysis, and
  an `ignore_dirs` entry written as a path (`src/gen`) now matches its last
  segment in `analyze` as it already did in `expose`.
- **`archmap audit` scanned untracked framework build output.** Only a fixed
  list of build dirs (`dist`, `build`, `target`, ...) was skipped when git did
  not track them, so `.next/`, `.nuxt/`, `.svelte-kit/`, `.vercel/`, `.turbo/`,
  `.output/`, `.angular/`, `.gradle/` and .NET `obj/` were audited. On a Next.js
  app this produced high TAINT findings inside Next's own bundled server chunks
  (`.next/dev`) and spent 431 of 558 scanned files on generated code. They are
  now skipped like `dist/`, and still audited when git tracks them.
- **`archmap serve` exited 1 on a read-only project.** It wrote the report files
  (`.codeatlas/graph.json`, ...) before listening, so the Docker image run with
  `-v repo:/project:ro` died with `EROFS` and never served the UI. A write failure
  is now a warning and the UI is served anyway.
- **The Docker image logged nothing while serving.** Python block-buffers stdout
  without a TTY, so `docker logs` stayed empty — not even the Web UI address. The
  image now sets `PYTHONUNBUFFERED=1`.
- **`archmap serve --host 0.0.0.0` advertised loopback to the Arch Hub silently.**
  From a container or another machine the Hub cannot reach that address (or reaches
  something else on the same port). Serve now warns to set `ARCHHUB_PUBLIC_URL`,
  like System-PVD does.
- **Arch line adapter: a down Hub was polled every 2s forever in register-only
  mode.** With `ARCHHUB_HEARTBEAT_SECONDS=0` the retry backoff was capped at
  `max(heartbeat, 2)` = 2 seconds, so the exponential backoff never grew and
  an unreachable Hub got hit twice a second per system. The ceiling is now the
  heartbeat period when there is one, and `MAX_RETRY_SECONDS` (300s) when
  there isn't. `_run()` had no test coverage at all, which is why this went
  unnoticed; the backoff schedule is now pinned for both modes.
- **Arch line adapter: a rejected heartbeat counted as a successful one.**
  Only HTTP 404 sent the adapter back to registration, so a 401/403 from a
  rotated or mis-scoped token — or any 5xx — left `archmap serve` heartbeating
  into a Hub that refused it, silently, forever, while the Hub's `stale-after`
  window quietly marked it down. Now only 2xx keeps the registration; 404
  re-registers as before, and every other status warns once and re-registers.
- **`archmap hub-report` crashed on a report with null metrics.**
  `build_architecture_payload` called `int()` straight on `filesAnalyzed` and
  `circularDependencyCount`; a key that was present but `null` raised
  `TypeError` (not caught by the `URLError/OSError/ValueError` handler around
  the publish), failing the CI job instead of publishing a zero. Values that
  aren't usable numbers now coerce to `0`, and a non-string `grade` to `null`.
- `_slugify` could emit a trailing hyphen when a long directory name was cut
  at 63 characters, because the strip ran before the truncation.
- Two tests only failed on Windows, which made the local suite red at baseline
  regardless of the change under test: `test_audit.py` wrote invisible Unicode
  with no `encoding=` (cp1252 can't encode U+200B/U+202E) and
  `test_cli_server.py` set `HOME` where `Path.expanduser()` reads `USERPROFILE`.
- **tsconfig aliases were only read from the project root, with no `extends`.**
  In a monorepo the `@/*` alias lives in `apps/web/tsconfig.json`, so every
  `@/components/...` import became a fake external package (`pkg:@/components`)
  and the internal edge was lost. On one real Next.js monorepo that was 105
  edges into 5 fake packages: the internal graph more than doubled (121 -> 263
  edges) once resolved, with no legitimate edge lost. Each file now uses the
  nearest `tsconfig.json`/`jsconfig.json`; relative `extends` chains are merged
  (child overrides parent, cycles are cut); `baseUrl`, `outDir`, `rootDir` and
  `include` are rebased against the config that declares them; and `paths`
  without `baseUrl` resolve against their own config (TypeScript 4.1+). Configs
  are read and parsed once per analysis instead of once per resolved file.
- **C/C++ include resolution scanned every file for each `#include`.** The
  `-I`-style fallback (`"foo/bar.h"` found at `include/foo/bar.h`) tested
  every project file with `endswith`, once per unresolved include and again
  in the per-entry unresolved check: 109 million calls on a 4411-file tree
  with ffmpeg sources. A basename index, built once per file set, narrows the
  check to files with the same name. That analysis drops from 46 s to 27 s,
  and the rest is tree-sitter parsing. Three other C/C++ repos are 15-60%
  faster. All four reports are byte-identical.

## [1.4.2] - 2026-11-02

### Fixed
- **GitHub Action (`action.yml`) installed the wrong package.** It ran
  `pip install archmap`, which is an unrelated third-party project on PyPI
  (`archmap` 0.5), instead of `KG-ARCHMAP`. It now installs `KG-ARCHMAP`
  (pinned with `archmap-version` when given).
- **Action `fail-on-explosions` input crashed the run** — it passed
  `--fail-on-explosions`, which `archmap analyze` does not accept; it now maps
  to `--fail-on-dependency-explosions`.
- **Action `sarif: true` crashed the run** — it passed the path to the boolean
  `--sarif` flag; it now uses `--sarif --out-sarif <path>`.
- Action inputs are passed to the shell through `env` instead of `${{ }}`
  interpolation (no script injection, paths with spaces work), outputs are
  written even when a quality gate fails, the SARIF is uploaded in that case
  too, and `health-score` is empty (not a fake `100`) when the report is
  unreadable.
- Docker image OCI labels pointed to `github.com/KGzin/ArchMAP`.

### Changed
- Python 3.14 is now tested in CI and declared in the classifiers; the Docker
  image is built on `python:3.14-slim`.
- `express` 5.3.0 (lockfile: `body-parser` 2.4.0, fixes GHSA-27r3-jxmh-p828,
  high-severity DoS). `engines.node` raised to `>=22` (Node 20 is EOL).
- Dev tool minimums raised to the versions CI runs (pytest 9, pytest-cov 7,
  ruff 0.17, mypy 2, pip-audit 2.10); `mkdocs-material>=9.8`.
- **Release workflows refuse a tag that does not match the package version.**
  `publish`, `release` and `docker` now fail first when the pushed `vX.Y.Z`
  differs from `archmap.__version__` (v1.4.1 and the first v1.4.2 tag were both
  cut before the bump, so they built the previous version and PyPI skipped
  the upload).
- Third-party actions that hold release credentials are pinned by commit SHA:
  `pypa/gh-action-pypi-publish` v1.14.3 (it was on the mutable
  `release/v1` branch, with `id-token: write`) and
  `softprops/action-gh-release` v3.0.3 (`contents: write`). Dependabot keeps
  SHA pins up to date.

## [1.4.1] - 2026-10-21

### Added
- **Interprocedural taint analysis (`TAINT-*`) in `archmap audit`** — follows
  untrusted input (HTTP request data, NestJS/Spring/ASP.NET/FastAPI/Next.js
  handler parameters, browser URL/DOM, argv/stdin) through assignments,
  string building, destructuring and calls, across files, to SQL, shell,
  eval, template, deserialization, path, SSRF, XSS, redirect, NoSQL and regex
  sinks. Python is read from the standard-library AST; JS/TS, C# and Java by a
  dependency-free statement reader. Function summaries are solved to a
  fixpoint and callees are resolved only within the caller's dependency-graph
  neighbourhood. Findings carry the full flow, call chain, CWE and fix;
  sanitizers, bound parameters, fixed-host URLs and suppressions are honoured.
  `--no-taint` to skip; counted in the web UI, SARIF and the MCP tool.
- **`archmap audit` code checks (`CODE-*`)** — offline, stdlib-only SAST pass
  with ~40 CWE-tagged rules across Python, JS/TS, C/C++, C#, Java, Go, Rust and
  PHP: command/code injection, SQL built by concatenation/interpolation, unsafe
  deserialization, disabled TLS verification, weak crypto, raw HTML sinks,
  memory-unsafe C calls. One finding per rule and file with line, CWE and fix;
  honours `archmap-ignore` / `nosemgrep` / `nosec` / `NOSONAR` suppressions;
  `--no-code` to skip. Shown in the web UI audit view and the `audit_project`
  MCP tool.
- **`archmap audit --sarif PATH`** — SARIF 2.1.0 with CWE tags and
  `security-severity`, ready for GitHub code scanning.
- **Context-aware secret ranking** — secrets in test code, templates/docs
  (`.env.example`) and CI config are kept but downgraded; placeholder URL
  credentials (`postgresql://user:password@localhost`) are no longer reported.
- **Vendored code detection** — files under `vendor/`, `third_party/`, `ext/`,
  `imgui/`, ... stay in the graph but are excluded from risk ranking,
  thresholds and complexity normalization (`metrics.vendoredFiles`).
- **Arch line mark in the web UI** — the shared Arch line signature
  (System-Arch `brand/`) at the bottom of the nav rail, linking to the line's
  contract; tooltip translated in all six UI languages.
- **Arch line integration** — `archmap serve` registers itself in the Arch Hub
  (System-Arch) when `ARCHHUB_URL` is set, then keeps itself `UP` with heartbeats.
  Opt-in, stdlib-only, and an unreachable Hub never affects the server.
  Contract: System-Arch `docs/ARCH-LINE.md`. Manifest: `arch.json`.
- **`archmap hub-report`** — analyzes a project and publishes score, grade,
  files, cycles and findings to the Arch Hub
  (`POST /api/v1/systems/<id>/architecture`). The id comes from `--system-id`,
  `arch.json` or the directory name; commit/ref default to the GitHub Actions
  variables; writes a GitHub step summary. Without `ARCHHUB_URL` it only prints;
  `--strict` makes publish failures fail the job.

### Fixed
- **C# resolution invented dependency cliques** — `using Ns;` linked a file to
  *every* file in the namespace. Resolution now uses a project type index:
  edges only to types actually referenced (via usings, `global using`, own and
  parent namespaces, fully qualified names, extension methods, `[Attr]` →
  `AttrAttribute`), ignoring nested private types, enum members and other
  `partial` parts. On a real 170-file ASP.NET backend: 2371 → 767 edges and the
  phantom service cycles disappeared.
- **JS/TS dotted basenames never resolved** — `./user.service`,
  `./app.module` (NestJS/Angular) were treated as already having an extension.
  ESM `./util.js` → `util.ts`, stylesheet/asset imports, and `../dist/*` imports
  (mapped back through tsconfig `outDir`/`rootDir`) are handled too. A real
  NestJS repo went from 61% to 100% resolution.
- `archmap analyze --no-cache` was ignored; cached reports were also served
  across ArchMAP upgrades (the fingerprint now includes the version).
- `--show-unresolved=all`, suggested by the CLI itself, was rejected.
- `archmap audit` skipped `tests/`, `examples/` and git-tracked build output
  (`dist/`, `build/`, ...) because it reused the analyzer's ignore list; a
  secret committed there went unreported.
- `npm run serve:web` crashed on start: `web-ui/server.js` had the top of
  `startWebUi` pasted twice; a missing browser opener (headless Linux,
  containers, Termux) killed the server; `dev-server.js` served a
  non-existent `web-ui/static`. It now binds `127.0.0.1` by default, like
  `archmap serve`.

### Security
- npm: removed the unused `fast-glob` dependency (and with it the vulnerable
  `braces`/`micromatch` chain); `npm audit` is clean.
- npm: `proxy-addr` (critical IP-spoofing advisory) fixed via `npm audit fix`;
  `qs` 6.16.1 and `body-parser` 2.3.0 (supersedes dependabot #45 and #47).

## [1.4.0] - 2026-10-17

Reverse engineering, analysis-quality measurement, and a much deeper AI-agent
surface. Driven by the October 2026 market-trends research
(`docs/research/market-trends-2026-10.md`). Still zero runtime dependencies.

### Added
- **`archmap inspect`** — static reverse engineering for any file or folder.
  Format identification by magic bytes (ELF, PE, Mach-O thin/universal,
  WebAssembly, DEX, Java class, `.pyc`, APK/JAR/OOXML, ZIP, tar,
  gzip/bzip2/xz/zstd, 7z, RAR, SQLite, PDF, images, pcap, LLVM bitcode, ...),
  MD5/SHA-1/SHA-256, sampled entropy profile, and per-format parsing:
  - **ELF**: segments, sections with entropy, `DT_NEEDED`, SONAME,
    RPATH/RUNPATH, imported/exported symbols (incl. IFUNC), language hints,
    and mitigations (NX, PIE, RELRO none/partial/full, stack canary,
    FORTIFY_SOURCE). Validated against `readelf`.
  - **PE**: PE32/PE32+, subsystem, compile time, sections with entropy,
    imports and delay imports (names + ordinals), exports, .NET marker,
    Authenticode presence, packer hints, ASLR/high-entropy ASLR/DEP/CFG.
    Validated against `objdump`.
  - **Mach-O**: universal slices, dylibs, install name, rpaths, segments,
    PIE/executable-stack/code-signature/encryption flags.
  - **WebAssembly**: imports/exports, function count, custom sections, and
    `producers` metadata (exact language/compiler versions).
  - **Data**: JSON/JSONL schema inference, CSV column types, SQLite tables,
    columns and row counts (opened read-only, `immutable=1`), ZIP/APK/JAR
    contents (dex files, native libraries per ABI), tar and gzip metadata,
    with red flags for zip-slip paths, links escaping the archive, setuid
    files, device nodes, and decompression bombs.
  - **Directories**: file inventory plus a binary→library linkage graph
    (libraries inside the tree resolve to real files by name/SONAME).
  - Findings as `BIN-*` in the unified model; `--fail-on SEVERITY` CI gate.
  - Bounds-checked parsing: a truncated or hostile file degrades the report
    (`errors`/`limitations`) instead of crashing; covered by deterministic
    truncation/mutation fuzz tests.
- **`archmap hexdump`** (`hexdump -C` layout, hex/negative offsets) and
  **`archmap strings`** (ASCII + UTF-16LE, `--interesting` classification
  into URLs, IPs, paths, registry keys, shell commands, crypto, toolchain
  markers, and redacted secrets; UTF-16 runs no longer start inside an
  ASCII string as with `strings -el`).
- **`archmap audit`** — offline, git-aware secret detection (`SEC-*`;
  committed secrets outrank untracked local files; values always redacted)
  and AI-agent configuration audit (`AGENT-*`): insecure or unpinned MCP
  servers, plaintext MCP credentials, `bypassPermissions`, wildcard and
  interpreter-wildcard permissions, auto-enabled project MCP servers, hooks
  that pipe downloads into a shell or call the network, and invisible
  Unicode in `CLAUDE.md`/`AGENTS.md`/`.cursorrules` ("Rules File Backdoor").
- **`archmap context "<task>"`** — ranks the files to read for a task with
  identifier-aware BM25, spreads score to direct imports/dependents in the
  dependency graph, and packs results into a token budget with reasons and
  best-matching lines.
- **`archmap commands --json`** — machine-readable catalog of every command
  and option, generated from the live parser.
- **Analysis-quality metrics** — `metrics.analysisQuality` reports files
  discovered vs. parsed, coverage, parse failures (file, language, error),
  decode failures, oversized files skipped, per-language import resolution,
  timings, and an overall confidence. Gaps become `QUAL-*` findings, are
  shown in the summary and in `archmap memory`, and can gate CI with
  `--min-coverage PCT` and `--max-parse-failures N`. Previously these files
  vanished from the graph silently.
- **MCP server: 8 → 15 tools** — `get_relevant_context`,
  `get_analysis_quality`, `list_findings`, `inspect_path`, `hexdump`,
  `extract_strings`, `audit_project`. File tools resolve paths (and
  symlinks) inside the project root and refuse anything outside it.
- **Claude Code plugin + portable agent skill** (`plugins/archmap/`) —
  bundles the MCP server, a fail-safe `SessionStart` hook that injects
  `archmap memory --print`, and an `archmap` skill covering the architecture,
  context, reverse-engineering, and audit workflows. Install with
  `/plugin marketplace add Kaua-KGzin/ArchMAP` or, for Cursor/Codex/OpenCode,
  `npx skills add Kaua-KGzin/ArchMAP --skill archmap`. A test keeps the
  plugin version in sync and fails if the skill omits or invents a tool.
- **Market-trends research** (`docs/research/market-trends-2026-10.md`).
- **Web UI: five new views** in `archmap serve`, in all six UI languages and
  the mobile layout:
  - **Analysis confidence** card in Insights (and a Confidence KPI) showing
    parse coverage, parse failures with errors, skipped files, and
    per-language import resolution.
  - **Findings**: every `ARCH-*`/`QUAL-*` finding (plus `SEC-*`/`AGENT-*`
    after an audit) with severity counts, domain/severity filters, evidence,
    and *Show in graph*.
  - **Task context**: the `archmap context` ranking in the browser, with
    matching lines and *Highlight in graph*.
  - **Inspect files** plus an **Inspector** canvas tab: file reports with
    mitigation chips, a clickable entropy profile, a paged hexdump, a
    filterable strings table, and for folders the binary→library linkage
    graph.
  - **Security audit**: runs `archmap audit` and lists the findings.
  The new views live in `web-ui/static/toolkit.js`; a test keeps their
  translations complete in every language and their element IDs in sync.
- **Web API**: `POST /api/context`, `/api/inspect`, `/api/hexdump`,
  `/api/strings`, `/api/audit` (loopback only; file paths confined to the
  analyzed project).

### Changed
- **`archmap serve` requires `Content-Type: application/json` on every
  `POST`** and answers `415` otherwise. This blocks cross-site request
  forgery: a page on another origin can't send that header without a CORS
  preflight, which the server never approves. The web UI already complies;
  scripts that call the API need the header, e.g.
  `curl -X POST http://127.0.0.1:3000/api/reanalyze -H "Content-Type: application/json" -d "{}"`.
- `.canvas-panel` now sizes its column with `minmax(0, 1fr)`, and the canvas
  toolbar drops its redundant title and button labels between 961 and
  1600 px, so wide content (hexdumps, extra tabs) no longer pushes the
  toolbar out of view.
- The plugin, `package.json`, and `package-lock.json` versions now match the
  Python package (the npm manifests had drifted to 1.1.0 and 0.4.0-beta.0); a
  test keeps every version declaration in sync.

### Fixed
- Lint errors (`ruff check .`) left by v1.3.0: an unused import in
  `core/exposure/correlate.py` and two over-long lines in
  `tests/test_findings.py`.

## [1.3.0] - 2026-08-13

### Added
- **Unified findings model** — consolidates code-side architectural risks
  (god modules, layer violations, dependency explosions, custom rule
  violations) and network-side findings (open ports, drift violations) into
  one stable `Finding` shape with consistent `id`, `domain`, `category`,
  `severity`, `confidence`, and `evidence` fields. Code findings get
  deterministic IDs (`ARCH-001`, `ARCH-002`, ...) and all inherit
  `confidence: 1.0` (static analysis is deterministic). Network findings
  get `NET-*` IDs and retain their variable confidence scores from endpoint
  scanning. Existing `risks`, `architecture.ruleViolations`, and
  `expose.findings` consumers remain unchanged; the new unified
  `AnalysisResult.findings` list is additive and ready for follow-on roadmap
  items (memory network section, network diff, web UI rule panels) without
  breaking any current integration.
- **`archmap.core.analyzer.findings` module** — new `build_code_findings()`
  transforms architecture/risk/cycle data into the unified Finding list, and
  exports `SEVERITY_LEVELS` and `max_severity()` helper (deduplicating prior
  ad hoc severity ranking from correlate.py). Public API: stable Finding
  TypedDict in `archmap.types`.

### Fixed
- **`archmap init --from-analysis` layer hints** — was reading
  nonexistent `fromLayer`/`toLayer` fields off layer-violation entries,
  always silently returning empty strings. Now correctly reads
  `sourceLayer`/`targetLayer` (the actual keys produced by risk_analyzer)
  so derived `archmap.toml` hints reflect observed layer violations.

## [1.2.0] - 2026-08-12

### Added
- **`archmap memory`** — renders the project's architecture (health score,
  top risk files, cycles, layer/rule violations) into a compact markdown
  digest (default `.archmap/memory.md`) meant for AI coding agents to read
  at session start instead of re-exploring the codebase from scratch.
  Reuses `archmap analyze`'s own fingerprint cache, so repeat calls after a
  no-op edit are nearly instant, and writes are idempotent (a call that
  finds no architectural change skips rewriting the file rather than
  touching its mtime over a timestamp-only diff). `--print` prints the
  digest instead of writing a file (for a Claude Code `SessionStart` hook
  to inject straight into context); the default write behavior pairs with
  a `PostToolUse` hook to keep the file fresh after every edit — see
  `docs/cli/memory.md` for ready-to-paste hook config. Also exposed as a
  new `get_project_memory` MCP tool (8 tools total) for agents that use MCP
  instead of hooks.
- **`archmap expose` confidence scoring** — every finding now carries a
  `confidence` (0.0–1.0) and `confidenceReasons`. A new endpoint scanner
  (`core/exposure/endpoint_scanner.py`) looks across the project (source
  files, `.env` files, and common config formats) for literal connection
  endpoints — URIs with a known scheme (`redis://host:6379`) and paired
  `*_HOST`/`*_PORT` config keys — and an exact host:port match against the
  scanned target is much stronger evidence than the existing service-name-
  to-package-import guess, which now only backs the lowest confidence tier.
- **Network rules & drift detection** — `.archmap.toml` gains a
  `[network.rules]` section (`forbid`/`allow`, same `"source-tag ->
  target-tag"` syntax as `[architecture.rules]`) to declare which parts of
  the codebase are expected to talk to which network services. When a
  high-confidence connection (one ArchMAP can attribute to a specific file)
  breaks a declared rule, `expose` flags it as a `driftViolation` on that
  finding, bumps its severity to at least `high`, and lists it in a new
  top-level `driftViolations` array — "declared vs. observed architecture"
  extended past the codebase to the network boundary. `get_network_exposure`
  (MCP) picks up both features automatically.
- **`archmap.core.analyzer.rule_engine`** — the tag-based rule-matching
  engine backing `[architecture.rules]` was extracted into its own reusable
  module (no behavior change for existing architecture rules) so the new
  network rules could reuse it instead of duplicating the matching logic.

## [1.1.1] - 2026-08-12

### Added
- **`archmap expose`** — correlates `archmap netscan` results with the
  codebase's dependency graph: for each open port whose service (Redis,
  PostgreSQL, MongoDB, Elasticsearch, etc.) has a known client library, finds
  matching `pkg:<name>` nodes in the analyzed project and surfaces their
  already-computed blast radius (`impactCount`/`impactedFiles`/`risk`)
  alongside the port's network-side risk rating, combined into one severity.
  Accepts every `netscan` option plus a project path. No new graph analysis —
  every package node already carries a precomputed impact field, this just
  cross-references two things ArchMAP already computes separately.
- **3 new MCP tools** — `archmap mcp` now exposes 7 tools instead of 4:
  - `trace_reachability` — BFS from an entrypoint through outgoing dependency
    edges, wrapping the same analyzer `archmap trace` uses, for dead-code
    detection and understanding what an entrypoint actually pulls in.
  - `diff_architecture` — architecture diff between two git refs (default
    `HEAD~1` vs `HEAD`), wrapping the same analyzer `archmap diff` uses, so
    an AI agent can check whether a change degrades architecture before
    proposing a commit.
  - `get_network_exposure` — runs a live `archmap expose`-style scan/
    correlation against a target and the analyzed project, so an agent can
    ask whether an open port maps to code it depends on.

### Fixed
- **MCP server stale-cache bug** — the in-memory analysis cache only
  invalidated on `.archmap.toml` mtime changes, so a long-lived MCP session
  could keep serving stale `impact_analysis`/`get_file_context` results
  after the AI assistant edited source files. It now keys on the same
  content fingerprint (config + every source file's mtime/size) the
  on-disk cache already uses, so any source change is detected. The dead
  `_invalidate()` function (never called) was removed.
- **MCP `impact_analysis` recomputed data that was already free** — it now
  reads the node's precomputed `impact` field directly instead of rebuilding
  the dependents map from scratch on every call. This also makes it explicit
  that the tool works on any node id, including `pkg:<name>` package nodes.

## [1.1.0] - 2026-08-12

Network mapping release. ArchMAP grows past static code analysis with a
built-in network scanner, plus a round of mobile/Termux fixes found while
dogfooding the web UI and CLI on Android.

### Added
- **`archmap netscan`** — nmap-style network discovery and port scanning, built
  stdlib-only so it runs without root on Termux (Android) as well as on regular
  Linux/macOS/Windows. Accepts single hosts, CIDR blocks, or dash ranges;
  supports host discovery (ping with TCP-probe fallback), threaded TCP port
  scanning, service banner fingerprinting, and JSON output. `--use-nmap`
  delegates to a system `nmap` install for deeper scans (`-sV`, `-O`, etc. via
  `--nmap-args`). First step toward ArchMAP mapping more than just source code.
- **`archmap netscan` report redesign** — human-readable output is now a clean
  aligned table (PORT/STATE/SERVICE/INFO per host, plus an up/duration summary
  line and a totals footer) instead of a flat list, so it reads the same way
  regardless of engine. New `--os-detection` flag surfaces nmap's `-O` OS guess
  when the nmap engine runs; nmap's own scan stats, version, and richer service
  info (product/version/extrainfo) are now parsed and shown too.
- **nmap is now the default `netscan` engine when installed** — it's simply a
  more capable scanner than a from-scratch one. `--use-nmap` now only forces
  it (erroring if missing) instead of opting in; pass `--no-nmap` to fall back
  to the built-in stdlib-only scanner even when nmap is present.
- **Per-port analysis** — every open port is now checked against a static
  table of known-risky ports/services (Telnet, SMB, RDP, VNC, exposed
  Redis/MongoDB/Elasticsearch/Memcached, unauthenticated Docker API, etc.)
  and flagged with a `[LEVEL RISK]` tag and reason in the report, on either
  engine. The Python engine's fingerprinting now does a real HTTP(S) `GET`
  (including over TLS on 443/8443/...) to extract the page title and
  `Server` header instead of just the first response line. New `--scripts`
  flag runs nmap's default NSE scripts + version detection (`-sC -sV`) for
  deeper per-port and per-host analysis (page titles, TLS cert info, known
  misconfigurations); script and risk info are parsed into the JSON report
  and shown indented under each port in the human-readable output, with a
  risky-port count added to the summary footer.

### Fixed
- **Web UI (`archmap serve`) mobile/Termux layout** — the desktop toolbar
  (fixed-width search box, spacer-pushed buttons) no longer gets squeezed
  into an unreadable single row once the workspace collapses to its
  single-column mobile layout (≤960px, e.g. tablets and phones in
  landscape). The toolbar now wraps into title/tabs/search/action rows,
  export/refresh buttons go icon-only with accessible labels, the nav rail
  scrolls horizontally with larger touch targets instead of overflowing
  off-screen, and the mini-map shrinks (then hides below 460px) instead of
  overlapping graph content. Verified at common phone/tablet/landscape
  viewport sizes.
- **Web UI "Open project" button doing nothing on Termux/headless servers** —
  the native folder picker (`/api/open`) needs `tkinter` and a display, which
  Termux doesn't have; the server already detected this and returned a
  `manual_path` fallback response, but the frontend silently ignored anything
  that wasn't a 200 and dropped it on the floor. It now prompts for the path
  directly and posts it to `/api/project`, with a visible error message on
  failure instead of nothing happening. `/api/project` also now expands `~`
  in the entered path (previously only worked with absolute paths).
- **Silent "0 files analyzed" on a nonexistent project path** — `analyze`,
  `serve`, and every other command now fail fast with
  `project path does not exist: ...` when given a path that isn't actually
  there, instead of quietly reporting a "successful" scan with 0 files and
  100/100 health. This was the confusing symptom behind a real Termux issue:
  Android's scoped storage can make a project folder look empty (or the
  path resolve to nothing at all) from Termux's side even though the files
  are genuinely on the device — see the new Termux setup docs.

### Docs
- Added a Termux (Android) shared-storage troubleshooting section
  (`termux-setup-storage`, the separate Android "All files access"
  permission, and copying into Termux's own home directory as the most
  reliable fix) to the installation guide, linked from the README.

## [1.0.3] - 2026-06-11

Tree-sitter engine overhaul. Tree-sitter becomes a resilient *primary* parser
with automatic per-file fallback to the regex path. Fully backward-compatible;
the optional `[tree-sitter]` extra is still optional.

### Added
- **Per-language grammar availability** — each tree-sitter grammar now loads
  independently. A single missing or broken grammar (e.g. `tree-sitter-php`) no
  longer disables tree-sitter for every other language; the affected language
  simply uses its regex fallback. New `ts_engine.language_available(name)`.
- **Automatic per-file fallback (`ts_engine.try_extract`)** — the parsers call a
  single orchestrator that returns the structured tree-sitter result, or `None`
  to request the regex fallback when tree-sitter cannot be trusted for that file:
  the grammar is unavailable, parsing/querying raised an exception, or the parse
  contained syntax errors *and* recovered no imports. Previously a file that made
  tree-sitter raise was dropped from the graph entirely.
- **Structured C# extraction** — `using` directives are read from typed AST
  nodes, so `using Alias = Real.Namespace;` resolves to the real namespace
  (not the alias), and `global using` / `using static` are handled. This matches
  the regex fallback's behaviour so both paths agree.
- **CI now tests both paths** — a dedicated `tree-sitter` job runs the suite with
  the AST grammars installed, while the existing `quality` job continues to
  cover the regex fallback. The tree-sitter code path was previously untested in
  CI.

### Changed
- Rust regex fallback now strips comments before matching, consistent with the
  other regex fallbacks introduced in 1.0.2.
- `ts_engine` extractors were refactored to parse-then-extract from a shared
  tree, enabling the reliability check without changing their public signatures.

## [1.0.2] - 2026-06-11

Parser-accuracy release. Every change reduces false positives or raises the
resolution rate of the regex fallbacks (used when the optional `[tree-sitter]`
extra is not installed). Fully backward-compatible.

### Added
- **Comment-aware regex fallbacks** — a shared, string-aware `strip_comments`
  pass removes `//`, `/* */` (and `#` for PHP) comments before import matching,
  so import-like text inside comments no longer produces phantom dependencies.
  Applied to JavaScript/TypeScript, Java, C#, PHP and C/C++. String literals
  (e.g. `require("x")`, `#include "x"`) are preserved, and line structure is
  kept intact for `re.MULTILINE` matching.
- **Go `replace` directives** — local replacements in `go.mod`
  (`replace x => ./local`) now resolve imports to the replaced directory instead
  of reporting them as external packages.
- **PHP composer PSR-4 autoload** — `use` statements resolve through the
  `autoload`/`autoload-dev` `psr-4` map in `composer.json` (longest prefix wins),
  replacing the previous fragile suffix-matching heuristic for configured roots.
- **C# alias and `global using`** — `using Alias = Real.Namespace;` now extracts
  the right-hand namespace (previously captured the alias name), and
  `global using` directives are recognized.
- **Java inner-class resolution** — `import com.example.Outer.Inner;` resolves to
  `com/example/Outer.java` when no `Inner` compilation unit exists.
- **C/C++ include-dir resolution** — a header included as `"foo/bar.h"` resolves
  to a unique `include/foo/bar.h` or `src/foo/bar.h` via path-suffix matching,
  covering the common `-I` include-directory layout.

### Changed
- C# `using static System.Math;` now parses to the `System.Math` namespace
  (the `static` directive keyword is no longer kept in the parsed value).

## [1.0.1] - 2026-06-11

Hardening and correctness release. No public API breakage — every change is
backward-compatible with 1.0.0.

### Security
- **`serve` binds to `127.0.0.1` by default** (was `0.0.0.0`). Exposing the
  server on the network now requires an explicit `--host` and prints a warning.
- **All state-changing / local endpoints gated to loopback** — `/api/project`
  (switch analyzed directory), `/api/reanalyze`, and `/api/advise` now require a
  loopback client, matching `/api/open` and `/api/open-file`. Previously a host
  on the same network could repoint the analyzer at any directory and read its
  structure via `/api/graph`, or trigger outbound LLM requests (SSRF).
- **`/api/advise` validates `base_url`** — only well-formed `http`/`https` URLs
  are forwarded server-side; `file://` and other schemes are rejected.

### Fixed
- **Whole-graph impact analysis is now O(V+E)** instead of O(V·E). The backward
  adjacency map is built once and shared across nodes (`impact_analyzer.build_dependents_map`),
  and the BFS uses a `deque` instead of `list.pop(0)`. Large repositories no
  longer spend most of the analysis time in impact calculation.
- **LLM advisor layer-violation rendering** — the prompt read non-existent
  `fromLayer`/`toLayer` keys and emitted `None -> None`. It now reads the
  `sourceLayer`/`targetLayer`/`source` fields actually produced by the risk
  analyzer.
- **Mermaid label escaping** — labels containing `\n`, `[` `]`, `{` `}`, `<` `>`,
  `"` or `\` no longer break the generated diagram; labels are quoted and the
  breaking characters are escaped or substituted.

### Added
- **tsconfig / jsconfig path-alias resolution** — JS/TS imports that rely on
  `compilerOptions.baseUrl` and `compilerOptions.paths` (e.g. `@app/*` → `src/*`)
  now resolve to internal files instead of being reported as external packages,
  raising `resolutionRate` on real-world TypeScript projects. JSONC comments and
  trailing commas in the config are tolerated.

### Changed
- **Coverage gate enforced in CI** — `--cov-fail-under=85` added to the pytest
  configuration; the suite now fails if coverage regresses below 85%.
- **Dockerfile pinned to `python:3.13-slim`** (was the unreleased `3.14-slim`).

## [1.0.0] - 2026-05-25

### Added
- **`archmap temporal`** — temporal coupling analysis via `git log`. Detects files that frequently change together in commits — hidden coupling not visible in static imports. Outputs ranked pairs with co-change count and coupling strength (0–1). Flags: `--min-commits N`, `--top N`, `--json`. Zero new dependencies (stdlib `subprocess` only).
- **Web UI — SVG export** — "SVG" button in the canvas toolbar next to PNG. Uses Cytoscape.js native `cy.svg({ full: true })` API and downloads as `archmap-graph.svg`. Scalable vector output, zero new dependencies.
- **MCP server** (`archmap mcp`) — exposes the ArchMAP analysis engine as a JSON-RPC 2.0 server over stdio. Four tools: `get_architecture_summary`, `get_file_context`, `impact_analysis`, `run_checks`. Compatible with Claude Code, Cursor, Windsurf, and any MCP-capable AI assistant.

### Changed
- **Stable public Python API** — `from archmap import analyze_project, AnalysisResult` is now fully typed and considered stable. All types exported from `archmap.types`. Zero-breaking-change commitment for all 1.x releases.
- **mypy strict enforcement** — 0 type errors enforced as a blocking CI gate. All new code must pass mypy at the same strictness level.
- **Test coverage** — raised to 88% (from 85% in v0.9.0). New test files: `test_reachability_analyzer`, `test_generic_parser`, `test_rust_go_parsers`, `test_temporal_analyzer`.

### Migration from 0.x

No breaking changes. The `analyze_project()` function and all return types are backward-compatible with 0.9.0. The only additions are:
- New `archmap temporal` subcommand.
- New SVG export button in the Web UI.
- New `archmap mcp` subcommand (available since 0.9.x, now stable).
- `from archmap import AnalysisResult` and all sibling types are now part of the public API contract.

## [Unreleased]

### Added
- **Tree-sitter multi-language parser** — optional `[tree-sitter]` extra (`pip install archmap[tree-sitter]`) replaces every regex-based parser with a proper AST engine. When the extra is installed, all nine language parsers use tree-sitter grammars:
  - **JavaScript / TypeScript** — `tree-sitter-javascript` / `tree-sitter-typescript` (+ TSX variant). Multiline imports, `import type`, `export type` all handled correctly. Import-like text in string literals and comments no longer produces false positives.
  - **Java** — `tree-sitter-java`. Static imports, wildcard imports (`com.example.*`), and standard imports all resolved correctly.
  - **Go** — `tree-sitter-go`. Both single-import and block-import forms captured without regex edge cases.
  - **Rust** — `tree-sitter-rust`. `use`, `mod`, and `extern crate` declarations extracted and normalised using the existing `_normalize_rust_use` logic.
  - **PHP** — `tree-sitter-php`. Handles both single-quoted and double-quoted strings, and the parenthesized call form (`require('x')`).
  - **C#** — `tree-sitter-c-sharp`. `using`, `using static`, and alias directives.
  - **C / C++** — `tree-sitter-c` / `tree-sitter-cpp`. `#include <system>` and `#include "local"` correctly distinguished by node type.
  - The regex fallback is preserved in all parsers; no behaviour change when the extra is not installed.
- **Per-import unresolved tracking** — parser now resolves each import statement individually. `importsTotal`, `importsResolved`, and `unresolvedImports` fields on every `ParsedFile`. `metrics.unresolvedImports` and `metrics.unresolvedImportsTotal` in the graph report.
- **`--show-unresolved[=N]`** — prints a detailed list of import statements that could not be resolved (file + specifier). `N` controls how many are shown (default 20 when flag is present).
- **`--fail-on-budget-violations`** — CI gate that exits with code 2 when any file exceeds coupling budgets. Works with CLI overrides or `.archmap.toml`.
- **`--max-outgoing-per-file N`** — CLI override for maximum allowed outgoing dependencies per file.
- **`--max-incoming-per-file N`** — CLI override for maximum allowed incoming dependencies per file.
- **`[analysis.budgets]` in `.archmap.toml`** — `max_outgoing_per_file` and `max_incoming_per_file` config keys for project-wide coupling limits.
- **`--ignore-external`** — strips external package nodes (e.g. `pkg:requests`) and their edges from the output graph. Metrics are recomputed after filtering. Useful for focusing on internal structure only.
- **`--summary-format {text,table,markdown}`** — controls the terminal summary output style. `text` (default) is the existing `[ok]/[warn]` format; `table` renders an aligned ASCII table with separator lines; `markdown` renders a pipe-delimited markdown table for pasting into docs or PRs.

### Fixed
- **SVG injection in `/api/badge`** — health grade string is now XML-escaped via `xml.sax.saxutils.escape` before being embedded in the SVG response. Prevents XSS if a grade value ever contained `<`, `>`, or `&`.
- **Web UI Config navigation** — Config panel is now accessible via a dedicated gear-icon button in the nav rail (`navBtnConfig`). The ArchMAP logo click is restored to its original behavior: navigating to the Graph view. Previously the logo opened Config, leaving no dedicated button and no way to return to the graph.
- **`_VALID_LLM_PROVIDERS` scoping in `server.py`** — moved to module-level `frozenset` constant; previously re-declared as a local variable inside `_handle_advise` on every request.

## [0.9.0] - 2026-05-08

### Added
- **Parser resolution rate** — `resolutionRate` metric (0.0–1.0) now included in every analysis report. Tracks what fraction of import statements were successfully resolved to a file or package. Visible in the CLI summary (warns when below 70%), in the Web UI Insights panel, and in JSON output (`metrics.resolutionRate`). New `--min-resolution-rate PCT` flag gates CI on this metric (e.g. `--min-resolution-rate 70`).
- **Shell completion** — `archmap --print-completion bash|zsh|fish` prints the shell-specific setup command. Install the `argcomplete` optional dep (`pip install archmap[completion]`) and add the printed line to your shell profile for full tab-completion of all subcommands and flags.
- **Web UI — PNG export** — "PNG" download button in the canvas toolbar. Exports the current dependency graph as a 2× scale PNG using Cytoscape.js's native `cy.png()` API. Zero new dependencies.
- **Docker image** — `ghcr.io/kaua-kgzin/archmap:latest` published automatically on each GitHub release. Includes `:X.Y.Z` and `:X.Y` version tags. Use `docker run -p 3000:3000 -v $(pwd):/project ghcr.io/kaua-kgzin/archmap` to start the Web UI.
- **Web UI — i18n** — Full interface internationalization: English, Português (Brasil), Español, Français, Deutsch, 中文 (简体). Language selector in the Config panel; setting persists across sessions and applies instantly without reload.
- **Web UI — Config panel** — Clicking the ArchMAP logo opens a persistent settings panel: Interface (language), General (auto-save config, animations toggle), Graph (default layout: cose/breadthfirst/concentric/circle/grid), LLM Advisor, Scan Languages. All settings saved to localStorage.
- **Web UI — Advisor persistence** — LLM provider, model, base URL, and API key are saved to localStorage and restored on every session. Auto-save mode writes on every keystroke.

### Changed
- `metrics.resolutionRate` field added to the JSON report schema (always present, defaults to `1.0` when no imports are found).

## [0.8.0] - 2026-05-07

### Added
- **`archmap trace <entrypoint>`** — BFS reachability analysis from any source file: shows the full dependency tree by depth level, coverage percentage, and optionally lists unreachable files (`--unreachable`). Supports `--max-depth`, `--json`, and `--out`.
- **`archmap advise`** — LLM-powered architectural advisor. Sends a compact report summary to an LLM and returns concrete refactoring advice. Supports multiple providers with zero new runtime dependencies (pure `urllib`):
  - `--provider claude` — Anthropic API (reads `ANTHROPIC_API_KEY`)
  - `--provider openai` — OpenAI API (reads `OPENAI_API_KEY`)
  - `--provider ollama` — local Ollama instance (default `http://localhost:11434`)
  - `--provider custom --base-url <url>` — any OpenAI-compatible endpoint (LM Studio, etc.)
  - `--model`, `--api-key`, `--timeout` flags for full control.
- **`archmap init --from-analysis`** — analyzes the project first and derives `.archmap.toml` layer rules from actual dependency direction (files with higher fan-in rank as more foundational), including detected `forbid` rules from live violations.
- **`archmap diff --snapshot-a <file> --snapshot-b <file>`** — compare two exported JSON snapshots directly, without requiring git refs. Useful for cross-machine or cross-deploy comparisons.
- **VS Code extension** (`vscode-extension/`) — zero-config IDE integration:
  - Inline diagnostics in the Problems panel for cycles, layer violations, god modules, and custom rule violations.
  - Status bar item with live health score and grade.
  - `ArchMAP: Analyze Project` command.
  - `ArchMAP: Open Web UI` command (launches `archmap serve` and opens browser).
  - `ArchMAP: Trace File Reachability` command — opens a webview with the BFS depth tree.
  - `archmap.analyzeOnSave` setting for CI-style continuous feedback.

## [0.7.2] - 2026-04-27

### Added
- **Web UI — multi-view navigation**: nav rail now switches between three independent left-panel views (Graph, Insights, Rules & Layers).
- **Web UI — Layer Diagram tab**: new canvas tab renders the dependency graph with a hierarchical breadth-first layout and a floating legend.
- **Web UI — Dependency Matrix tab**: new canvas tab renders the top-25 most-connected files as a colour-coded dependency matrix (dependency, circular, self-reference).
- **Web UI — Insights panel**: architecture metrics summary cards populated live from report data (health score, files, cycles, complexity, etc.).
- **Web UI — Rules & Layers panel**: displays layer rule cards from `.archmap.toml`; shows a "no rules configured" placeholder when absent.
- Breadcrumb and canvas title update dynamically when switching canvas tabs.

## [0.7.1] - 2026-04-27

### Fixed
- **Web UI**: bundle Cytoscape 3.30.2 locally — eliminates CDN dependency and fixes broken graph (CSP was blocking `unpkg.com`).
- **Web UI**: correct Content-Security-Policy to allow Google Fonts while keeping scripts same-origin.
- **CI (windows-exe)**: add `pillow` to PyInstaller deps so `icon.png` → `.ico` conversion works on the runner.
- **PyPI publish**: align package name with PyPI project (`KG-ARCHMAP`) so OIDC trusted publisher accepts uploads.
- **PyPI publish**: add `skip-existing: true` to avoid 400 errors on re-runs of the same tag.

### Changed
- **Web UI**: complete visual refresh — Inter + JetBrains Mono fonts, indigo design system, architecture health gauge, KPI tiles, ranked critical files list, selection grid, status bar, mini-map overlay.

## [0.7.0] - 2026-04-24

### Added
- **TypeScript parser** with triple-slash reference support (`/// <reference path="..." />`).
- **Reusable GitHub Action** (`action.yml`) — run ArchMAP analysis directly in any workflow with SARIF upload to GitHub Code Scanning.
- **Pre-commit hook** via the `archmap-check` entrypoint — integrates with `.pre-commit-hooks.yaml` for zero-config quality gates.
- **Incremental parse cache** — unchanged files are skipped on re-analysis, reducing runtime on large repos.
- **`--sarif` flag** on `archmap analyze` — exports findings as SARIF 2.1.0 for upload to Code Scanning or SAST tools.

### Changed
- Parser registry now self-registers at import time; `bootstrap.py` is a no-op retained for backwards compatibility.
- Web UI simplified: removed i18n layer, reduced bundle size.
- `archmap-check` pre-commit entrypoint defaults: `--quiet --fail-on-cycles --fail-on-custom-rules`.

### Removed
- `architecture_analyzer`, `architecture_suggester`, `history_analyzer`, `human_analyzer`, `impact_analyzer` — these experimental analyzers were removed to reduce scope and maintenance burden.
- `explain`, `risk`, `improve`, `history` CLI commands — backends removed; commands raise `NotImplementedError` and will be fully cleaned from the CLI in v0.8.0.
- i18n layer from the web UI (`i18n.js`).

## [0.4.0-beta.0] - 2026-03-09

### Added
- **Multi-Language Registry:** Overhauled the parser architecture to support plugin-based language detection. Added support for **Go, PHP, Java, C#, C, and C++**.
- **"UI of Respect" (Web UI v2):**
  - **Dark Mode Support:** Full dark theme with session persistence.
  - **Architectural Risks Panel:** Live detection of circular dependencies and "Hub modules".
  - **Dynamic Project Import:** New folder icon in the UI allows switching the analysis target on the fly via a native directory picker (no restart required).
  - **Real-time Refresh:** Manual data re-polling for instant graph updates.
- **Respectful Executable (EXE):**
  - **Standalone Launcher:** Double-clicking the EXE now automatically launches the interactive Service Map.
  - **Persistent Error Log:** Added a "Press Enter to exit" pause on errors in the frozen executable for easier troubleshooting.
  - **Premium Branding:** Embedded high-resolution project icon and professional CLI banner.

### Fixed
- **CI Stabilization:** Resolved 22 linting regressions and updated the test suite to ensure 100% compatibility with the new parser architecture.
- **Repository Cleanup:** Removed redundant legacy JavaScript files from the root to ensure a clean Python-centric distribution.

## [0.2.1] - 2026-03-07

### Added
- **OSS Professionalization:** Added Issue Templates (Bug/Feature), Code of Conduct, and detailed architecture & API documentation.
- **Documentation Site:** Implemented MkDocs Material site with automated GitHub Pages deployment.
- **Professional CI:** Expanded CI to test against Python 3.11, 3.12, and 3.13.
- **Automated Releases:** Added GitHub Actions workflow to automate package building and releases on version tags.
- **Rich Examples:** Enriched `examples/sample-project` with intentional cycles and layer violations for demonstration.
- **Benchmark Tool:** Added `scripts/benchmark.py` for performance testing.

### Fixed
- **Static Assets:** Fixed "Web UI static directory not found" error in packaged (wheel) installations by using `importlib.resources`.
- **Parser Precision:** Fixed dependency resolution for absolute `from ... import ...` submodules that were previously misidentified as package-level dependencies.

## [0.1.3] - 2026-03-05

### Added
- **Single File Analysis:** Added support to natively read and resolve dependencies starting from a single file instead of a full directory scan, reducing overhead and providing concise maps for entry files.
- **Standalone Windows Executable (`.exe`):** Bundled the CLI and the Web UI into a completely portable, zero-dependency Windows executable via PyInstaller. The interactive graph server (`archmap.exe serve .`) operates directly without a Python runtime requirement.

### Changed
- Rebuilt architecture file crawler (`file_utils.discover_source_files`) to intercept root files before deep recursive searches.

## [0.2.0-beta.0] - 2026-03-04

### Added
- Full Python implementation under `src/archmap`.
- New Python CLI with commands:
  - `analyze`
  - `serve`
  - `diff`
- Architecture risk engine with:
  - god module detection
  - layer violation detection
  - dependency explosion detection
- Cytoscape exporter (`cytoscape_exporter.py`).
- `pyproject.toml` with package metadata and scripts.
- Pytest suite for parser, analyzer, exporters, CLI, and diff.
- CI pipeline with Ruff lint + pytest coverage + smoke analysis.

### Changed
- Canonical runtime migrated from Node.js to Python.
- Repository structure aligned to `src/archmap` layout.
- Branch strategy documented as:
  - `feature/* -> dev -> release/* -> main`

### Notes
- JavaScript implementation is no longer the primary runtime.
- Next target: `v0.3.0` architecture policy and trend analysis.
