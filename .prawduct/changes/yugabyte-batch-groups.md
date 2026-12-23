---
schema: 1
type: perf
scope: yugabyte-batch-groups
date: 2026-12-23
title: On YugabyteDB the tests that share a migrated schema run in one batch
---
The YugabyteDB integration suite spent 78% of its test time in setup: the pool splits a suite into batches, each batch
migrates its own schema (about 75 s), and most batches held one test. In a run naming YugabyteDB, the tests that take a
package's migrated schema (`applied_schema`) now carry an `xdist_group`, at most four a test directory, and the suite
runs under `--dist loadgroup`, so a group shares one batch and one migration. Chunk 05 of
`.prawduct/artifacts/build-plan-test-speed.md`, which holds the measurement.

- `tests/require_services.py` adds the mark, `tryfirst`, since testament reads the groups in the same hook.
- `conftest.py` leaves the per-package group off in a run naming YugabyteDB.
- `.testament.toml`: `integration_yugabyte` runs under `--dist loadgroup`. The timing suite is unchanged.
- Measured over the whole suite (2,145 tests): 34,062 s of test time against 64,891 s ungrouped the same day, and 353
  batches against 492.
- Tests: `tests/enforcement/test_require_services_backstop.py`, `tests/enforcement/test_integration_suite_selection.py`.

## Consumer note
none: test-infrastructure only; no package changes.
