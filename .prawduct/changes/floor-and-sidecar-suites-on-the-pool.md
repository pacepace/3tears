---
schema: 1
type: chore
scope: tests-on-the-pool
date: 2026-12-24
title: The dependency-floor and sidecar suites run on the testament pool, and so do -x and --lf runs
---

`test-mcp-floor.sh`, `test-otel-floor.sh` and `test-sidecar.sh` send their tests to the testament pool wherever `test.sh`
would, as suites of their own (`mcp_floor`, `otel_floor`, `sidecar`), and `check-all.sh` sends them with the unit and
integration suites. They ran on the developer's machine before. CI is unchanged. When the pool gives no verdict they exit
2 and run nothing locally; `TESTAMENT=off` with a `TESTAMENT_OFF_REASON` runs them here.

`test.sh` sends `-x`, `--maxfail`, `--lf`, `--ff` and `-n` to the pool with the run, which takes them all. It used to run
named files locally with them and refuse anything wider. `-s`, `--pdb`, `--trace` and `--sw` still keep named files local.

## Consumer note

none: only how this repo's own tests are run changes.
