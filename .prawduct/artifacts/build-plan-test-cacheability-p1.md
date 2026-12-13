---
artifact: build-plan
version: 1
scope: test-cacheability-p1
branch: chore/test-cacheability-p1
base: develop
working-branches:
  - chore/test-cacheability-p1-evals (from origin/evals/main ea4371512; packages/evals only; pushed, no PR; the integrating session merges it into evals/main)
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
      - "secrets are referenced, never held by value → inapplicable because no chunk touches a secret"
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
  in the develop PR. The pin entry that covers evals is the root `.testament.toml`'s, in the develop PR.

**Out of scope:**
- #1461's core and enforcement long poles;
- turning on the `Test caching` switch or same-inputs serving (an admin's and the owner's call; Measurement says what
  the numbers support);
- changing testament, prawduct or any library (findings are written up, chunk 08).

**Decisions made mid-build:** (none yet)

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

- **Description:** `CLAUDE.md` gains testament's agent block (v9, `testament guide agent-block`), the repo's own
  additions kept: tests run through `./scripts/test.sh` / `test-integration.sh`, which hand off to testament; the
  pool-only no-verdict rule. The `agent_block` advice stops.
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

## Governance Checkpoints

Chunk reviews after 03 and 04 (medium); 01, 02 and 07 ride the cumulative review; the evals branch's chunk 05 has its
own chunk review. The cumulative review at chunk 08 is the PR gate.
