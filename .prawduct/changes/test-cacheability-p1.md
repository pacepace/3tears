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

## Consumer note

None: test configuration only.
