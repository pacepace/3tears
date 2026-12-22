---
schema: 1
type: chore
scope: test-speed
date: 2026-12-15
title: A shorter gate with fewer unrelated reds
closes: [pacepace/3tears#1548]
---
The local gate and CI spend their time on what a change reaches, and fail less often on what it does not (plan
`.prawduct/artifacts/build-plan-test-speed.md`, owner rulings of 2026-12-15).

### Chunk 01: the local gate runs YugabyteDB only when needed, and runs its steps at once
`check-all.sh` runs the YugabyteDB suites only when a change reaches a database path, or with `--boundary`, and says
so in one line otherwise. Lint, typecheck and the pool suites run side by side, each suite's output printed whole and
the exit rules unchanged.

### Chunk 02: CI runs lint and timing beside the unit suite, and YugabyteDB at the boundary
Lint, typecheck and the dependency-floor suites run in a job of their own, `loop_timing` beside the unit suite, and
`yugabyte-nightly.yml` runs YugabyteDB on the pool nightly and on pull requests into `develop` and `main`. `check`
stays the one required status.

### Chunk 03: retry once, recorded as a flake, and the flaky cost test fixed at its cause
The unit suite retries a failed test once on another runner. One that passes there is reported as flaky, by the run, by
a CI warning and in testament's history, so it is counted and gets fixed; one that fails twice is a red. `packages/iam`'s
cost test held a 25 µs limit that a shared runner missed with nothing wrong; it now compares the cost of an operation at
50,000 live keys with the cost at 1,000, in CPU time in one process. The held-cap flake's fix belongs to the evals line,
where its test lives.

### Chunk 04: CI's integration job green on a clean tree, and the release-records step
A release's records reach develop as soon as it is tagged (`docs/releasing.md`).

### Chunk 07: the integration suites run only the areas a change reaches
The integration suites run the testament areas a change's files reach, helpers and alias imports included.

### Chunk 08: each unit test's footprint is what it reaches
Lazy packages no longer define `__dir__`, so freezegun's start no longer imports every lazily served name under a fake
clock, and no lazy-name resolution runs ahead of a freeze.

### Chunk 09: the evals schema, kernel and host roots are lazy (#1567)
One name imported from `threetears.evals.schema`, `threetears.evals.kernel` or `threetears.evals.kernel.host` loads only
the modules that name needs: `ApparatusError` loads 4 evals modules where it loaded 89, `current_cell_identity` 3 where
it loaded 27. Hosts that import a small name gain, in import time and in what their test cache keys on. The package's
own tests gain little, since nine in ten need `schema/models.py`.

### Also
The loop-stall guard counts no time a turn spends in a module's first import; the dict-state walk asks each module and
function once (#1545); a subscription chat model's class is built once a process (#1548); the test scripts share one
route rule (`scripts/_route.sh`) and guard every array expansion for bash 3.2. Chunks 05 and 06 are a later scope.

## Consumer note
`dir()` on a lazy package (`threetears.core` and its `backends`, `collections`, `security` and `utils`,
`threetears.nats`, `threetears.mcp`, `threetears.evals`, and `threetears.agent`'s `identity`, `intention`,
`knowledge`, `memory` and `tools`) lists a lazily served name only once it has been read: read `__all__` to enumerate
a package's public names. Imports, attribute access and `__all__` are unchanged. `dir()` on
`threetears.evals.schema`, `threetears.evals.kernel` and `threetears.evals.kernel.host` does not list the names they
serve, and a submodule of one (`schema.models`) is an attribute of it only once something has imported that submodule.
`create_subscription_chat` builds its model class once a process and reads `claude_agent_sdk.ClaudeSDKClient` as each
call opens its session.
