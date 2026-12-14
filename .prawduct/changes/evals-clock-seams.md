---
schema: 1
type: feature
scope: evals-clock-seams
date: 2026-11-29
title: "Evals engine: a caller can pass the clock and the id source in"
---

The engine's storage, leases, sqlite store, launch group, launch host and job manager each take a clock and an id
source, defaulting to today's behaviour, so a host's tests that supply them read no wall clock and draw nothing.

## Consumer note

Nothing changes for a caller that passes nothing. `LaunchHost` now reads its clock from `eval_host.storage.clock`.
