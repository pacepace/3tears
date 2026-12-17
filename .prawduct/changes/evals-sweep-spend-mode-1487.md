---
schema: 1
type: feature
scope: evals-sweep-spend-mode-1487
date: 2026-12-13
title: a sweep takes a spend mode (#1487)
closes: [pacepace/3tears#1487]
---

`sweep_launch` took no `spend_mode`, so every run a sweep started recorded as `apparatus`, including a powered
comparison a decision rests on: a host launched its decision-mode comparison as separate `run_launch` calls to record
it as `decision`, giving up the sweep's single job, its one cancel and its one campaign write. `SweepSettings` now
takes the field `run_launch` takes, stamps it on every arm's run under either schedule, and refuses `monitoring`
before anything is created, with `run_launch`'s message (one shared check). The sweep's record keeps the mode (core
schema minor 15.31), so a sweep taken up again launches each arm that never launched under the mode it was started
with.

## Consumer note

`sweep_launch` takes `spend_mode` (`apparatus` by default, or `decision`), stamped on every arm's run; `monitoring` is refused as `run_launch` refuses it. Callers stating nothing see no change.
