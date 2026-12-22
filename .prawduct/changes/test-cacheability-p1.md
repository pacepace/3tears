---
schema: 1
type: chore
scope: test-cacheability-p1
date: 2026-12-13
title: "Test cacheability, phase 1: the unit suite runs under testament's pin; the database suites decline caching"
---

The unit suite runs under testament's per-test pin of the wall clock and randomness, so a test that reads either in
its own thread can be reused. Tests whose value meets a clock outside Python keep a live clock, each with its reason.
The database integration suites decline caching whole: their tests talk to services started as child processes.
No test reads the clock or draws an id at import any more (the pin cannot reach an import), models' unit tests read
no machine Anthropic profile, and tests whose subject is a shell script or a fresh interpreter are declared.

## Consumer note

`THREETEARS_CPUS`, when set, names the CPUs `effective_cpu_count()` sizes pools to, in place of the cgroup quota; a
set value that is not a whole number of at least 1 raises `ValueError` (CHANGELOG, "core: `THREETEARS_CPUS` names
the CPUs a process may use"). Everything else is test configuration only.
