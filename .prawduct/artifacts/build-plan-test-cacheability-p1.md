---
artifact: build-plan
version: 1
scope: test-cacheability-p1
branch: chore/test-cacheability-p1
base: develop
working-branches:
  - chore/test-cacheability-p1-evals (from origin/evals/main ea4371512; pushed, no PR; a measurement branch, never merged: decided 2026-12-13, see Decisions 05)
last_validated: 2026-12-13
depends_on:
  - artifact: build-plan-test-cacheability
  - artifact: architecture
  - artifact: security-model
governed_by:
  - artifact: architecture
    dispositions:
      - "every NATS KV bucket is memory-backed → inapplicable because no chunk opens or declares a bucket"
      - "every package reaches NATS through NatsClient → inapplicable because no chunk adds a NATS call"
      - "kv_key_scope_for is the only L2 key-scope producer → inapplicable because no chunk builds a key scope"
      - "a KV bucket opens only through the reconcile primitive → inapplicable because no chunk opens a bucket"
      - "a KV grant names the bucket its opener creates → inapplicable because no chunk changes a grant"
      - "subject grants equal the subjects code uses → inapplicable because no chunk adds a subject"
      - "every NATS receiver declares its sender posture → inapplicable because no chunk adds a receiver"
      - "no code bypasses epochs or degrades quietly → conforms: the epoch clock is not changed; a test that leans on the process's hybrid clock across tests is fixed in the test"
      - "every tier hands back what was written → inapplicable because no chunk changes what a tier stores"
      - "every persisted entity id is a UUIDv7, never a uuid4 → conforms: no production id source changes; the pin serves the draws ids are made from"
      - "a package imports only what its pyproject declares → conforms: no import crosses a package boundary"
      - "pricing is the host's → inapplicable because this plan touches no pricing"
  - artifact: security-model
    dispositions:
      - "a JWS is verified with a pinned algorithm → inapplicable because no verify path changes; a test whose certificate or token meets OpenSSL's real clock keeps its clock live"
      - "every audit details key is classified → inapplicable because no chunk adds an audit key"
      - "a session token carries identity, never roles → inapplicable because no chunk changes token content"
      - "an admin grants only what they hold at every scope → inapplicable because no chunk touches grants"
      - "an unowned namespace matches no caller → inapplicable because no chunk touches namespace matching"
      - "erasure anonymizes audit rows, never deletes them → inapplicable because no chunk touches erasure"
      - "a tool pod's identity comes from a verified token → inapplicable because no chunk touches pod identity"
      - "secrets are referenced, never held by value → inapplicable because no chunk touches a secret; models' unit tests stop reading the machine's Anthropic profile, which can only hold fewer secrets in a test's reach"
      - "the SSRF check runs on every request → inapplicable because no chunk touches fetches"
  - artifact: project-preferences
    dispositions:
      - "tests are contracts; never weaken a test → conforms: a test is given what it reads (a pinned clock, a frozen one, a passed value), never loses an assertion; each changed test names the change that would turn it red"
      - "leading underscores are a stability contract → conforms"
      - "a failure reaches the caller or is recorded → conforms"
      - "Delegate verification: light → conforms: delegates run only their changed files' tests, by path, through ./scripts/test.sh, one at a time"
partition: "serial for 01, 02 and 07 (they share .testament.toml, pyproject.toml's markers and docs/testing.md). Chunk 03 fans out by package once the pinned run names its reds: one Sonnet delegate per package group, each in its own worktree cut from this branch, owning only its package's test files, the main session integrating. 05 is one Sonnet delegate on the evals branch. 04 and 06 are decided after the pinned run's cause list: serial unless they split by package the same way."
---

# Build plan: test cacheability, phase 1

## Goals

**Response taken:** the owner said "Yes to all recs" on 2026-12-13 to "start the test-caching cleanup now ... measure
before and after" (`.prawduct/owner-rulings.md`, with this session's reading kept apart). Binding: 2026-12-03 (phase 0,
#1410) and 2026-12-10 (no `threetears.ambient`; testament pins the wall clock and entropy per test, testament#1470,
shipped). Backlog #1408 carries the settled pin design.

**Product:** make the unit suite's tests cacheable by turning on testament's pin, so a test that reads the wall clock
or draws randomness in its own thread no longer blocks its reuse, and fix or decline what the pin cannot reach. Then
measure: the share cacheable, the share served when an unchanged tree runs again, wall and test time, closure breadth.

**Sources, re-derived on this base (8fe39f798, #1410's head, develop 73d2a319d merged):**
- The newest full default-suite snapshot on this machine is at ed580dfde (2026-12-13, a tree without #1410): 68,927
  items, 41,206 cacheable, 27,716 not. Its two largest causes (`test_retrieval_admission` and `test_server_identity` at
  import) are fixed on this base by #1410. The rest of its top 20 are clock and entropy reads in the test's own thread
  (evals' `schema/models.py`, `FakeKvBucket.__init__`, `catalogue._load_once`, `searxng`, `standalone`,
  `circuit_breaker._fingerprint`, ...), which the pin serves; a cgroup file read (`cpu_quota._v2_quota`, 186 alone); a
  subprocess (`tests/test_test_sh_script.py:_run`, 92); and `shared_arrow`'s worker server (`_wake_server`,
  `_serve_pieces`: entropy and a socket on another thread, process scope, up to 1,133 after those above).
- `row_epoch._wall_ms` (process scope in the advisories) was reached at import through `test_epoch_scopes.py`, which
  #1410 fixed. In a test it is a clock read the pin serves. What remains is the hybrid clock's last stamp, kept in
  module state across tests (pin caveat "timestamps kept across tests"): chunk 03 finds out whether any test leans on it.
- `integration` (2,485 items, 4 cacheable) and `integration_yugabyte` (2,035, 0): every test's services are child
  processes (`services.py:_spawn`, `_run_checked`) reached over sockets. Nothing there can be reused, so the suites are
  declined whole (chunk 01), never fixed test by test.
- The coordinator did not answer `testament cacheability --suite default` (75 s timeout) or `testament report` during
  the survey. The before run (Measurement) supplies both on this base.

**Architecture:**
- **The pin is the suite's, on the default suite only.** `[suites.default.pin]` with a recent anchor and `entropy =
  true`. The timing suites and `release` are declined already. The integration suites are declined whole and talk to a
  database whose clock is real, so pinning them would only make reds. Every runner on the pool reports the `pin`
  capability (coordinator 0.107.0, client 0.105.2).
- **Exceptions are per test, with a reason.** `@pytest.mark.testament_pin(clock="live", why=...)` where the value meets
  a clock outside Python (a file's mtime, SQLite's or DuckDB's now, OpenSSL's certificate check, a child process);
  `clock="frozen"` for a test that needs exact stamps. `live_sites` only for a product function every caller of which
  meets an outside clock. The marker is registered in `pyproject.toml`'s `markers`; on plain pytest it does nothing.
- **Every test passes pinned (the pool) and on the real clock (laptop, GitHub shards).** No test asserts the anchor's
  date.
- **Stay out of other open work.** `row_epoch.py`, `shared_arrow.py`, `testing/kv.py`, `testing/services.py` (#1447,
  #1461), `scripts/test.sh` and `scripts/test-integration.sh` (#1163), `search/standalone.py` and `extract.py` (#1473,
  #1306), `scripts/typecheck.sh` and `docs/dev-workflow.md` (#1476) are not changed here; what they would need is
  written up. `.testament.toml`, `pyproject.toml`, `conftest.py` and `docs/testing.md` are shared with #1447/#1461/#1163;
  this plan edits only hunks those PRs leave alone (a new table, a markers line, a new section).
- **packages/evals belongs to the evals line** (chunk 05): its changes go on `chore/test-cacheability-p1-evals`, never
  in the develop PR, but for the two live-clock markers Decisions 05 records. The pin entry that covers evals is the
  root `.testament.toml`'s, in the develop PR.

**Out of scope:**
- #1461's core and enforcement long poles;
- turning on the `Test caching` switch or same-inputs serving (an admin's and the owner's call; Measurement says what
  the numbers support);
- changing testament, prawduct or any library (findings are written up, chunk 08).

**Decisions made mid-build:**
- Run B (before, 8fe39f798, one run each, by the integrating session; outputs and `before.sh` in the session's
  scratch `cache-measure/`): default 64,575 items, 37,871 cacheable (58.6%), 26,685 not, 19 declared
  (`testament cacheability --offline --json`, B1-cache); B1 exit 1 (3 release-tag failures from #1410's base, 1
  loop-stall flake), default wall 302 s (client `total_s`), test time 10,794 s (`report.suites.default.durations`).
  B2, the same tree with the cache allowed: 35,956 of 64,594 served (55.7%, `report.cache.fates`); its wall (511 s) is
  noise, brooks-14th-mbp was overloaded. Closure breadth: every one of the 200 files `top_files` lists (196 non-test
  modules) is in all 18,602 keyed results' closures, so the true count is at least 196 and `--limit` caps it.
- Run B's process-scope causes on this base: `row_epoch._wall_ms` reached at import through
  `test_stamp_wire.py`'s module constant (580 alone), `test_assignment_customer.py`'s parametrize ids (B2: 4,185),
  evals' `analysis/stats.py` (`_repeated_reach`, `bet_order`; chunk 05). Chunk 04 starts with the two test files,
  before run P, since the pin cannot reach a read at import; a static scan of every test tree for import-time
  clock and id calls found eight such files outside evals (acl, conversations, core), all fixed the same way.
- 01: the guard also holds the converse: only suites that start the services or are exclusive may decline whole, so
  `default` and `release` can never be declined to quiet their causes.
- 02: anchor 2026-12-01T00:00:00Z: recent, so a test whose fixtures carry dates near today behaves pinned as it does
  on the real clock; a certificate or other outside-clock comparison takes the marker rather than a later anchor.
- 07 decided 2026-12-13 (owner): the block goes in `docs/testing.md`; and the cgroup read (04, below) is answered
  by `THREETEARS_CPUS`, which `effective_cpu_count()` reads before this process's own cgroup (an explicit `root` still
  reads that cgroup) and `.testament.toml`'s `env` sets to 4. Was: 07 deferred to the owner: the repo holds no testament agent block to refresh (the advice fires because none exists).
  Adding v9 puts 163 lines into every session's context, and its "run `testament run`, not pytest" overlaps the repo's
  own "always the scripts" rule, which hands off to testament. Asked rather than added.
- Run P (pinned, 915f5da3d): default 48,304 of 64,578 cacheable (74.8%, P1-cache), up from 58.6%. Reds the pin
  made (in P1 and P2, absent from B1/B2): three git-store tests (a pinned now against git's commit dates and file
  mtimes), the observe shutdown bound (a log record stamped on the flush worker's thread against a pinned
  `time.time()`), and search's TLS test (certificates dated on the pinned clock, checked by OpenSSL on the real one;
  its name-mismatch sibling passed for the wrong reason). Every other P failure is in B too or is brooks-14th-mbp's
  overload (300 s stalls, OOM kills, a Chromium crash).
- 03: the outside-clock comparisons are `live_sites` (the two git-store functions, search's certificate helper), not
  per-test markers: every caller of those functions meets an outside clock, so the site is the honest place. The
  observe test measures its bound on `time.monotonic` at both ends instead (a duration, which the pin never touches).
- 04 after P: scrape's four test modules built a `CollectionRegistry` at import (its origin id is a uuid7), the
  largest non-evals process-scope cause besides shared_arrow (2,233 items); built on first use now. models' unit tests
  read `~/.config/anthropic/active_config` through the SDK (141); a models conftest points `ANTHROPIC_CONFIG_DIR` at
  an empty temp directory. A memory test wrote a probe module into the source tree (795 results without a same-inputs
  key); it writes under `tmp_path`. Tests whose subject is a shell script or a fresh interpreter are declared by site.
- 04, the host name, left on purpose (review R-1): run P names no `host` cause at all (no item's cause is one); the
  survey's single host site (`search/extract.py` `_record_from_elsewhere`) is in #1473's and #1306's files and is
  written up there. (The cgroup read R-1 also named is answered by `THREETEARS_CPUS`: see 07 above.)
- 05, the evals branch is never merged (2026-12-13, after run E): `chore/test-cacheability-p1-evals` (538fa749e)
  changed only the root `.testament.toml` (the pin table) and `pyproject.toml` (the marker), no packages/evals file,
  so merging it would put root files on the evals line, which carries evals only. It stays as run E's tree. evals/main
  gets the pin when develop, carrying this PR, next merges in.
- 05, one evals change rides the develop PR (cumulative review, 2026-12-13): the two run-start tests in
  `packages/evals/tests/test_providers_model.py` are marked `testament_pin(clock="live")` here. The pin that makes
  them flaky is the root `.testament.toml`'s, which this PR adds and which applies to develop's own copy of those
  tests, so the marker lands with the pin or develop's suite carries the flake. evals/main gets marker and pin
  together through develop's next merge. The evals branch has the pin without the markers; it is never merged (the
  bullet above), and run E is the only run of it. Two decorators on a test file, no product code.
- 05: the evals branch is cut from evals/main's tip at the time (98f57657, which contains ea4371512) and carries the
  same pin table; evals/main already draws `bet_order` and `_repeated_reach` from its own `SeededDraw`, so the largest
  process-scope evals cause in develop's run is fixed on the evals line already and reaches develop with its next
  merge. Seeded `random.Random` draws in evals tests (~150 sites, seven certificate-fed helpers) are left: `SeededDraw`
  lacks `choices`/`random`/`gauss`, and converting them changes the sampled replicates; written up for phase 2.
- 06: findings only, measured (see the PR body): YugabyteDB's suite spends 39% of its time (52,003 s in 7 days) in
  memory's `applied_schema`, 833 setups at a 62 s mean, so `tests/pg_template.py`'s kept schema is dropped and
  re-migrated almost every test; the long poles of the unit suite are evals render checks and #1461's.
- 04: what the pin leaves live in the touched files: `nats_proxy._ProxyConnection._copy_payload` / `_tx_payload`
  (`os.urandom` on a thread other than the test's); `nats_proxy.py` is #1447/#1461's, so written up.

**Level:** Medium-high. The pin's mechanics are documented (`testament guide optimize nondeterminism`, the manifest
reference); which tests turn red under it is known only after the pinned run.

## Build Chunks

### Chunk 01: The database suites decline caching whole

- **Description:** `uncacheable = "<why>"` on `[suites.integration]` and `[suites.integration_yugabyte]`: each test's
  session starts Postgres or YugabyteDB, NATS and S3 as child processes and talks to them over sockets, its subject
  outside the tree. A guard test fails when a suite that starts the services (its `env` sets
  `THREETEARS_TEST_SERVICES`) stops declining. `docs/testing.md` says so in the integration section.
- **Depends on:** none
- **Tests:** the guard; it trips with either declaration removed (a scratch edit, confirmed once)
- **Acceptance:** `testament cacheability --suite integration` lists no causes, only the suite declared
- **Done when:** committed as `chore(test-cacheability): … (Chunk 01)`

### Chunk 02: The default suite is pinned

- **Description:** `[suites.default.pin]` (`clock = "2026-12-01T00:00:00Z"`, `entropy = true`), the
  `testament_pin(clock=..., entropy=..., why=...)` marker in `pyproject.toml`'s `markers`, and a `docs/testing.md`
  section: what the pin serves, what stays live, the marker, and the rule that a test passes pinned and unpinned.
  `.prawduct/project-state.yaml`'s evidence command is unchanged (it already runs the default suite through testament).
- **Depends on:** none
- **Tests:** none new; the pinned full run (Measurement, run P) is this chunk's proof
- **Acceptance:** the pinned run's reds are listed, each with its cause, in Decisions; this chunk does not end until 03
  has made them green
- **Done when:** committed as `chore(test-cacheability): … (Chunk 02)`; STOP for run P

### Chunk 03: What the pin turns red is fixed in the test

- **Description:** for each test red under run P and green in run B: a value compared with an outside clock takes
  `testament_pin(clock="live", why=...)`; one needing exact stamps takes `clock="frozen"` or a freezegun freeze; one
  leaning on a stamp an earlier test left in module state (the hybrid epoch clock, a cache) is given its own; one
  asserting the anchor's era is rewritten to read its own clock. Each changed test passes pinned (`./scripts/test.sh
  <package> <file>`) and on the real clock (`TESTAMENT=off TESTAMENT_OFF_REASON=... ./scripts/test.sh <package>
  <file>`, named files only). Each changed test names the code change that would turn it red.
- **Depends on:** 02 and run P
- **Partition:** by package, one Sonnet delegate per group when there are more than a handful of files
- **Critic mode:** chunk
- **Done when:** committed as `chore(test-cacheability): … (Chunk 03)`; Critic run

### Chunk 04: What the pin cannot reach

- **Description:** from run P's cause list, top down by *frees*: reads at import (the pin leaves them live), draws on a
  thread other than the test's, seeded `random.Random` in tests (still counted), child processes, files outside the
  tree (`cpu_quota._v2_quota`'s cgroup read), the host name. Fix by giving the test what it reads; decline (marker with
  `why`, or a `site`) only where the read is the test's subject (`test_test_sh_script.py` runs the real `test.sh`).
  Sites in files other open PRs change are written up for later, not changed.
- **Depends on:** run P
- **Critic mode:** chunk
- **Done when:** committed as `chore(test-cacheability): … (Chunk 04)`; Critic run

### Chunk 05: evals passes pinned and unpinned (evals branch)

- **Description:** on `chore/test-cacheability-p1-evals` (from `origin/evals/main`), #1408's work: evals tests pass
  under the pin (run P's evals reds on evals/main's tree, run E) and on the real clock; outside-clock tests take the
  marker that turns the pin off, with a why; `analysis/stats.py`'s import-time reads (`_repeated_reach`, `bet_order`)
  move to first use; `test_simulated_equivalence` and the other seeded simulation draws move to a deterministic stream
  only where no statistics certificate's `DECIDES` file changes (else written up). `test_reads_past_fifty_thousand.py`
  (350 s) is looked at for a cheaper equivalent proof. Pushed, no PR.
- **Depends on:** 02 (the pin entry; the evals branch carries a copy of the root `[suites.default.pin]` table so its
  own runs are pinned the same way), run E
- **Critic mode:** chunk (on the evals branch's diff)

### Chunk 06: Slow, flaky and database-suite time outside the long poles

- **Description:** from `testament report --json` and run B/P's `slow_tests`/`slow_batches`, the slow and flaky tests
  outside #1461's core/enforcement set and outside open PRs' files: cheaper setup, split parametrization, a fixed sleep
  replaced by the event. For the database suites, `testament time --suite integration --by fixture`: migrations per
  test where a template or module fixture would do, tests that need no database. Changes inside `services.py` or
  `pg_template.py`'s owners in open PRs are written up.
- **Depends on:** run B
- **Critic mode:** chunk

### Chunk 07: The testament agent block

- **Description:** `docs/testing.md` gains testament's agent block (v9, `testament guide agent-block`), the repo's
  own additions kept: tests run through `./scripts/test.sh` / `test-integration.sh`, which hand off to testament; the
  pool-only no-verdict rule. Owner ruling 2026-12-13: testing.md, not `CLAUDE.md` (every session's context). testament
  reads only `AGENTS.md` and `CLAUDE.md`, so the `agent_block` advice keeps printing, and the section says so.
- **Depends on:** none

### Chunk 08: Measured, written up, reviewed

- **Description:** the before/after table (Measurement), each figure with its command; findings for testament,
  prawduct and libraries (written, not changed); a change fragment under `.prawduct/changes/`; `/prawduct:critic
  cumulative`; `/prawduct:pr create` into develop, body starting "**Stacked on #1410. Merge #1410 first.**". Not merged.
- **Type:** cumulative-final
- **Depends on:** 01-07, run A

## Measurement

One run each, on a quiet pool, and said to be one run. The integrating session runs every whole-suite run; this branch
names them. Runs: **B** (before, tree 8fe39f798), **P** (pinned discovery, after chunk 02), **E** (evals branch, after
chunk 05), **A** (after, the PR head). Each records: per suite, `report.durations` (wall, total test time) and
`report.counts`; `testament cacheability --offline --json` straight after (share cacheable, causes); a second run of
the same tree without `--no-cache` (`report.cache`: share served); closure breadth, the non-test files in at least 90%
of results' closures (`tier2` *files in the most closures*, `testament cacheability --since <run start> --limit 200
--json`). A difference inside run-to-run spread (the pool's runners differ ~3x in speed) is called noise.

### Results

One run each. Commands are the Measurement paragraph's.

| | B (8fe39f798) | A (22da8b9f5) | A' (a7641793a, `THREETEARS_CPUS`) |
|---|---|---|---|
| default items cacheable (A1 `--no-cache`, then `cacheability --offline`) | 37,871 of 64,575 (58.6%) | 51,573 of 64,579 (79.9%) | 52,108 of 64,587 (80.7%) |
| served when the same tree runs again (A2, `report.cache.fates.served`) | 35,956 of 64,594 (55.7%) | 48,922 of 64,598 (75.7%) | 45,151 of 64,606 (69.9%) |
| default wall (`report.suites.default.timing.client.total_s`) | 302 s | 304 s | 328 s |
| reds | the 3 `release_tags` tests of #1410's base | the same 3 (+1 host flake) | the same 3 |

- A' served fewer than A: 4,870 of its items were a `first_run` (no earlier result on those inputs), and 8 more
  failed only on brooks-14th-mbp, overloaded (300 s stalls, test processes killed); A1 of the same tree passed them.
  The cacheable share, which no rerun's batching moves, is the figure this plan's goal reads.
- `cpu_quota` is no longer a cause in A' (it was in A).
- Evidence for A' recorded by `prawduct-hook test-evidence record`: 64,540 passed in default, the 3 base reds in
  release (owner ruling 2026-12-13, fd01cd342 on evals/main: the gates go past them).

## Governance Checkpoints

Chunk reviews after 03 and 04 (medium); 01, 02 and 07 ride the cumulative review; the evals branch's chunk 05 has its
own chunk review. The cumulative review at chunk 08 is the PR gate.
