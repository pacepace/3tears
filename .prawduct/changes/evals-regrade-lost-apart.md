---
schema: 1
type: fix
scope: evals-regrade-lost-apart
date: 2026-12-12
title: A criterion a re-grade lost is reported as lost, not as redefined
closes: [pacepace/3tears#1479]
---

A re-grade report under today's definition lists a criterion the cell lost under today's definition in `claims_lost`, with what was lost and the loss, instead of under `claims_redefined` with two equal fingerprints. It is still graded again by the same route and counted in the price ceiling and cap.

## Consumer note

A host that reads `claims_redefined` to list what a re-grade will take reads `claims_lost` beside it.
