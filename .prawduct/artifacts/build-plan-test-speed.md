---
artifact: build-plan
version: 1
scope: test-speed
branch: chore/yugabyte-suite-cost
base: develop
partition: "Chunks 01-04 in parallel: 01 by the main session on chore/test-speed; 02, 03 and 04 each by one Opus builder in an isolated worktree reset to chore/test-speed's tip after this plan's commit. The main session integrates their branches, runs the Critic per chunk and the boundary suite. Landing (owner rulings 2026-12-15, one lineage; fold the cacheability PRs; #1461's two parts): built first on chore/test-speed from evals/main, the work moved to chore/test-speed-develop, cut from develop, which also folds #1410 and #1492 (test cacheability) and #1461's develop part, and goes to develop as one PR the owner has reviewed; evals/main takes this branch by merge, with its evals-only pieces, and chore/test-speed is retired unmerged. Chunks 05 and 06 follow in a later session, after 01-02 land (06 per the ruling's order). Chunk 07 (owner ruling 2026-12-15, testament areas) by one Opus builder in an isolated worktree once Chunk 01's review clears, since it changes the same gate script. Chunk 08 (owner rulings 2026-12-15, tier-2 footprints and lazy __dir__) by one Opus builder in an isolated worktree from 884c39f8e; it touches conftest.py, tests/clock_isolation.py and the lazy packages' __init__s, which no other chunk does."
governed_by:
  - artifact: owner-rulings
    dispositions:
      - "2026-12-15 test speed → conforms: the plan carries out that day's approved recommendations"
  - artifact: project-preferences
    dispositions:
      - "tests are contracts (AGENTS.md) → conforms: no assertion, input or tolerance is dropped; a test is grouped, made cheaper or run apart, never made to prove less"
last_validated: 2026-12-15
---

# Build plan: a shorter gate with fewer unrelated reds

## Goals

**Response taken:** Proceed, citing the owner's ruling of 2026-12-15 (test speed) in `.prawduct/owner-rulings.md`,
which approved the recommendations of that day's investigation (measurements: `.prawduct/.handoff-notes.md`).

**Problem:** a minor change takes hours to reach `evals/main`. The local gate (`scripts/check-all.sh`) runs six pool
suites one after another, three of them waiting for an exclusive quiet runner, and the YugabyteDB integration suite
costs about three times the whole unit suite per run. GitHub CI's median run went from 6 to 31 minutes and passes
3-9% of the time, mostly on failures unrelated to the change: flakes with no retry, timing tests always red on
GitHub's shared runner, and a serial `check` that stops at the unit verdict before lint and typecheck run.

**Success:**
- `check-all.sh` on a branch that touches no database path runs no YugabyteDB suite, and says so in one line naming
  how to run it. On a branch that does, or with `--boundary`, it runs them as before.
- The gate's independent steps run at the same time: lint and typecheck beside the pool suites, and the pool suites
  beside one another. Each suite's output stays readable (not interleaved), and the exit rules are unchanged: a red
  stops the gate red, a 2 (no verdict) is reported as "not run" at the end, a red outranks a 2.
- CI: lint, typecheck and the dependency-floor suites run in a job of their own that does not wait for the unit
  suite; the pool's `loop_timing` suite runs beside the unit suite, not after it; `check` stays the one required
  status and still refuses any route that did not pass.
- The YugabyteDB suites run on the pool at the boundary: nightly over `develop` and `evals/main`, and on pull
  requests into `develop` or `main`, reported (not a required status: GitHub's runners have no YugabyteDB to fall
  back to when the pool is unreachable).
- The unit suite retries a failure once on another runner and reports it as flaky (owner ruling 2026-12-22, which
  restores the retry the ruling of 2026-12-21 withdrew). The 21% flake is fixed at its
  cause on the evals line, where its test lives (not applicable on develop, owner ruling 2026-12-15, test speed to
  develop); each other flake in testament's report gets a backlog item.
- CI's integration job is green on a clean tree: its two always-red tests are fixed or moved to where they can hold.
- (Later) the YugabyteDB suite's per-test cost is profiled and cut; production-size and Chromium render tests run in
  a boundary suite.

**Decisions (mine, flagged for the boundary review):**
1. "Touches a database path": the branch's own changes (commits past the nearest of `origin/develop`,
   `origin/evals/main` and `origin/main`, plus staged, unstaged and untracked changes) touch any of: a `migrations/`
   directory under a package's `src/`, `packages/core/src/threetears/core/{backends,ddl,testing}/`,
   `tests/pg_template.py`, `tests/require_services.py`, `tests/integration/`, a package's `tests/integration/`, any
   `*.sql`, `.testament.toml`, a test file marking a test `integration` wherever it lives (read by
   `scripts/integration_marks.py`), a module under a `tests/` directory that an integration test or its conftest
   imports, directly or through other test-side modules (read by `scripts/integration_areas.py`'s import reading, the
   one its areas use), or `uv.lock` moving the locked version of a database package (asyncpg, sqlalchemy, pgvector,
   testcontainers: what the backends, DDL and harness import) against the merge base's lock. A lock change alone is
   not enough: commits touch the lock dozens of times a month. The nearest base, not develop, because an evals branch
   is thousands of commits past develop and would always match. When it cannot tell, the suites run. Known gap: SQL composed in a package's
   collection modules outside those paths; the nightly and boundary runs cover it. The nightly runs once
   `yugabyte-nightly.yml` reaches develop with this plan's PR (owner ruling 2026-12-15, test speed: one lineage).
   Until then, each boundary merge (this branch's into evals/main included) runs `check-all.sh --boundary`, and the
   gap stands between boundaries.
2. The rule lives in one place, `scripts/gate_scope.py` (`test-integration.sh` runs it and prints its answer, dry run
   included), held by `tests/test_test_integration_script.py` over a miniature git repo, without the pool.
3. The release-records reds (`test_api_surface`'s newest-tag checks, the changelog ledger) are **not** changed. My
   investigation proposed judging them by the newest tag reachable from HEAD; that was tried and rejected
   (`test_the_main_tag_flow_follows_a_release_tagged_where_develop_cannot_reach_it`). The cure is the process the
   ruling grants: a release's records reach develop as soon as it is tagged. Chunk 04 writes that step into
   `docs/releasing.md`.
4. The YugabyteDB boundary job is not part of `check`'s verdict (Success, above). Before this plan no CI job ran
   YugabyteDB at all, so this adds coverage rather than moving it.

**Out of scope:** testament itself; the cacheability sweep (its own advisory, `/prawduct:janitor scope=tests`);
merging into `main`; a release. Merging into `develop` is the owner's, after review (owner ruling 2026-12-15,
test-speed PR review).

**Level:** Large across chunks (gate scripts, CI workflow, manifest, product code for one flake); each chunk medium.

## Build Chunks

### Chunk 01: the local gate runs YugabyteDB only when needed, and runs its steps at once

- `scripts/test-integration.sh`: the follow-up suites run concurrently (each to its own log, printed whole when it
  ends, in a fixed order); the YugabyteDB pair runs only under Decision 1, `--yugabyte`, or
  `THREETEARS_GATE=boundary`; `--dry-run` prints whether it would and why.
- `scripts/check-all.sh`: `--boundary` sets the gate to boundary; lint and typecheck run beside the unit and
  integration pool runs; exit rules unchanged.
- Docs: `CLAUDE.md` "Before a PR" names `--boundary` for a PR into develop or main; `docs/dev-workflow.md` and
  `docs/testing.md` where they describe the gate.
- Tests: `tests/enforcement/test_integration_suite_selection.py` still holds (both suite names in the script); the
  script harnesses (`tests/test_test_integration_script.py`, `tests/test_check_all_script.py`) drive the selection
  rule over a miniature git repo, the suites running at once, and a red ending the gate.
- Acceptance: a `--dry-run` on this branch with no database path touched lists no YugabyteDB suite and says why.

### Chunk 02: CI runs lint and timing beside the unit suite, and YugabyteDB at the boundary

- `.github/workflows/ci.yml`: a `static` job (lint, typecheck, changelog check, OTel and MCP floors) with no `needs`
  on the unit route; `unit-pool`'s `loop_timing` run moves to a job of its own beside `unit-pool`, its fallback kept;
  `check` reads every one; the attribution step stays where it is.
- A `yugabyte` boundary job (pull requests into develop or main) and a nightly schedule over `develop` and
  `evals/main`, through `scripts/ci-unit-pool.sh run integration_yugabyte` (and its timing suite).
- Tests: `test_ci_unit_shards.py` (the `check` verdict over every combination), `test_check_all_runs_ci_suites.py`
  (reads the suites wherever they now run), `test_workflow_hardening.py`, `test_ci_doc_only_skip.py`,
  `test_ci_cancels_superseded_runs.py`.

### Chunk 03: the worst flakes fixed at their cause

- `.testament.toml`: `[suites.default.retry] failed = 1`, with its why (owner ruling 2026-12-22), and CI's warning for a
  test that passed only on its retry.
- `packages/iam`'s 25 µs cost test compares an operation's CPU cost at 50,000 live keys with its cost at 1,000.
- `packages/core/tests/unit/collections/test_copy_follower_reset_from_volume.py::test_the_held_cap_counts_only_keys_heard_after_a_wait_began_never_the_backlog_before_it`
  (21% failure rate, 7 incidents in 7 days): root cause found and fixed in code or test, never by loosening its bound.
  Not applicable on develop: the test exists only on the evals line, and its fix reaches evals/main with
  chore/test-speed-evals (owner ruling 2026-12-15, test speed to develop).
- Backlog items for the other flakes `testament report --suite default --since 7d` lists. Filed one per test: #1529 to
  #1541 (#1495 already held the report-forms key walk), and #1542 to #1544 for the three that passed only on the retry
  in the whole-suite run of 2026-12-15T16:18Z. Follow-ups: #1526 (the held-files and held-cap tests' cost), #1527
  (`CopyFollower._take_files_of` holds the loop across records) and #1528 (the testament client upgrade).

### Chunk 04: CI's integration job green on a clean tree, and the release-records step

- CI's two always-red integration tests (`test_nearest_heavy_owner_live.py`'s iterative-scan test and
  `test_keep_record_live.py`'s night-size read) need no change on this line: their fixes are already in its history,
  730ec7c14 (the pgvector image pin and the scan settings the test sets itself) and e783b8c51 (#1509's keyset page
  plan). Every CI failure was on a branch cut from develop, which lacks both. That is the release-records gap below.
- `docs/releasing.md`: after a release tag, main merges back into develop at once, bringing the release's records and
  any fix that landed on main alone (Decision 3). `CLAUDE.md`'s Releasing paragraph names the step.
- Known red outside this plan: `test_reads_by_key_at_night_size` on YugabyteDB (2640 rows against 2360) until #1507
  reaches the line.

### Chunk 05 (later session): the YugabyteDB suite's per-test cost

- Profile the `packages/agent/memory`, `packages/agent/wake` and `packages/agent/acl` integration files on YugabyteDB (median 36 s a test against
  0.13 s on PostgreSQL) through `tests/pg_template.py`'s kept-schema path; cut the cost at its cause.
- Measured 2026-12-22, on `packages/agent/memory`:
  - The cost is repeated setup: 78% of the suite's test time over seven days, and 34,605 s of setup against 76 s of calls
    in nine ordinary tests. One run went out in 269 batches, 240 of them of one test, and each batch starts a
    cluster and migrates a schema (about 75 s; about 240 s on monad-1). First lever to try: tests that share the
    session's schema travel in one batch (`xdist_group` under `--dist loadgroup`, or a file's tests kept together).
  - monad-1's reds in this suite are slowness, not a fault in a test: its disk takes about 16 ms a forced write (0.5 ms
    on most runners), so a setup runs to testament's stall bound (300 s, or 3x the usual time). testament #1484 scales
    that bound by runner.
  - Refuted: a thread limit (861 of 4096 at most), and `--num_cpus`.
  - Built 2026-12-22 and measured 2026-12-23: in a run naming YugabyteDB the tests taking `applied_schema` carry an
    `xdist_group` (their test directory and one of four, picked by the file's path), the suite runs under
    `--dist loadgroup`, and the per-package group is left off there (`tests/require_services.py`, `conftest.py`,
    `.testament.toml`). The mark is added `tryfirst`: testament reads the groups in the same hook, and a mark added
    after it groups nothing (the first measurement was void for that; its test fails without `tryfirst`).
    Whole suite, against the same day's ungrouped nightly run of develop: 34,062 s of test time against
    64,891 s, 353 batches against 492, and 33 minutes of wall time with the pool to itself (71 minutes ungrouped and
    alone on 2026-12-17). 244 batches still hold one test: tests that migrate a schema of their own, and the `conn`
    fixtures of `packages/agent/acl` and `packages/agent/wake`, which are the next lever.
    Two tests failed in that run, both on monad-1 and neither from the grouping: one ran to the 600 s limit (monad-1's
    slowness, above; it passed alone in 384 s), the other is #1577 (it fails alone, and from a develop tree, only on
    monad-1).
  - Do not retry `--never_fsync=true`. It took monad-1's ordinary tests from a median of 242 s to 183 s, but a `DROP
    SCHEMA ... CASCADE` then sometimes hung in its commit (`TransactionCommit`, `FinishTransaction` in flight for over
    200 s, its timeout 720 s) on brooks-14th-mbp and brooks-5950x; the same two tests had 54 passes and no hang without it.

### Chunk 06 (later session, after 01-02): production-size and render tests at the boundary

- A suite (or mark) for production-size and Chromium render-check tests, run at the boundary and nightly, not on
  every merge into `evals/main`; the enforcement tests that hold the suite selection updated with it.

### Chunk 07: the integration suites run only the areas a change reaches

Owner ruling 2026-12-15 (testament areas). Tier 2 serves no integration suite (it never has a prior: these tests talk to
live services), so a declared area is the only change-based selection they can have. The unit suite stays on tier 2.

- `.testament.toml`: the `integration`, `integration_timing`, `integration_yugabyte` and `integration_yugabyte_timing`
  suites get table-form areas, one per package that holds integration tests (plus the repo's own `tests/integration`).
  Each area's `inputs` is the package's own tree, plus every intra-family package it depends on transitively (read from
  each `pyproject.toml`'s `dependencies`), plus every package registering a `threetears.collections` entry point.
  `threetears.core.collections.manifest.load_declared_collections()` imports those modules at runtime, with no edge in
  the source. Each suite's `[selection] ignore` lists the paths no area's inputs reach: `packages/evals/**`, docs, and
  the governance records. A shared harness path (`conftest.py`, `tests/pg_template.py`, `uv.lock`, `.testament.toml`) is
  deliberately left unclaimed, so changing it runs every area.
- The areas are generated, never hand-edited: a script writes them from the pyproject files, and an enforcement test
  fails when `.testament.toml` and the dependency graph disagree. The suites' `time --by area` reports keep working.
- `scripts/test-integration.sh`: the per-merge gate passes `--changed-since <merge-base with the nearest long-lived
  branch>`, the same base `scripts/gate_scope.py` finds. `THREETEARS_GATE=boundary` (`check-all.sh --boundary`), a
  new `--all`, and CI's integration and YugabyteDB jobs run every area. A change that selects no test is a pass
  that says so, never an exit-5 red.
- Tests: the generator against a fixture graph (a transitive dependency, an entry-point package, an ignored package);
  the enforcement test; `tests/test_test_integration_script.py` for `--changed-since` on the per-merge path and its
  absence at the boundary, under `--all`, and on a docs-only change.
- Verification: `testament areas check --suite integration` over a window it can read (`--since 1d`). It is
  informational only: the root conftest's `pytest_collection_finish` resolves every loaded package's lazy names
  outside any test, which testament records as part of every test's process, so each footprint spans most of the
  tree (brookstalley/testament#1603, answered by testament's session 2026-12-15). The boundary and nightly full runs catch anything the declared inputs miss.

### Chunk 08: each unit test's footprint is what it reaches

Owner rulings 2026-12-15 (tier-2 footprints) and (lazy __dir__). testament keeps an import edge per (project, importer
blob, target) for 14 days and follows it from every closure that reaches the importer. So any pass that reads every
lazy name records `pkg/__init__` → every lazy submodule, and every test reaching that `__init__` carries them all:
`conftest.py`'s `pytest_collection_finish` (`_resolve_lazy_attributes`, `tests/clock_isolation.resolve_lazy_names`),
`clock_isolation`'s per-test resolver, and the autouse `_lazy_attributes_resolved_outside_any_freeze`. The resolvers
exist because freezegun's start reads `dir()` of every loaded module, and a lazy package's `__dir__` lists its lazy
names, so the walk imports them under the fake clock (brookstalley/testament#1603).

- Delete `__dir__` from the 15 lazily served package `__init__`s, so `dir()` lists only loaded names and a freeze's walk
  imports nothing. Then remove every lazy-name resolver. The other one-time costs in `pytest_collection_finish` (the
  first freeze, Pillow, DuckDB, pyarrow) stay.
- Accepted by the ruling: `dir()` and tab completion no longer list lazy names (imports and `__all__` are unchanged; a
  CHANGELOG line says so). The 7 contract probes that derived the lazy surface from `dir()` derive it from
  `__all__`/`TYPE_CHECKING`, and say what they can no longer see. A lazy name first read under a running freeze fails
  in that test rather than being guarded.
- Tests: `tests/enforcement/test_clock_isolation.py` green with no resolver; a test that a freeze's start imports nothing
  from any lazy package, failing against the old `__dir__`; the tests that read a lazy name under a freeze, run named.
- Measure: baseline `areas check --suite default --since 1d` missed per area (evals 3702, enforcement 5521, core 1620,
  agent 1140, platform 4032) and the same-inputs serve rate (6.3%); the same after the merge, once the old edges age out
  (at once for each changed `__init__` blob).

### Chunk 09: the evals schema, kernel and host roots are lazy (#1567)

- **Why:** importing one name from `threetears.evals.schema` or `threetears.evals.kernel.host` loaded every module the root
  re-exports, so testament keys the importer on all of them. The kernel root is in the chunk because Python runs
  `kernel/__init__.py` before `kernel.host`: with it eager, `ApparatusError` still loaded 84 evals modules. Evals modules
  loaded by one import, each measured in a fresh interpreter on this branch, 2026-12-16 (evals/main's counts differ):

  | import | before | after |
  |---|---|---|
  | `kernel.host`: `ApparatusError` | 89 | 4 |
  | `kernel.host`: `EvalHost` | 89 | 5 |
  | `schema`: `current_cell_identity` | 27 | 3 |
  | `schema`: `ExternalSpend` | 27 | 3 |
  | `schema`: `RubricDim` (in `packages/evals/src/threetears/evals/schema/models.py`) | 27 | 21 |

- **What it does not do:** our own evals tests barely move (a commit of the last 30 days touches 70.6% of test files,
  70.3% after, estimated from import graphs), since nine in ten of them need `packages/evals/src/threetears/evals/schema/models.py`, which holds about half
  the schema's names. Splitting that module is the larger lever, and is not this chunk.
- **Deliverables:** `packages/evals/src/threetears/evals/schema/__init__.py`,
  `packages/evals/src/threetears/evals/kernel/__init__.py` and
  `packages/evals/src/threetears/evals/kernel/host/__init__.py`: each served by a module `__getattr__` on first use, as
  `threetears.evals` is (and, on evals/main, `threetears.evals.providers`), `__all__` unchanged, `TYPE_CHECKING` imports
  for type checkers, no `__dir__` (Chunk 08's rule); the CHANGELOG entry; the change record.
- **Acceptance:** `from <root> import <name>` works for every name in `__all__` and gives the same object as its defining
  module; importing a root alone loads none of its submodules; importing `ApparatusError` or `current_cell_identity`
  through its root does not load `packages/evals/src/threetears/evals/schema/models.py` (measured in a fresh interpreter); the API surface snapshot is unchanged.
  Held by `packages/evals/tests/test_import_time.py` over all three roots.
- **Import order:** checked once, not kept as a test: each of the 439 evals modules imported first in a process of its own
  (forked after the third-party packages loaded) costs about 7 CPU-minutes. No import cycle passes through `schema` or
  `kernel`, so neither depended on the old eager order.
- **Probes that read "the root imports" as "its names import":** the three that import every public root
  (`test_extraction_import_boundary.py`, `test_package_matrix.py`, `test_providers_boundary.py`) now read every name of
  `__all__` too, or a lazy root would pass them unread. One expectation changed: with pydantic blocked, `storage` now
  imports and serves every name, since only the eager schema root brought pydantic to it.
- **Landing note:** evals/main's three roots export more names than develop's. Whoever merges the lines (#1447, or this
  branch into evals/main) keeps the lazy form and evals/main's names; the acceptance test goes red if one is dropped.
- **Type:** code
