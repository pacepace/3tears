---
schema: 1
type: chore
scope: yugabyte-on-merge
date: 2026-12-23
title: The YugabyteDB suites run on a merge into develop or main, not on every push to a pull request
---
CI ran the YugabyteDB integration suite and its speed tests on every push to a non-draft pull request into `develop`
or `main`, from the merge of the test-speed work on 2026-12-22. Each run is the whole suite, the pool runs about 22
YugabyteDB batches at once whatever is queued, and a run that took 71 minutes alone took close to four hours with
four in flight. The owner ruled on 2026-12-23 that the run moves to the merge (`.prawduct/owner-rulings.md`).

- `ci.yml` has no `yugabyte` job.
- `.github/workflows/yugabyte-on-merge.yml` runs both suites on a push to `develop` or `main`. A merge that changed
  only documentation runs neither suite and cancels nothing: `scripts/ci-scope.sh` decides it, as `EVENT_NAME=merge`,
  in a job outside the suites' concurrency group. Two code merges close together leave the newer run.
- The nightly over `develop` and `evals/main` is unchanged.
- A break on YugabyteDB is now found after the merge. Before it, only `./scripts/check-all.sh --boundary` finds it.
- `tests/enforcement/test_check_all_runs_ci_suites.py` no longer covers the YugabyteDB suites: the job it read is gone.
- Tests: `tests/enforcement/test_ci_yugabyte_boundary.py`, `tests/enforcement/test_ci_doc_only_skip.py`.

## Consumer note
none: CI and test-infrastructure only; no package changes.
