---
schema: 1
type: chore
scope: suite-report
date: 2026-12-02
title: A whole unit-suite run leaves a report the evidence recorder can ingest, and test.sh needs testament 0.86.0
---

`.testament.toml` marks the unit suite `in_full_run` (testament 0.86.0), so a run of that suite alone is the project's
full run: the declared `test_command` and a bare `./scripts/test.sh` now get a `full` scope record beside their report,
where every single-suite run read `partial` before. `test.sh` passes testament `--junit-xml .prawduct/.test-report.xml`
on every unit-suite pool run, and a local run takes the earlier report away. Because an older client refuses the new
key, `test.sh` checks the testament on PATH first: older than 0.86.0, or a version it can't read, exits 2 naming the
version and how to upgrade, whichever route the run would take. No testament on PATH still runs locally.

## Consumer note

none: repo tooling only; no package code or published surface changed
