# Testing 3tears

The suites, why several of them sit outside `./scripts/test.sh`, how to make the integration
suite run everything it can, and how test fakes declare what they stand in for. The rules are in
`CLAUDE.md`; this is the detail behind them.

## Run only what you're working on

```bash
./scripts/test.sh scrape          # one package: packages/scrape/tests/
./scripts/test.sh agent/memory    # one agent-family package: packages/agent/memory/tests/
./scripts/test.sh agent           # the whole agent family: packages/agent/
./scripts/test.sh core -k lease   # one package, narrowed; pytest's options pass through
./scripts/test.sh evals packages/evals/tests/test_fastmcp_transport.py   # one file, not all of evals
./scripts/test.sh evals packages/evals/tests/test_fastmcp_transport.py::test_name   # one test
./scripts/test.sh --not-area evals   # everything but evals, on the pool
./scripts/test.sh                 # everything
```

`./scripts/test.sh <package>` runs that package's `tests/` and nothing else, so evals stays out
unless you name it (`./scripts/test.sh evals`). Name test files or `file.py::name` node ids after
the package and only those run, on the pool as locally, so a one-file run takes seconds rather
than the whole package's minutes. A bare `./scripts/test.sh` runs every package and
the repo-level `tests/`, and evals is most of that test time (roughly four fifths of a full run;
see "Where the unit suite's time goes" below).

To run everything but evals, select by testament area: `./scripts/test.sh --not-area evals` (or
`testament run --not-area evals`). Areas are named slices of the one unit suite, declared in
`.testament.toml`'s `[suites.default.areas]` (the `loop_timing` suite repeats them): `evals`, `enforcement` (`packages/enforcement/` and
`tests/enforcement/`), `core`, `agent` and `platform` (every other package and the repo-level
`tests/test_*.py`). `--area NAME` runs one; both repeat. `test.sh` passes them to testament ahead of
the pytest selection, and they combine with a package or test paths. Only the pool knows the
areas, so a run that would go local (`TESTAMENT=off`, an environment gate, a flag that keeps it
local, CI, no testament) refuses them and exits 2; a `-m` goes to the pool with them. On the pool an area costs what its folder does: `--area core` collected
the same 5,223 tests as `packages/core/tests/` in about the same time (31 s against 30 s), so a
package run stays a path, which also works locally.

Run everything at the gates: before you open a PR (`./scripts/check-all.sh`, which runs
`./scripts/test.sh` and the suites below that it does not), and on the integration branch before it
merges into `develop` (`./scripts/check-all.sh --boundary`, which adds the YugabyteDB suites whatever
changed). CI runs on every PR as well, except a draft (the YugabyteDB suites run on the merge instead): a draft PR runs no suite, so push to it
freely, and marking it ready for review runs CI once. On a draft the required `check` is red, saying so
(never skipped, which would read as a pass), until that run. check-all sends every
suite to the pool first (unit, integration, the two floors and the sidecar) and runs lint and typecheck while they
run: the suites wait on the pool's runners, not this machine, so one after another only adds their waits up. A red ends it with its
status and stops what is still running: a local red at once, a pool red when the local step running
as it arrives ends. Off the pool route (no testament, CI, `TESTAMENT=off`, or one of `test.sh`'s
environment gates set) `test.sh` runs the unit suite on this machine, so check-all runs it first and
alone, before lint: beside the local steps on the same cores, the loop-stall guard and the
`loop_timing` tests would fail at random. There the floors and the sidecar run on this machine too, after
typecheck, under the same rules: a red ends the gate, and one that exits 2 (its script refused, say for a
`TESTAMENT=off` with no reason) is named at the end as not run.

`check-all.sh` also runs the two suites CI's `static` job runs beside the unit suite:
`./scripts/test-mcp-floor.sh` (the MCP tests of 3tears-mcp, 3tears-models and 3tears-evals' fastmcp
extra on exactly the mcp and fastmcp floors they declare, overlaid on the locked environment; 3tears
supports MCP SDK 2.x only) and `./scripts/test-otel-floor.sh` (observe's OpenTelemetry tests at its
declared floors, in an isolated environment). Both set their own dependency versions, so
`test.sh` alone does not cover them: PR #1087 went red in CI on a
suite of this kind after every local gate was green, because none of them ran it.

Each is a suite of its own on the testament pool (`mcp_floor`, `otel_floor` in `.testament.toml`), whose
command is the script itself: `./scripts/test-mcp-floor.sh pytest <args>` runs pytest at the floors with
exactly those arguments, and refuses if the floors did not take. observe is installed editable there, so the
tests import the checkout's own source: uv does not rebuild a built one when only its source changes, and a
runner would go on testing an earlier commit's. Run the script and it sends its suite by
`test.sh`'s own route: the pool where testament is installed, this machine in CI, with no testament, under
an environment gate, or with `TESTAMENT=off` and a `TESTAMENT_OFF_REASON`. When the pool gives no verdict
it exits 2 and runs nothing here, as `test.sh` does. The pool leaves out the four live Claude CLI tests
(`secrets`), which skip in this lane anyway unless `THREETEARS_LIVE_CLAUDE_CLI` is set; setting it keeps the
run on this machine, with them in it.

## The sidecar suite

`./scripts/test-sidecar.sh` runs the nodriver sidecar's own tests. nodriver is AGPL-3.0 and never
enters the workspace venv, so `test.sh` carries `--ignore` for the sidecar and cannot run these.
Separate but not optional: `check-all.sh` runs it, and CI does not. Until it existed, a ruff autofix wrote a syntax
error into `hitl.py` that passed lint, mypy, and the entire workspace suite.

It takes `test.sh`'s route, as the floors do: on the pool it is the `sidecar` suite, in the sidecar's own venv
and on the sidecar's own Python. That is 3.12, which the runner fetches: on the pool image's 3.14 the syntax
error above is valid.

## The unit suite runs on four workers

`./scripts/test.sh` with no package, and CI, run the unit suite under pytest-xdist as
`-n 4 --dist loadgroup`. The root `conftest.py` puts every test in its package's xdist group, so
each package runs in one worker in its usual order, and packages run side by side. A
single-package run (`./scripts/test.sh core`) stays serial. On the local route (`TESTAMENT=off`, or
no testament) pass `-n 0` to run the whole suite serially, for a debugger or to rule out the
parallel run; on the pool route `-n` changes nothing, since testament splits the tests itself.

On GitHub's runners CI runs the same thing as parallel shards, through
`./scripts/ci-unit-tests.sh --shard <name>`: `evals-1` to `evals-8`, `core` (with datasources),
`tests`, and `rest` (the agent family and every other package). A worker's memory only grows over
its session, and one session over the whole suite grew four workers past the runner's 16 GB, so
the job was killed with no summary. Each session starts fresh workers, and together they collect
exactly the tests one session would.

An evals shard runs on one worker (evals is one xdist group), so its wall clock is the sum of its
tests. pytest-split cuts evals into eight runs of about equal recorded duration, from
`.test_durations` at the repo root. Refresh that file from the testament pool's history with
`./scripts/update-test-durations.sh` when the `unit (evals-N)` jobs drift apart; stale entries
only cost balance, never a test.

Where `testament` is installed (outside CI), `test.sh` hands the run to its
runners instead (testament 0.113.0 or later: a client older than 0.113.0 refuses this manifest,
whose `[cache] memo` it does not know, and runs nothing; upgrade with
`uv tool install --force --python 3.14 git+ssh://git@github.com/brookstalley/testament@v<version>`,
where `testament status --json` names the pool's `coordinator_version`), and none of the above applies. Testament distributes the tests itself, and a run
there leaves out the integration and `loop_timing` tests, the `docker` and `secrets` ones, and the
`long_simulation` shards (`.testament.toml` selects `-m "not integration and not loop_timing and not
docker and not secrets and not long_simulation and not release_tags"`; the `loop_timing` tests have their own suite,
one batch a runner, which `test.sh` runs after a whole package's unit run;
the `release_tags` tests have theirs too, below).
A `long_simulation` test is one shard of the statistics certification
(`packages/evals/tests/test_certified_simulations.py`), which only the certification command runs, as the
manifest's `simulation` suite ("Statistical simulations" below). `docker` marks a test that drives a
Docker daemon itself, which the pool's image has none of, and `secrets` one that reads a
credential, which never ships to a runner; both run on this machine
(`tests/enforcement/test_docker_marker.py` and `test_secrets_marker.py` hold them to it). A
`-m` given to `test.sh` narrows that selection: testament sends `-m "(<manifest's>) and
(<yours>)"`. The manifest is `fallback = "pool-only"`: when the pool
can't take a run, it exits 2 naming the key instead of running the suite on your machine.

`-x`, `--maxfail`, `--lf`, `--ff` and `-n` go to the pool with the run, for named files and whole packages
alike: it stops a suite after the Nth failure, reads the last failures this machine recorded for the
worktree's runs, and splits the tests itself. After `-x`'s failure `test.sh` sends no further suite. `--lf`
is read suite by suite: one with no recorded failure runs whole, as pytest's own `--lf` does, so name the
failed test's file to rerun it alone. As on any pool run, a named file's integration, `loop_timing`, `docker`
and `secrets` tests are left out, and `test.sh`'s first line says what runs them.
`--sw` and `--nf` need one local pytest process, and `-s`,
`--capture=no`, `--pdb` and `--trace` need this terminal (testament runs those here whatever the
manifest says), so the pool can't take them. With only named test files (`.py` files or
node ids) the run goes local with them; any wider run (a package, a directory) is refused, exit 2,
with how to run it. A run gated by an environment variable (`THREETEARS_EVALS_RECORD`, `THREETEARS_LIVE_*`,
`TAVILY_API_KEY`) stays local, since its tests would skip on runners without it; that is how the
live Tavily test runs: `TAVILY_API_KEY=... ./scripts/test.sh search packages/search/tests/test_embedded_smoke.py`. Any other run goes local only with
`TESTAMENT=off` and a stated reason, `TESTAMENT_OFF_REASON="..."`, which `test.sh` prints; without
the reason it refuses and exits 2. While the pool answers, named test files go there too: on a machine several
agents share, their few files each under `TESTAMENT=off` add up to its largest local test load.

### test.sh's verdict over the suites it ran

One pool run of `test.sh` can send a selection to up to three suites: the unit suite (`default`), a package's
`loop_timing` suite, and the `release` suite (the `release_tags` tests, which the unit suite deselects). It is one
pytest session split across suites, so it answers as pytest answers a session, from each suite's status, by the
first row that holds:

| The suites' statuses | `test.sh` exits |
|---|---|
| any suite failed (1, or any status but 0, 2, 5 and 75) | that status, 1 for a test failure |
| otherwise, any suite gave no verdict (2, or testament's 75) | 2: "testament gave no verdict", stop and tell the person |
| otherwise, every suite collected nothing (5) | 5: your selection collected nothing |
| otherwise | 0 |

A suite that collected nothing beside one that ran tests is no failure, as pytest's own session collecting the
same tests would not be: naming only release-tag tests leaves the unit suite nothing, and a package with no
wall-clock test leaves `loop_timing` nothing.

What the release suite is sent: every marked file a named file or directory reaches (or a package's, or on a whole
run the suite's own list), and the node ids named into marked files, as given. An `--area` or `--not-area` keeps the
marked files in the areas it selects (`[suites.default.areas]`); the release suite has no areas of its own. So a
`--changed-since` goes to the unit suite alone, and the release suite runs what the run selects as it would without one,
as testament runs a suite with no areas whole under `--changed-since`.

One function in `scripts/test.sh` (`suite_verdict`) computes the table, and `tests/test_test_sh_script.py` runs it a
row at a time. A run with more than one suite prints each status first ("default suite exit 5, release suite exit
75").

### When the pool is down

The rule while the pool can't take runs: **CI's GitHub shards gate the unit suite, CI's
`integration` job gates the part of the integration suite it covers, and a PR's author runs
everything else locally.** Nobody runs the whole unit suite on a laptop.

**How it shows.** `./scripts/test.sh` exits 2 and ends with "testament gave no verdict". From
testament 0.46, testament itself exits 75 when the pool could not serve the run, and 2 for every
other stop. `test.sh` turns its 75 into 2 and first prints "testament exit 75", so a 75 is always the
pool. Testament names the cause:
- `coordinator_unreachable`, `no_runner`, `connection_lost`, `batches_lost` or `env_build_failed`:
  the pool;
- `machine_not_set_up`: this machine has no key; `unauthorized` or `revoked`: its key was revoked;
- `bad_manifest` with "a key it doesn't know may need a newer one": this machine's testament is
  older than this manifest needs (above); upgrade it.

`testament run --probe` and `testament status` say whether the pool answers.

**Iterating.** Name the files and run them here:
`TESTAMENT=off TESTAMENT_OFF_REASON="pool down" ./scripts/test.sh core packages/core/tests/test_x.py`.
On a machine with room for it (not the laptop), a package works the same way.

**Before a PR.** Run `./scripts/check-all.sh`. With the pool down it still runs lint and typecheck, then
fails at the end naming each suite that did "NOT run": unit, integration, MCP floor, OpenTelemetry floor and
sidecar. The last three can run here if the person agrees, one at a time:
`TESTAMENT=off TESTAMENT_OFF_REASON="pool down" ./scripts/test-sidecar.sh`, and `test-otel-floor.sh -q` and
`test-mcp-floor.sh -q` the same way. The sidecar and OpenTelemetry-floor suites are small; the MCP one runs
thousands of tests on four workers, and CI's `static` job runs both floors whatever the pool does, but never the
sidecar. Those lines are expected only when the testament error above
them is one of the pool or machine causes listed here; any other exit 2 (a `TESTAMENT=off` with no
reason, `path_not_found`, a crash in the code under test) is yours to fix. Every other check above
them must be green.

For the integration suite, run the packages your change touches through testcontainers, one at a
time: `TESTAMENT=off TESTAMENT_OFF_REASON="pool down" ./scripts/test-integration.sh <package> -rs`
(it needs Docker; the `process_only` modules, which check the pool's own services, are left out). A
whole run that way is about an hour of containers on a laptop: do it on a machine with room, if at
all. What needs a laptop either way, pool or not, is `--here` (below). Push: CI's `route` job finds the pool down and runs
the unit suite on the GitHub shards, and their verdict is the unit gate. To run the whole unit
suite yourself anyway, use a machine with more memory than a 16 GB CI runner, run it the way CI
does (`TESTAMENT_OFF_REASON="pool down" ./scripts/ci-unit-tests.sh`, in sessions), and expect
hours. Never `TESTAMENT=off ./scripts/check-all.sh`: its one session over every package is the run
that OOM-killed four workers on 16 GB.

**CI.** CI takes the shards on its own when its probe fails, when the client can't be installed,
or when the run is lost. One case stays red instead: the pool answers the probe and then fails
every run for its own reasons, for example `env_build_failed` on every branch, or a manifest
refused after the probe. Then set the repo variable `TESTAMENT_CI` to `off` (*Settings → Secrets
and variables → Actions → Variables*) and re-run the checks. Delete it when the pool is back.

**Releasing.** `release.yml` runs the unit gate on the pool only, both suites, and never falls back
to the shards or a GitHub runner: with the pool down a release waits for it (`docs/releasing.md`).

**On another machine.**
- With no testament installed, `test.sh` runs locally, as it always has, and so does
  `check-all.sh`'s unit step: one session over every package, the run that OOM-killed four workers
  on 16 GB. On such a machine run the unit suite as CI does instead,
  `TESTAMENT_OFF_REASON="no pool here" ./scripts/ci-unit-tests.sh`, and the rest of `check-all.sh`'s
  steps by hand (`lint.sh`, `typecheck.sh`, `test-mcp-floor.sh -q`, `test-otel-floor.sh -q`,
  `test-sidecar.sh`).
- With testament installed but not enrolled, holding a revoked key, or older than this manifest needs, every
  run exits 2. Run named files with `TESTAMENT=off TESTAMENT_OFF_REASON="..."`, or upgrade (above)
  and enrol (`testament login --console <the pool's console address>`).

**Agents** stop and tell the person. They never rerun a unit-suite package or the whole unit suite
with `TESTAMENT=off`, never run `ci-unit-tests.sh` or raw `pytest`, and never edit `.testament.toml`.
While the pool is down, named test files under `TESTAMENT=off` are fine; while it answers they go to it.
The integration suite's local route above (one package at a time, on a machine with Docker), and the
floors' and the sidecar's, are for the person to choose: an agent asks first.

### CI on the testament pool

CI's unit + enforcement suite takes one of two routes, and `check` is green only when the route
that ran to a verdict passed:

- **The testament pool**: `unit (testament pool)` (`unit-pool`) runs `./scripts/ci-unit-pool.sh run`
  (the unit suite, then the `release` suite; one outcome for both), and beside it
  `loop_timing (testament pool)` (`loop-timing`) runs `./scripts/ci-unit-pool.sh run loop_timing`.
  GitHub's runners only wait.
- **The GitHub shards** (above), otherwise.

The jobs, and what `check` (the one required status) reads:

| Job | Needs | Runs | `check` |
|---|---|---|---|
| `route` | nothing | chooses the unit route | reads its choice |
| `unit-pool` | `route`, on the pool route | the unit suite on the pool | reads its verdict |
| `loop-timing` | `route`, on the pool route | the `loop_timing` suite on the pool, or its fallback | reads its verdict after a pool verdict on the unit suite |
| `unit` (the shards) | `route` and `unit-pool` | the whole suite, when route chose the shards or the pool was lost | reads its verdict then |
| `static` | nothing | lint, typecheck, the CHANGELOG check, the OpenTelemetry and MCP floors | red unless it succeeded |
| `check` | all of the above | the verdicts, then the attribution check on a pull request | |
| `integration` | nothing | the integration tests against service containers | not read: reported only |

`static` and the unit route start together, so a lint or type error reaches a pull request in
minutes rather than after the unit verdict, and `check` reports every red it can see in one round:
its `static` step and the attribution step run whatever the unit verdict ended. A doc-only pull
request runs every job's `scope` step (`./scripts/ci-scope.sh`), which skips the rest of its steps,
and the job still succeeds.

The `route` job chooses, with `./scripts/ci-unit-pool.sh route`. It takes the shards, without
asking the pool, when the repo variable `TESTAMENT_CI` is `off`; when no `TESTAMENT_KEY` secret
reached the run (a fork's pull request gets none); when the event is neither a push nor a pull
request from a branch of this repo (ci.yml withholds the key then too, whatever GitHub's fork
policy does); or when no `TESTAMENT_COORDINATOR` variable names the pool. Otherwise it installs
the client and runs `testament run --probe`, which asks the coordinator whether a run is possible:
the project allowed, a runner connected that can take it, disk to record it. A probe that says no,
one with no answer within 60 seconds (`TESTAMENT_PROBE_TIMEOUT`), or a client it cannot get, routes
to the shards too.

**When the pool is down or lost, CI falls back to the shards**, never to testament's own local
fallback (`--no-fallback`), which would run the whole suite in one session on one runner: that
OOMs its xdist workers (`ci-unit-tests.sh`'s header) and takes about two hours.

| The probe | The pool's run | What runs | `check` |
|---|---|---|---|
| not asked: `TESTAMENT_CI=off`, no key, a fork's PR, no coordinator | | the shards | the shards' verdict |
| fails, gives no answer within 60 s, or the client can't be had | | the shards | the shards' verdict |
| passes | passed | the pool | green |
| passes | failed: a test failed or errored, nothing collected, or any other refusal (`forbidden`, `upgrade_required`, ...) | the pool only | red |
| passes | unreachable: `coordinator_unreachable`, `connection_lost`, `batches_lost` or `no_runner`, and no test failed; or the client could not be had, so nothing ran | the pool, then the shards | the shards' verdict |
| passes | the job broke, timed out (75 min) or was cancelled | the pool only | red |
| passes | passed or failed, and the `loop_timing` suite failed, or gave no verdict and its fallback on `loop-timing`'s runner failed or never ran | the pool, and beside it `loop-timing` (its fallback if any) | red |
| passes | passed, and the `loop_timing` suite gave no verdict and its fallback passed | the pool, and beside it `loop-timing` and its fallback | green, with a warning naming the fallback |
| passes | unreachable, whatever `loop-timing` ended | the pool, `loop-timing` beside it, then the shards | the shards' verdict alone: they run the `loop_timing` tests too (in `rest`) |
| `route` itself broke | | nothing | red |

A retryable ending (`coordinator_unreachable`, `connection_lost`, `batches_lost`) runs once more
before it counts. A fallback found during the run starts the shards only once `unit-pool` ends, so
that run takes the pool's time plus the shards'. A fallback is never silent: `route` or
`unit (testament pool)` or `loop_timing (testament pool)` says why in an annotation and its job
summary, and `check` names the route that ran and why in both, and how the `loop_timing` suite ended. `tests/test_ci_unit_pool_script.py`
pins the script's choices and `tests/enforcement/test_ci_unit_shards.py` runs `check`'s verdict
against each row.

**To take the shards on purpose**, set the repo's Actions variable `TESTAMENT_CI` to `off`
(*Settings → Secrets and variables → Actions → Variables*); delete it to go back. The secret stays.

**What the pool runs.** `testament run --suite default --fresh --no-cache --no-fallback -- -m "not
loop_timing"`. `.testament.toml`'s unit suite, `default` (the manifest is version 3, one table per
suite; `test.sh` names it too), selects `packages/` and `tests/` with `-m "not integration and not loop_timing
and not docker and not secrets and not long_simulation and not release_tags"`: the tests `ci-unit-tests.sh`
partitions, less the `loop_timing` ones, the `long_simulation` shards and the `release_tags` ones (all below), which
their own pool suites run; this `-m` names `loop_timing` again. `--fresh` runs every batch in a container started cold from the project's image (one
per runner, removed when the run ends), so nothing an earlier run left in a warm container reaches
the required check; it costs a cold start and a full `[setup]` (`uv sync`) on each runner it
reaches. `--fresh` does not turn off the cache, so `--no-cache` makes every test run rather than
serving an earlier passing result on the same tree. Every difference from the shard route:

- **Batches, not xdist workers.** The pool runs each batch with `-n 0`, its runners being the
  parallelism; the shards run `-n 4 --dist loadgroup` inside each session. An `xdist_group` still
  keeps its tests together on the pool.
- **`loop_timing`** runs in its own pool suite. Its tests bound the event loop's lateness by wall
  clock, and in a batch beside other work they fail on the runner's load, not the code (#1140).
  The unit run passes `-m "not loop_timing"`, which testament narrows the manifest's expression
  with rather than replacing it, and the `loop_timing (testament pool)` job beside it runs
  `./scripts/ci-unit-pool.sh run loop_timing`: `testament run --suite loop_timing --fresh
  --no-cache --no-fallback`, every package's and `tests/`' loop_timing tests, each batch alone on a
  quiet runner (`exclusive`), where the loop-stall guard holds them to exactly 0.25 s. The three timing suites
  (`loop_timing`, `integration_timing`, `integration_yugabyte_timing`) also decline caching whole
  (`uncacheable`): a verdict measures how quiet the host was, which no tree keys, so testament never reuses
  one, even on a run without `--no-cache`. It starts with the unit run, not after it, so the unit run's minutes
  and this suite's wait for a quiet runner overlap, and one failure does not hide the other. It cannot know
  whether the unit run will lose the pool; when it does, the shards run these tests in `rest`, and `check`
  reads the shards' verdict, not this job's.
  Why not GitHub's runner (2026-11-30): the tests are calibrated for a quiet host, and on GitHub's
  shared 2-4 core runner one absolute bound cannot be met.
  `test_copy_follower_stage_speed.py`'s wire-speed test took 12.95 s there against its 12.23 s
  bound, and 8.0 s on the pool's runner.
  **When the pool gives the suite no verdict** (lost, or `runners_loaded`: no quiet runner within the
  coordinator's wait), the job runs the tests serially on its own runner instead
  (`./scripts/ci-unit-tests.sh --loop-timing`), in a step named "FALLBACK", and that run's result is
  `loop-timing`'s. It is a shared runner, so a bound can miss there for the runner's sake. `check` is red
  unless the suite passed on the pool or its fallback passed; a suite that never ran is red, never a
  pass.
- **`long_simulation`** tests are left out of the unit suite, on the pool and on CI's shards. Each is one shard
  of the statistics certification, which its command sends to the pool as the manifest's `simulation` suite and
  reads back ("Statistical simulations" below); a `default` run never starts it, and a shard run alone certifies
  nothing.
- **`release_tags`** runs in its own pool suite, `release`, the one that ships the release tags (above):
  `testament run --suite release --fresh --no-cache --no-fallback`, after the unit suite's verdict, passed or failed.
  `run`'s outcome is both suites': failed when either failed, `unreachable` when the unit suite passed and the release
  suite gave no verdict (the shards then run every test, these among them, from a full-history checkout).
- **`docker` and `secrets`** are left out on the pool; the shards collect them. Every `docker` test
  is also an integration test, so the shards leave it out too. The `secrets` tests outside the
  integration set (the live Claude CLI batch, the live Tavily call) skip on the shards, which have
  neither credential, so neither route runs them.
- **The environment.** The pool's image (`docker/testament.Dockerfile`: `python:3.14` slim, a
  pinned uv) with `uv sync --frozen --extra vision`; the shards use `ubuntu-latest`, the latest uv
  and `uv sync --extra vision` (not frozen). The image also holds Postgres 16 with pgvector (from
  PGDG, pinned by major) and nats-server 2.14.2 and 2.12.6, for the integration tests to start as
  child processes once they run on the pool; `scripts/check-test-services.sh` fails the image's build unless they
  are there and prints their versions (`tests/enforcement/test_testament_image_services.py` holds
  the pins to the versions the tests name).
- **The split.** The pool batches by its own planner; the shards split evals by
  `.test_durations` and the rest by package.
- **Limits.** A pool batch stops at `batch_timeout_s` (30 min); each pool job at 75 min. A shard has
  no per-batch limit.
- **Nothing collected** is a failure on the pool (testament's exit 5); a shard session tolerates it
  (a session of only integration tests).
- **History.** The pool records every result under `TESTAMENT_BRANCH`, so `testament` can report
  on CI runs; the shards record nothing outside the job log.
- **The browser tests** (the evals render checks, marker `browser`) run on both routes. The pool's
  image installs headless Chromium with the locked playwright, plus DejaVu, so the package's pages
  (a local font stack) draw in the dev box's faces rather than a CJK fallback. The evals shards run
  `playwright install --with-deps --only-shell chromium`, cached by playwright's version. Both run
  `./scripts/check-fallback-fonts.sh`, which fails unless the generic families resolve to DejaVu, and
  both set `THREETEARS_REQUIRE_CHROMIUM=1`, so a missing browser fails them instead of skipping them.

**The client.** testament is private and not on PyPI. The console serves its current release's
wheel at `/api/v1/cli/wheel` to any client key, so no GitHub token for the private repo is needed,
and the client is always the pool's own version. The response names the wheel's sha256 in a
header, and the script refuses a file that does not match it or is not a testament wheel: an
integrity check of the download, not provenance, since one HTTPS response carries both. The trust
is HTTPS to the console, so the script refuses a `TESTAMENT_CONSOLE` that is not `https://` before
sending the key, and sends the key to curl on stdin, never in its arguments. The console defaults
to `https://testament.rodeo.illuminati.org/`; an Actions variable `TESTAMENT_CONSOLE` overrides it.

**The key** is a client key the owner mints in the testament console: People, their own page,
**+ New client key**, named `ci-3tears`. Store it as the repo's Actions secret `TESTAMENT_KEY`
(*Settings → Secrets and variables → Actions*), and revoke it there in the console when CI no
longer needs it. The pool's address is the Actions variable `TESTAMENT_COORDINATOR`. Integration,
lint, typecheck, the MCP-floor and OpenTelemetry-floor suites and the attribution check stay on
GitHub either way.

**YugabyteDB at the boundary.** The per-merge gate leaves the YugabyteDB suites out (owner ruling
2026-12-15, test speed), and no push to a pull request starts them in CI (owner ruling 2026-12-23:
a run per push holds the shared pool, and several at once hold it for hours).
They run in three places, all on the pool:

- `./scripts/check-all.sh --boundary`, run by a change's author before a pull request into `develop`
  or `main`;
- `.github/workflows/yugabyte-on-merge.yml`, on a merge into `develop` or `main` (a push to either).
  A newer merge into the same branch cancels the run still going, and contains its commit. A merge
  that changed only documentation runs neither suite (`scripts/ci-scope.sh`) and cancels nothing: it
  is decided in a job outside the suites' concurrency group, so the run of the code merge before it
  goes on. A release
  merge into `main` runs the tree `develop`'s run already ran, whole again: the suites are declared
  uncacheable;
- `.github/workflows/yugabyte-nightly.yml`, every night over `develop` and `evals/main`, one matrix
  entry a ref, each checked out by name (a schedule runs against the default branch, and runs the
  workflow file as the default branch holds it). GitHub reads a schedule only from the default branch,
  so the nightly does not run until this file reaches `develop`. A commit both suites already gave a
  verdict, on an earlier night or on its merge into `develop`, is not run again: the night reports that
  verdict, a red one as red, and names the run. A merge run that was cancelled, or that the pool gave no
  verdict, does not count, so the nightly still covers that commit. Re-running a night by hand always
  runs the suites, which is how to clear a red that was the pool's fault.

So a break on YugabyteDB is found after the merge, on the branch's own run. Before the merge only
`./scripts/check-all.sh --boundary` finds it (`test-integration.sh` also sends the suites for a change
on a database path). Neither workflow is part of `check`'s verdict, since GitHub's runners have no
YugabyteDB to stand in when the pool cannot take the run. `TESTAMENT_CI=off` keeps both off the pool,
and with nothing to fall back to they do not run.

Each workflow runs `./scripts/ci-unit-pool.sh run integration_yugabyte` and then
`run integration_yugabyte_timing` whatever the first ended: `testament run --suite <suite> --fresh
--no-cache --no-fallback`, the suite's own expression over `packages/` and `tests/`, which selects what
`test-integration.sh`'s paths do, every area of it (no `--changed-since`). Each run is the suites'
whole cost: the manifest declares them uncacheable, since their services are outside the tree. Unlike
the unit route, a run the pool gives no verdict (lost, or `runners_loaded` for the timing suite) is red,
not measured, never a pass, since nothing falls back.

### The pinned clock

On the pool the unit suite (`default`) runs under testament's pin (`[suites.default.pin]` in `.testament.toml`):
testament serves each test the wall clock and randomness, the same values every run, so a test that reads
`datetime.now`, `time.time`, `uuid4` or `os.urandom` in its own thread can still be reused from the cache. Each test's
clock starts within hours after the anchor and keeps running, so sleeps, deadlines and TTLs behave; `time.monotonic`
and the CPU clocks are untouched.

| | |
|---|---|
| pinned | the wall clock and the draws (`os.urandom`, `uuid4`, `secrets`, `random`'s module draws, an unseeded `random.Random()`) made in the test's thread, in the test or a fixture |
| live, still a cause | a read at import, a draw on another thread, a child process, a `random.Random` the test seeds itself |
| never pinned | GitHub's shards, a laptop run under `TESTAMENT=off`: plain pytest is on the real clock |

So every test passes both ways: pinned on the pool, on the real clock everywhere else. A test never asserts the
anchor's date or era. A test whose value meets a clock outside Python takes testament's marker, with why:

```python
@pytest.mark.testament_pin(clock="live", why="compares a file's mtime, which the OS stamps on the real clock")
```

- `clock="live"` or `entropy="live"`: that read stays on the real source for this test, and the why declares the test
  (listed as declined, not as a cause). Use it for a file's mtime, SQLite's `CURRENT_TIMESTAMP` or DuckDB's `now()`,
  OpenSSL checking a certificate's validity, or a child process's clock.
- `clock="frozen"`: the test's clock stands at its anchor, for a test that needs exact stamps.
- A value kept in module state across tests (a cache entry, a last-stamp guard such as the epoch clock's) can lie in a
  later test's future, since each test's clock starts again: a test that needs a fresh one makes its own.

The marker is registered in `pyproject.toml`'s `markers` and does nothing on plain pytest.

### Where the unit suite's time goes

testament records every test it runs, so it can say which area is slow, large or sparse. The
unit suite is one testament suite (`default`), divided into the areas above:

```bash
testament time --by area --project 3tears --since 7d                 # share of recorded test time per area
testament trend --by area --project 3tears                           # each area day by day: size, cost of one full run
testament time --by folder --area evals --depth 4 --project 3tears   # inside one area, file by file
testament tests slowest --project 3tears --since 7d                  # the slowest tests, mean, median and p90
testament run --json -- packages/scrape/tests/                       # report.items[]: each test's outcome and duration
testament areas check --strict --suite default                       # tests in no area, in two, and globs matching none
```

Without `--project` they cover every project on the pool. A run's summary breaks its time down by
area, and history is re-sliced by the map in your checkout, so a changed `[suites.default.areas]` needs no rerun.
`time` shares are of recorded time, so an area that runs more often weighs more. `trend`'s "cost s"
counts each test once (its inventory times its typical duration), so it is the figure for one full
run, and the one behind "evals is about four fifths": 13,904 s of 16,887 s (82%) on 2026-11-10.
The unit suite is two testament suites, `default` and `loop_timing` (the event loop's wall-clock
tests, one batch a runner: `testament run --suite loop_timing`); the areas divide both.
A test belongs in `loop_timing` when its verdict rests on this host's time: a `HostTicker`, a loop turn bound by
`turn_holds()`, a loop hold bound by `cpu_gaps_while()`, a best-of-N by `best_seconds()`, a CPU bound by `best_cpu_seconds()` on a real clock, the process tree's CPU by
`best_tree_cpu_interleaved()` on a real clock, a loop-lateness baseline by `bare_loop_lateness_beside()`, or a hand-timed
ratio or budget. A CPU clock skips the time a process waits for a core, yet the pool's oversubscribed runners stretched the CPU
of the same work 1.4-3x (2026-11-26). Each of those helpers refuses to start in a test not marked `loop_timing`
(`tests/timing_suite.py`). A hold of a few milliseconds bound by `cpu_gaps_while()` is taken through
`own_hold()` (`packages/core/tests/own_hold_support.py`), which passes if any one of three windows of the same work is
under the limit (owner ruling, 2026-12-24): the host's own time charged to one window's gap is not the code's, and a
hold the code makes is in every window. A test that times itself on a bare `time.perf_counter()` or
`time.monotonic()` is held to it by reading its source (`tests/speed_budgets.py`): unmarked, it fails when it asserts a measured time under a multiple
of another (`large < 2 * small`) or under a budget below a second. A seconds-scale hang cap (`< 2.0` on a timeout path),
a lower bound and a poll loop's deadline are left alone. Counting the work in place of timing it is right only
where the count catches every way the claim could break: a count of the calls a kernel is handed misses a
regression that does the same work in a Python loop, so a speed claim that a count would only approximate stays a
timing, marked. An integration test is split rather than marked whole, since CI's integration job runs `not
loop_timing`: the correctness assertions stay in the unmarked test and the bound moves to a marked sibling.

**The loop-stall guard calibrates per host.** Every test, in every suite, fails when one turn of its
event loop held the loop past 0.25 s of the loop thread's CPU (`threetears.core.testing.loop_stall`),
naming the function that spent it. That 0.25 s is the reference host's: monad-1, quiet. In a shared
suite (`default`, `integration`: batches beside other batches) the limit is 0.25 s x this host's
factor, and so is a test's own `@pytest.mark.loop_stall_limit(seconds=...)`; in an exclusive suite (a
test marked `loop_timing`) it is exactly 0.25 s.

| | |
|---|---|
| the probe | ~4 ms: a Python pass over a dict of rows and two Arrow kernels, on the loop thread's CPU clock, before the first test and every 30 s, between tests (`threetears.core.testing.host_factor`) |
| reference | 3.9 ms, monad-1 quiet (2026-11-26); 2.1 ms for the Python half alone, the probe of a process without pyarrow |
| factor | max(1, median of the last 3 probes, each the best of 3 takes / 3.9 ms) |
| cap | 4x: past it a turn over 1.0 s fails as "could not measure: this host spends N x the reference host's CPU...", never a pass and never a stall red |

Why: a CPU clock skips the wait for a core, but the pool's oversubscribed runners (brooks-5950x, 30
slots on 16 cores; brooks-nas, 12 on 6) still spent 1.4-3x the CPU of the quietest on the same
tests (2026-11-26), so a turn of 0.08-0.25 s of reference work passed or failed by runner. A stall
red says the limit it was held to: `the limit is 0.450 s on this host: 0.250 s x 1.80 (host factor
1.80: the probe took 7.02 ms ...)`. `tests/enforcement/test_exclusive_suites_are_loop_timing.py`
holds `.testament.toml` to it: every `exclusive = true` suite selects `loop_timing` tests, every
other suite drops them.

**The tests that read release tags have a suite of their own, `release`.** A runner's checkout has the tree and no
history; the tags a suite names under `[git] tags` reach it as refs to their trees. That tag set joins the suite's
environment key, so a new release tag would start the whole unit suite's cache over, and a laptop a release behind
would share no results with CI. So the project ships no tags, and only `[suites.release]` does
(`[suites.release.git] tags = ["v[0-9]*"]`). Its tests are the ones marked `release_tags`: the API-growth gate, the
public-API ledger, the evals surface's records and judge pins, all read at a release's tree. Every other suite
deselects the mark. `test.sh` runs the release suite after the unit suite wherever the run's selection holds a marked
file (a package's, named files, or a whole run, cut to an `--area`'s files), and
`./scripts/test.sh --suite release` runs it alone; CI's pool run folds it into the unit verdict (below). A test that
reads a tag of this checkout, through `public_surface.py`'s git reads or `threetears.enforcement.release`'s
`release_tags` with this checkout's root, carries `@pytest.mark.release_tags`, and the suite's `default_selection` lists
its file: `tests/enforcement/test_release_tag_readers_are_marked.py` fails until both hold. Off the pool, a local run
reads this checkout's own tags, so `git fetch --tags` first.

`platform` names its packages one by one rather than ending in a catch-all `packages/**`: a
catch-all overlaps every area above it, and `areas check --strict` reports each overlap. A new
package therefore needs its glob in `[suites.default.areas]` and the same in `[suites.loop_timing.areas]`;
`tests/enforcement/test_testament_areas_cover_the_tree.py`
fails until it has one. `areas check` reads the tests recorded in the last 14 days, branches
included, so a package removed recently can show as unassigned until it ages out (`--since 3d`).

**Totals recorded before 2026-11-09 can be wrong under freezegun.** A test that froze time
recorded the frozen clock as its duration (one test showed 1.78e9 s, and `packages/core` read as
88.9% of the suite). testament now times with a monotonic clock (brookstalley/testament#553); if a
folder reads as billions of seconds, narrow the window with `--since` or read the median.

Two things break under a parallel run that a serial one hides. A fixed `asyncio.sleep` that
waits for background work loses the race on a loaded machine: wait for the event itself. And a
`conftest.py` fixture named like the root one replaces it rather than adding to it, which drops
the root's per-test reset of process-wide state.

## Statistical simulations

A statistical claim (a comparison continued to five reads separates at most α; an interval covers what it states; an
engine comparison its operator interrupts does not lean) needs tens of thousands of simulated newcomers to bound. They
are not run on every build. Instead:

- **Fast guards** run in the unit suite, each in seconds, and fail for a wrong formula: the bet's reading of every
  sequence of up to twelve pass/fail signs, enumerated and pinned, with the exact single-read error rate it gives;
  golden p values, e-values and intervals for fixed samples, through the statistics functions and through `Eval.run`'s
  primary; the first shard of each claim, restated, pinned at the count the product gave it; the engine's exact
  uninterrupted rates; and smoke runs holding a few newcomers, through the product, read for read to the restatement
  (`packages/evals/tests/test_stats_guards.py`, `test_small_n_read.py`, `test_rereadable_bet.py`,
  `test_engine_take_up_null.py`).
- **Certified claims** are counted by the certification and written to
  `packages/evals/tests/fixtures/stats_certificate.json`: each claim, its count, its Clopper-Pearson 95% bounds and
  its seeds, and the digest of every file that decides them. That digest is no list anyone keeps: it is the import
  closure of the certification's entry points (`stats_certificate.closure()`), every repository file they import, at
  module level, inside a function, under `TYPE_CHECKING` or by name for a lazy export, computed from the code at
  certify time; `test_stats_certificate.py` also runs a few simulations in a fresh interpreter and
  checks every repository file they load is in it. Most claims are counted on the reading restated over the bet alone
  (`null_newcomers.py`: the package's own statistics functions over the same seeded answers, no `Eval.run`), which
  the `restated-as-product` claims hold read for read to several hundred newcomers through `Eval.run`. The claims
  that depend on time (which cells an interrupt finds in flight) run through the product: a drained stop draws
  nothing afresh, so each drained engine comparison is held exactly to the uninterrupted reading of its first draws
  and each drained quick-path watcher to the bet over its whole committed path, whose rate the `horizon` claims
  bound; a stop that cuts is counted. Every one runs at the simulation's full size (engine 800 or 500 a cell,
  watchers 300 or 1,000). The trade against the simulations they replace: each comparison is held to equality, not
  to a rate that cannot reject, so one drain race in a checked comparison fails the claim; and as many comparisons
  run as before, so a race once in a thousand would be seen with chance 26% at 300 newcomers, 63% at 1,000, and
  above 99.9% over the engine's 7,800 drained comparisons together. Each end of the primary's interval is certified
  on 4,000 newcomers: a count passes at most 172 misses, so an end that missed 6% of the time (one point past the 5%
  it states) would pass with chance about one in a million.
- **`test_stats_certificate.py`**, in the unit suite, fails when a file that computes a reading or states a claim
  (`stats_certificate.DECIDES`: the statistics, what a family is made of, and the simulations themselves) has changed
  since the certificate was written, naming the files, each stale claim and the command; and fails on any claim whose
  count does not clear its target. A change anywhere else in the closure needs no certification of its own. Every
  package module a deciding file imports is in `DECIDES` or has its reason to be held at a tag in that test, so a
  module split out of one, or newly imported by one, has to be placed.
- **A tag is held to the whole closure.** `scripts/check-stats-certificate.py <commit>` refuses a commit where any file
  the certification imported is not the one it counted, or a claim does not hold. The release workflow runs it on the
  commit it publishes, and the pre-push hook (`./scripts/install-hooks.sh`, once per clone) on every commit a tag is
  pushed for, a consumer's pin among them; a tag under `archive/` is not checked. **So certify once before tagging**,
  on the code being tagged, whatever changed. A runner or engine change that skewed a comparison is found there (owner
  ruling, 2026-12-01: the closure is some 500 files, and most of what made it stale could move no count).

**Re-certify** from the repository's root when that test says the certificate is stale, and before every tag, and commit the certificate it
writes:

```bash
uv run python packages/evals/scripts/certify_stats.py
```

Every shard runs on the testament pool, in one request of the `simulation` suite: the restated shards (pure
arithmetic over seeded answers) and the product shards (through `Eval.run` or the engine's operator path) alike, each
an xdist group of its own so the pool spreads them. Nothing runs on this machine but the request, so the certification
does not load it. Each shard records the counts its claims read as metrics named by the run's key, which the command
reads back, asking again for up to ten minutes while the pool's metrics catch up with a request that has passed, and
naming any shard still missing a count at that limit. A shard that fails fails the command. It exits 1 if a claim
fails its target, and the certificate it wrote then fails `test_stats_certificate.py` too: a claim that fails is
reported with its evidence, never re-run until it passes. With the pool down, `--local` runs every shard here, each in a
process of its own (an hour or more, and it loads this machine).

The command never hangs silently. It prints, flushed as it goes: a start line with its pid; the pool request's id once
testament accepts it; where the request stands every minute (its state, and how many shards are done, passed and
failed); each round of the metrics read-back; and each phase's start and end. A `testament run` past an hour, a
`testament metrics` past two minutes, or under `--local` a shard past 25 minutes, is stopped and fails the run, naming
which and how long it ran. A request the coordinator lists counts as alive, queued or running, up to the run's one-hour
limit, which stops a queued request too. The run stalls when the coordinator stops answering for ten minutes
(`--stall-minutes`), when the request is gone from the coordinator with no verdict for as long, when the request has
batches running and none finishes for thirty minutes, or, before the request is accepted, under `--local` and while its
modules load, when nothing moves for ten minutes. A stall writes every thread's stack to its log, names the phase
(`loading`, `pool request`, `metrics read-back` or `local shards`) and which of those it was (the coordinator's own
error, when it stopped answering), stops its subprocesses, removes its key file and exits 3. A signal (`timeout`'s
SIGTERM, a hang-up) stops it with its last line written and its key file removed. A key file left by a killed run is
replaced at the next run's start, and said so.

**On a stall**, before stopping the run, take its stacks and attach them to the report: `kill -USR1 <pid>` (the pid is
on its first line, and the signal is caught from then on) writes every thread's stack into its log, and `py-spy dump --pid <pid>` shows the same from
outside; under `--local`, also `py-spy dump --pid <worker>` on each worker (`pgrep -f 'certify_stats.py --shard'`).
Then look at the pool's side: `testament status` shows whether its request reached the coordinator.

A claim added to the certification is a `Claim` and its shards in `stats_certificate.py`, with a fast guard beside it
that fails for a wrong formula.

## testament's instructions for agents

testament publishes a block of instructions for coding agents (`testament guide agent-block`). It lives here rather
than in `CLAUDE.md`, which every session loads (owner ruling, 2026-12-13). This repo adds three things to it:

- Run tests through `./scripts/test.sh` and `./scripts/test-integration.sh`, never `testament run` or `pytest`
  directly. The scripts make the `testament run` call, with this repo's suites, areas and checks; the block below says
  how to read what that call returns.
- When `test.sh` exits 2 with "testament gave no verdict", stop and tell the person (see "When the pool is down"
  above). Never get past it with `TESTAMENT=off` on a package or the whole suite.
- testament looks for this block only in `AGENTS.md` and `CLAUDE.md`, so its `agent_block` advice prints on every run
  here. Expect it. When the advice reports a newer version, replace the copy below with what
  `testament guide agent-block` prints, keeping these additions.

### Running tests (testament's block, v9)

Run tests with `testament run`, not the test tool directly. It sends this worktree (uncommitted
and untracked files included; ignored files such as `.env` never leave the machine) to
testament's runners and streams the results back. If no coordinator answers, it runs the same
tests here under this machine's test-slot cap and says so.

If `testament` isn't installed: `uv tool install --python 3.14
git+ssh://git@github.com/brookstalley/testament@main` (or `git+https://…`), then
`testament guide client`. Until it is, run the repo's own test command as before. To set testament up here,
ask the person for their pool's console address and follow `<console>/public/docs/start`
(a pool too old to serve that page has `<console>/public/docs/client` instead).

```bash
testament run --json -- <test file or directory>   # paths in the tree; an option is --opt=value
testament run --json                                     # the project's default suite
```

Read the JSON on stdout:

- `exit_code`: 0 all passed; 1 tests failed (a real red: fix it); 5 nothing collected
  (an existing selection; a path that does not exist is 2, `path_not_found`);
  75 the pool could not give a verdict and no test failed (a later run may); 2 anything else:
  a refusal or usage error, or a test that failed before the pool cut the run short. Read
  `verdict` first: when it is `unavailable` and `error.retryable` is true, run again; a
  `failed` verdict is a result and never retryable, so fix it rather than rerun it away.
  130 is an interrupt (no verdict). These codes are frozen: none changes meaning, a new one
  is announced a release ahead, and any other code is a failure (never fall back on it).
- `verdict`: `passed`, `failed` or `unavailable`, with `verdict_reason` (`passed`, `passed_flaky`,
  `tests_failed`, `session_failed`, `no_tests` or the `error.code`). A failed or errored test makes it `failed` whatever ended the
  run; `unavailable` (exit 75) is only the pool's own trouble, never a refusal.
  Key a script on `verdict` (and `error.retryable`) rather than `exit_code`: `verdict` carries
  the reason, and 0.46 moved "the pool could not decide" from 2 to 75 before the codes froze.
- `report.items[]`: one per test, with `outcome` (`passed`, `failed`, `error`, `skipped`,
  or `not_run`), `message` (the test tool's failure text for a failed or errored test, or why a
  skipped test skipped) and `runner`.
- `report.session_failures`: present when a pytest session (a pool batch, or the one run
  here) exited non-zero after every test it ran reported, with no failing test to explain
  it (a conftest or plugin failing the session, a coverage threshold, an INTERNALERROR): the
  run is red (exit 1, `session_failed`) though its tests passed. Each entry has `runner`,
  `exit_code`, `kind`, `tests` and `message`, whose end is the session's output; fix what it
  names. A whole-session threshold fails on the pool, where each batch is a session.
  `report.sessions_unjudged`, in the same shape, lists sessions nothing judged (killed by a
  signal after they ended cleanly, an OOM or a kill at exit; or their exit unseen): with no
  test or session failed, that is `session_unjudged`, exit 75, verdict `unavailable`,
  retryable.
- `report.missing`: tests that were requested but never reported. A non-empty list is never a
  pass: `population_mismatch`, exit 2, verdict `failed` (a test of the project's own that hung past `batch_timeout_s` ends this way too, so it never falls back). When every missing test is also in `report.given_up`
  (the pool gave it up after the batches holding it were lost or crashed three times: runners
  dropped, or the test tool died), the code is `batches_lost` instead, and it is retryable unless a
  test failed.
- `report.cut_batches`: present when a bound ended a pool batch, one entry each, with its
  `runner`, `why`, `limit_s` and the run's `tests` it cut. `why` is `stalled` when the batch
  went silent far past its history (max(the pool's floor, 5 minutes by default, and 3x its
  usual time)). In a pytest batch the silent test errors with `stalled: no result for N s in
  <phase> (bound B s)` and the stack of its stuck thread (where it hung; fix the hang), and the
  rest of its batch runs again elsewhere; in a swift or `files` batch every test it hadn't reported
  errors `stalled`, and none runs again. `why` is `timed_out` when the batch reached the
  suite's `batch_timeout_s` (a test with no history yet has no shorter bound): its unreported
  tests are `missing`.
- `report.counts`: how many tests ended each way, over the whole run.
- `report.stopped`: present when `-x` or `--maxfail N` stopped the run on the pool after N
  failures (`limit`, `failures`, `not_run`; counted per suite). The tests it never started
  are `not_run`, never `missing`, and the run is a red: exit 1, verdict `failed`.
- `report.last_failed`: present when `--lf` or `--ff` ran on the pool, from the failures
  this machine recorded for this worktree's last runs (`recorded`, `matched` of `collected`,
  and what `ran`: `failed`, `failed_first`, `all` or `none`), as pytest would choose.
- `fallback`: present when the tests ran on this machine instead of the runners;
  `fallback.reason` says why.
- `setup`: present when testament isn't fully set up for this repo or machine. The tests
  still ran; tell the person, and point them to the `guide` command it names.
- `report.advice[]`: what the run advises, none of it a test result. Kind `cache` (also
  `report.cache.advice`): what keeps the most tests from ever being reused, each cause with
  its `share` of the run and a one-line `fix`. Kind `slow_test`: one test that delayed the
  run, with its `delay_s`; split or parametrize it, or make it cheaper. Kind `slow_batch`:
  the batch that ended the run late, with its `cause` (`group`, `slow_test`, `pool` or none);
  for a group, give its tests finer group keys. Kind `upgrade`: the pool runs a newer
  testament than this machine (`coordinator_version`, `client_version`); run its `command`,
  which replaces only the testament tool, and the next run uses it. Kind `areas`:
  more than 5,000 of a suite's tests ran in no area (`tests`, `declared`); declare areas
  (`testament guide project`, "Areas within a suite") when that is your task, or tell
  the person. Kind `agent_block`: this repo's copy of these instructions is older than the
  client's (`files`, `block_version`, `current_version`); replace it with what
  `testament guide agent-block` prints, keeping the repo's own additions, when that is
  your task, or tell the person. Kind `retry_flaky`: which of a run's failures have flipped
  before (`tests`, `suite`), on a run that asked for no retry, and that `--retry-failed`
  would retry them once on another runner; it is `info`, and acting on it is the person's
  call. Kind `process_dependent`: one of the run's tests contradicted the cache recently (a
  pass, then a failure on the same inputs) while running with fewer of its own file's
  tests than the pass did (`test`, `prior`, `run`, `says`, `hint`): its result likely
  depends on what ran earlier in its process; fix the test (run `pytest <id>` alone and
  look for module-level state, mocks bound at import, fixtures relying on an earlier
  import) when that is your task, or tell the person. Kind `setup_unstable`: a file the
  suite's `[setup] outputs` names that runs of this tree built two ways on one platform
  (`path`, `platform`, `digests`): no result that read it is served from the cache there;
  make the step that builds it reproducible (a fixed build directory, no timestamps or build
  ids, one toolchain on every runner) when that is your task, or tell the person. Kind
  `cache_contradicted` (always important): a pass the cache held failed in this run; tell the
  person, and run its `command` to investigate when that is your task. Every entry has an `id`
  (its kind and eight hex digits, stable while what it names is unchanged), a `severity` and
  a one-line `headline`; entries are ordered `cache_contradicted`, then `upgrade`, then the
  other important ones by delay, then `info` (cache, slow tests, slow batch, retry flaky, process dependent, setup
  unstable). `important` is every `upgrade`, every `areas` and every `agent_block`, a
  `slow_test` that delayed the run over 30 s, a `slow_batch` that did, from a group, and the `cache`
  advice when at least a quarter of a full run's tests are uncacheable and not declined; a batch slow from a slow test is `info` (its test's entry carries it), and one slow from the
  pool is no advice at all, only a figure (the pool's operator hears of it). Important entries are the last lines of the run's output (stderr
  under `--json`), at most three, as `testament ADVICE [<id>]: <headline>`, then `testament
  ADVICE: <n> more in report.advice`; they print on every run while they hold, because a
  wrapper's log tail is often all that gets read. When you see one, run the upgrade, or fix
  the test, group or cache cause or refresh the block it names when that is your task, or
  tell the person. The rest (`info`,
  smaller cache causes included) appears about once a day per project, and again at once when it
  names something new; `report.advice_state` is `throttled` on the runs in between. When it's
  non-empty, tell the person, and act on it only when that is your task, except `upgrade`,
  which you run. `--advice always` (or `TESTAMENT_ADVICE=always`) shows every entry on every
  run while you work through fixes, and `never` hides all of it. The same text goes to stderr
  for whoever watches. An entry's `docs` links the guide section that fixes it;
  `testament guide optimize` prints the whole guide to fast, cacheable tests.
- `report.durations`: every run, the shape of its test time (mean, stdev, median, p90,
  p99, max, the five longest and their share) for its tests, files and groups, and how
  parallel it ran. `report.slow_tests` and `report.slow_batches` are the figures behind the
  slow-test and slow-batch advice, on every run and never throttled: how much later the run
  ended because of each (`delay_s`), at most five tests and one batch. `report.long_poles`
  is the older long-pole figure, kept for older clients.

Progress (request accepted, tests collected, each failure) arrives on stderr as the run
goes; stdout is the envelope alone. A run that ends `upgrade_required` with a message
naming an install command comes from a testament too old to have `upgrade` advice,
which the pool no longer serves: run that command, then run again (one that names
none means the coordinator is the older side: tell the person). Keep one envelope per run, in a file of its own in a temp
directory that you age out, so a failure can be re-read without running again. Give each run
a fresh file name (`mktemp`): agents running at once on one machine, or sharing one scratch
directory, otherwise overwrite each other's envelopes, and the one read back is another run's.
Before acting on an envelope read from a file, check it is your run's: its `request_id`
holds the ids your run named on stderr (`request <id> accepted`, one per suite the pool ran;
several are joined with commas). A run that fell back to this machine names none. When you
need only the verdict and the tests that didn't pass, run `testament run --json=summary`:
the same envelope, but `report.items` lists only the tests that failed, errored, skipped or
never reported, each with its `outcome` and `message` (a skip is not a failure: read
`outcome`; `report.detail` is `"summary"`); `report.counts`, `report.missing` and
`error.ran` still describe the whole run.

A test that fails and then passes when you run it again may be flaky, not fixed. Before
deciding, `testament history '<test id>' --json` shows its past runs here and on the
pool, newest first, each with its outcome, runner, commit and failure text, and how often
it flipped on one tree. `testament report --json` ranks the project's slowest and flakiest
tests and those failing only on some runners.

A run with `--retry-failed` (or `[retry] failed = 1` in the manifest) retries each failed
test once, alone, on another runner when one can take it. A test that passed only on its
retry carries `flaky` (its first outcome, runner and failure text), is listed in
`report.flaky`, and makes `verdict_reason` `passed_flaky`; the run passed (exit 0). A flaky
test isn't yours to fix and testament tracks it (`testament history`, `testament report`):
tell the person, and don't rerun the run to clear it. A test that failed on both attempts
carries `retried` and is a real red. `report.retry` says what was retried, or why nothing
was (`skipped.reason`, for example `too_many` failures, a `missing` test, a `stopped` run, a
non-pytest or exclusive suite, an older coordinator, or a run that ran here).

`testament status` shows the runners and what's queued.

This is testament agent block v9. When a newer testament changes it, `testament run`
says so on every run, and `testament guide agent-block` prints the current one.

## The integration suite

`./scripts/test-integration.sh` runs the integration tests, and `check-all.sh` runs it where the pool is
reachable (elsewhere it fails, saying the suite did not run). `test.sh`
excludes them with `-m "not integration"`. They run on the testament pool: the paths in
`.testament.toml`'s `[suites.integration]`, against Postgres, NATS and S3 started as child processes
in the pool's container (`threetears.core.testing.services`, under `THREETEARS_TEST_SERVICES=process`;
`THREETEARS_REQUIRE_SERVICES=1` makes a missing service fail rather than skip). Nothing runs on the
laptop; `--dry-run` prints the commands.

**No integration result is reused.** Every suite that starts the services (`integration`, `integration_yugabyte`)
declares `uncacheable` whole in `.testament.toml`, as the timing suites do: a child process is opaque to testament's
recorder, so not one of its results could be cached, and its cause list would only point at what will never change.
`tests/enforcement/test_service_suites_decline_caching.py` holds it, and fails if `default` or `release` ever declines
whole.

Its speed tests (a speed ratio or a loop turn against a real database, marked `loop_timing`) run apart, in
`[suites.integration_timing]`: the same paths, after the rest of the suite, each batch alone on a runner labelled
`exclusive` under testament's load ceiling, as the unit suite's `loop_timing` tests do. Beside the suite's other
batches they failed on numbers they hold alone (2026-11-16: the visible-customer set 3.0x its statement on brooks-nas,
1.41-1.99x alone). With no quiet runner the timing suite ends with no verdict (exit 2), never a pass. An integration
test that starts the host's idle loop unmarked fails at once (`tests/timing_suite.py`); mark every speed test
`loop_timing`, whether or not it does. A speed test only YugabyteDB is held to is also `yugabyte_only` (below), so
the pool's Postgres deselects it.

`./scripts/test-integration.sh --here` runs the rest on this machine: the tests marked `docker` (the
scrape sidecar pipe, SearXNG scoring, the nats lame-duck handover in Docker) and `secrets` (Redshift,
the live Claude CLI batch, Tavily). Run it when a change touches scrape, search, the nats lame-duck
handover or a credentialed package; without the credential a `secrets` test skips, naming it.
`tests/enforcement/test_integration_suite_selection.py` holds the two lists to every integration test.

**CI runs only part of the suite:** its `integration` job covers core, nats, epoch, scheduled-jobs
and agent/acl against Postgres and NATS service containers.

The evals render tests are not here. They need headless Chromium, not Docker, so they carry the
`browser` marker and run in the unit suite: on the testament pool (CI and the release) and on
`ci.yml`'s GitHub evals shards when CI falls back to them (above).
A local run without Chromium skips them; `-m "not browser"` leaves them out.

**Run them before any PR** (`check-all.sh` does, where the pool is reachable). Cross-pod behaviour lives entirely there.
`project-state.yaml` lists this as the third declared test command, so recorded evidence that omits
it covers two suites out of three.

### On YugabyteDB

The platform runs on YugabyteDB, and 3tears supports PostgreSQL and YugabyteDB equally, so the suite and its speed
tests run again on YugabyteDB, beside the PostgreSQL ones and over the same paths: `[suites.integration_yugabyte]` and
`[suites.integration_yugabyte_timing]` (exclusive, as above).

They cost about three times the whole unit suite a run, so `test-integration.sh` sends them only when they can find
something the PostgreSQL run cannot: when the branch's changes reach the database (SQL, a migration, a backend or DDL
module, the database test harness, an integration test or a test helper one imports, or `uv.lock` moving a database
package: asyncpg, SQLAlchemy, pgvector or testcontainers; `scripts/gate_scope.py` holds the list and reads the branch
against the nearest of `origin/develop`, `origin/evals/main` and `origin/main`), when asked (`--yugabyte`), and at the
boundary (`check-all.sh --boundary`, before a PR into develop or main). It says which, and why, on every run. SQL
composed inside a package's collection or store modules outside those paths is not seen; the boundary and CI's YugabyteDB
runs (on a merge into develop or main, and nightly) take it. They set `THREETEARS_TEST_ENGINE=yugabyte`, and each test
process's `db_container` is then a one-node YugabyteDB cluster of its own, started as child processes by
`threetears.core.testing.services.running_yugabyte`:

| | |
|---|---|
| release | 2026.1.0.0-b118, the one production runs: `_YB_VERSION`, and `docker/testament.Dockerfile` copies its install tree from `yugabytedb/yugabyte` pinned by digest |
| servers | `yb-master` and `yb-tserver`, with the settings `yugabyted` gave the local cluster every earlier proof ran on (one tablet per table, read committed, `yb_enable_cbo=on`, packed rows); the tablet server holds 20% of its memory for tablets' overheads (`tablet_overhead_size_percentage`), a ceiling of 584 tablet replicas where its recommended 10% gave 292, which the root integration suite's one migrated schema passed |
| address | a loopback address of the cluster's own (`127.x.y.z`, YugabyteDB's usual ports on it), so the batches in one container never share a port |
| URL | `postgresql://yugabyte:yugabyte@<address>:5433/test`: YSQL authentication on, as in production |
| start | about 7 s alone; a batch's tests then share the cluster, as they share a Postgres |
| per runner | at most 4 batches at once (`max_batches_per_runner`): each cluster is about 0.7 GB resident, capped at 3 GB |
| batches | the tests that take a package's migrated schema (`applied_schema`) carry an `xdist_group`, at most four a test directory, and the suite runs under `--dist loadgroup`, so a group shares one batch and one migration (`tests/require_services.py`). A test that migrates a schema of its own carries none |

A run on YugabyteDB proves the database, so `tests/require_services.py` leaves out what a second engine cannot change:
the integration tests that never reach `db_container` (directly or through a fixture over it), and those marked
`postgres_only` (what PostgreSQL alone does: its major, its `pg_dump`). It keeps the `yugabyte_only` ones, which the
PostgreSQL run leaves out. The cluster's tcmalloc runs without per-CPU caches (they corrupt its heap on some arm64
kernels, yugabyte-db #33458); a start whose servers run them fails.

`test-integration.sh` sends its suites to the pool at once and prints each one's output whole when it ends. It exits
with the first red of the suites in their order (integration, its timing suite, then the YugabyteDB pair); a red
outranks another suite's no verdict (2), and with no red a 2 is the run's. A run of one suite: `./scripts/test.sh --suite integration_yugabyte <paths>`.

Off the pool, a run naming YugabyteDB names its server: `THREETEARS_TEST_ENGINE=yugabyte
THREETEARS_TEST_POSTGRES_URL=postgresql://yugabyte@127.0.0.1:5433/<database>` against a local `yugabyted`.

### The areas a change reaches

The four integration suites talk to live services, so testament's cache never serves them; what narrows them is a
declared area. Each suite has one area per package the integration suite selects, plus `tests/integration`, written
into `.testament.toml` by `python3 scripts/integration_areas.py` and never by hand
(`tests/enforcement/test_integration_areas_match_the_graph.py` fails, naming the command, when the file and the
package graph disagree).

A whole run of `test-integration.sh` on the pool sends each suite `--changed-since` the nearest long-lived branch (the
one `scripts/gate_scope.py` reads the YugabyteDB answer against), and testament runs an area when the branch's changes,
committed or not, touch:

- its package, or a package it loads: its `pyproject.toml` dependencies and extras, transitively; every package
  registering a `threetears.collections` entry point, which `load_declared_collections()` imports at runtime; and what
  its integration tests import. Those entry points reach most of the tree, so a change to core, agent/memory or any
  package they load runs every area;
- anything no area claims and `[selection] ignore` does not list: `conftest.py`, `tests/pg_template.py`,
  `tests/require_services.py`, `uv.lock`, `pyproject.toml`, `.testament.toml`, the scripts, a new package. Those run
  every area.

`ignore` lists what no area can load: the docs, `*.md`, the governance records (`.prawduct/`, `.claude/`), and the
packages outside every area's inputs (evals, enforcement). A change touching only those runs nothing, and the gate
passes, saying "no integration area reaches this change". Every area runs with `--all`, at the boundary
(`check-all.sh --boundary`), when no long-lived branch can be read, and in CI (`ci-unit-pool.sh` sends no
`--changed-since`); a package or named paths run as named. `testament time --suite integration --by area` reports by
these areas, and `--depth 1` rolls the agent family up as `agent`.

### A skip is not a pass

A run that exits 0 with tests skipped reads exactly like one that ran them all. On the pool the
suite fails a skip at runtime (`THREETEARS_REQUIRE_SERVICES=1`, `tests/require_services.py`); its two
accepted skips are the measurements run by hand, each carrying a written `@pytest.mark.skip`: the datasources
microbenchmark and the reused note slot (`THREETEARS_MEASURE_REUSED_SLOT=1` runs it). A test that proves what
YugabyteDB alone does (a plan, a budget) is marked `yugabyte_only`, and a run that does not name YugabyteDB
(`THREETEARS_TEST_ENGINE=yugabyte`) deselects it rather than skipping it. For
`--here`, and any run taken off the pool, run with `-rs` and account for every skip.

This is not hypothetical: `test_a_real_display_is_driven_through_the_pipe` was unpassable on
every machine for three weeks after the 2026-08-18 change that defaulted the sidecar's
`THREETEARS_SCRAPE_SIDECAR_BIND_HOST` to loopback (correct for the shipping Kubernetes shape, wrong for a testcontainer with
its own network namespace). Nobody saw it, because the test skips when the sidecar image is absent
and CI never runs the suite at all -- the skip that hid the breakage was also the reason nobody
noticed. It surfaced only when a release stopped to ask why 35 tests were skipping.

### Build the sidecar image first

Before `--here`, or the sidecar pipe test skips:

```bash
docker buildx bake --file docker-bake.hcl nodriver-sidecar \
  --set nodriver-sidecar.platform=linux/$(docker version --format '{{.Server.Arch}}') --load
```

The bake target is multi-platform and the local `docker` driver refuses that ("Multi-platform
build is not supported for the docker driver"), hence `--set ... platform` and `--load`. A bare
`docker buildx bake nodriver-sidecar` exits non-zero having built nothing -- and piping it through
`tee` masks that exit code, which is how it looked like it had worked.

**Build for the Docker host's own architecture**, which is what the `docker version`
substitution picks (`arm64` on Apple silicon, `amd64` on an Intel box). A `linux/amd64` image on
an arm64 host builds and loads, then runs under emulation and never becomes healthy, so its
integration tests fail rather than skip. A native build passes.

### Legitimate skips on a dev box

In `--here`, the `secrets` tests without their credential: the Redshift live tests
(`OTS_REDSHIFT_PASSWORD`), the live Claude CLI batch (below) and Tavily (`TAVILY_API_KEY`); the
sidecar pipe without its image; and on the pool, the two measurements run by hand. A run of
the suite taken off the pool (`TESTAMENT=off`) also skips the backup suites without
`pg_dump`/`pg_restore`/`psql` on PATH; any major from 16 up works there, since the test server
follows the client's major. On the pool the image carries 16, and a missing tool fails. Anything else is a test turned off by accident. When reporting
results, state the pass count AND the remaining skips with their reasons -- "integration green"
on its own is not a report.

## The live Claude CLI batch

`./scripts/test-live-claude-cli.sh` makes real calls through the real Claude CLI on a
subscription: the files in `packages/models/tests/live/` the script names, each of which says in its
own docstring what only a real CLI shows. A change to `providers/claude_cli.py` or `claude_cli_pool.py` is covered by it.
`test.sh` collects these tests and skips them:
it needs a subscription token (`CLAUDE_CODE_OAUTH_TOKEN`, from `claude setup-token`) and spends
real usage, so it is opt-in (`THREETEARS_LIVE_CLAUDE_CLI=1`, which the script sets). Every other
test of the subscription route fakes the CLI's messages and can only replay shapes somebody
already saw; this is the one that shows what a real model does. The release runs it before
tagging anything that touches `packages/models`, and pastes the line the script records into
the release PR (`docs/releasing.md`, "Cutting a release").

## The hot-path oracle's goldens

`packages/evals/tests/test_hot_path_oracle.py` reads five campaigns the way a host reads them and
compares every bundle, fingerprint and report body with its golden in
`packages/evals/tests/fixtures/hot_path_oracle/<campaign>.json`. Its module docstring says what each
golden holds.

**Goldens move only when a change to a page is intended** (owner ruling, 2026-11-06):

1. Regenerate with `THREETEARS_EVALS_HOT_PATH_ORACLE_REGEN=1`, locally and on one process:
   `TESTAMENT=off TESTAMENT_OFF_REASON="regenerating the hot-path goldens" THREETEARS_EVALS_HOT_PATH_ORACLE_REGEN=1
   ./scripts/test.sh evals -k hot_path_oracle`. Each
   regenerating test fails, naming the entries it moved with their sizes before and after.
2. Review the golden diff line by line (`git diff packages/evals/tests/fixtures/hot_path_oracle`).
3. State the reason in the commit and in the chunk report.
4. Never regenerate to make a red go away. A red means a change moved what a host reads.

A campaign with a platform override (its pool slots and the dev container's differ) has its pool slots
written from the pool run's own red: copy each slot's `OBSERVED` record into the golden, and only when
its byte count matches the local regeneration of the same entry.

A release bump moves no golden. The version of 3tears-evals that read a page is the build, not
the page's content. The oracle puts one fixed version in its place, in the bundle's
`package_version` and in the code-only page's methods table, before it compares.

## Test fakes

A test fake is any class named `Fake<Name>` or `_Fake<Name>` under a `tests/` directory. Every one
declares what production protocol it stands in for. Three routes, in order of preference:

1. **Subclass it.** `class _FakeKv(KvBucketLike):`. The walker accepts any non-`object` base and
   checks nothing further, on the theory that a type checker covers it. `./scripts/typecheck.sh`
   checks the test trees too, so mypy holds a subclassed fake to its base's signatures. Reach
   for route 2 when you want the surface actually compared against a protocol you do not
   subclass.
2. **`# parity-with: <fully.qualified.name>`** on the line above the class. The walker imports
   the target and compares method surfaces. This is the only route that verifies anything.
3. **`# parity-exempt: <rationale>`** on the line above the class, for a hand-rolled subset stub
   with no single production protocol to name. The rationale must be at least 30 characters and
   must not be a blanket phrase like "tests need this" or "temporary". **Keep it on one line,
   however long.** The walker reads the first non-blank line above the class and stops, so a
   wrapped rationale exempts nothing.

Workspace tests centralise their asyncpg and workspace-entity shells under
`packages/agent/workspace/tests/helpers/`, so per-test inline fakes need only a one-line
subclass declaration.

**Exempt in place, not in `tests/enforcement/_fake_parity_exemptions.txt`.** That file still
parses and is deliberately empty. Its entries are keyed `path:LINE:symbol`, so one added import
shifts every fake below it and the gate fails with `no_declaration` for a fake nobody touched. A
marker on the class moves with the class.

`tests/enforcement/test_fake_protocol_parity.py` enforces this. It is a thin shell over the
canonical walker in `packages/enforcement/src/threetears/enforcement/fake_parity/`.
`THREETEARS_FAKE_PARITY_ENFORCEMENT_MODE` defaults to `strict`. It catches the drift class where production
protocols evolve while test fakes rot silently, until some downstream test happens to call the
missing method.
