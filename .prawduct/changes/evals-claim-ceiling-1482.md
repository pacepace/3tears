---
schema: 1
type: feature
scope: evals-claim-ceiling-1482
date: 2026-12-13
title: Claim criterion ceiling: disclose the hold, then tighten (#1482)
---
A run's cost cap now states the hold it refused. When it refuses a running cell's judging or a claim criterion for
having too little left, its cost-cap stop record stores the first refused hold (`BudgetStop.refused_hold`), what the
cap had left for it (`left_for_hold`) and the criterion (`refused_criterion`), core minor 15.32 (renumbered after #1487 took 15.31); the stop line that
`run_get` and the job status print ends with them, and each refusal's log line states them.

A claim criterion's hold is tighter and still a true bound: each verify call's evidence is priced at the widths of
the characters the page budget lets the step read (as written or after NFKC) and a line for each sentence the selected
tiles can show, not four bytes a character and every sentence of every document. On the issue's synthetic 50-page
cells the hold falls 44 to 51%. Pricing output at the reply schema's maximum was dropped (owner): no schema bounds its
reply, and reasoning bills as output.

## Consumer note
Nothing to change. To size `max_cost_usd`, read `refused_hold` against `left_for_hold` on a cost-cap stop record.
