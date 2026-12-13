---
schema: 1
type: feature
scope: evals-sweep-spend-mode-1487
date: 2026-12-13
title: a sweep takes a spend mode (#1487)
---


## Consumer note

`sweep_launch` takes `spend_mode` (`apparatus` by default, or `decision`), stamped on every arm's run; `monitoring` is refused as `run_launch` refuses it. Callers stating nothing see no change.
