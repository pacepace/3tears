---
schema: 1
type: feature
scope: evals-claim-ceiling-1482
date: 2026-12-13
title: Claim criterion ceiling: disclose the hold, then tighten (#1482)
---
A run's cost cap now states the hold it refused. When it refuses a running cell's judging or a claim criterion for
having too little left, its cost-cap stop record stores the first refused hold (`BudgetStop.refused_hold`), what the
cap had left for it (`left_for_hold`) and the criterion (`refused_criterion`), core minor 15.31; the stop line that
`run_get` and the job status print ends with them, and each refusal's log line states them. The ceiling itself is not
tightened yet: the two tightenings the owner named rest on facts the code does not bear out, recorded in the build
plan's open questions.

## Consumer note
Nothing to change. To size `max_cost_usd`, read `refused_hold` against `left_for_hold` on a cost-cap stop record.
