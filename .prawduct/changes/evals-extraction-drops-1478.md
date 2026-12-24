---
schema: 1
type: feature
scope: evals-extraction-drops-1478
date: 2026-12-14
title: An extracted claim no repair fixes is dropped and counted, not the criterion lost (#1478)
closes: [pacepace/3tears#1478]
---
An item the claim extraction lists that still fails its checks after its repair rounds, or that the repair budget left
un-asked, is dropped with its failure (`ClaimGrade.dropped`, `DroppedClaim`) and the rest of the cell is graded; what
drops is settled among the items kept. The criterion is lost (`repair_budget_spent`, step `extract`) only past
max(10% of the items listed, 2) drops. The tally counts drops (`ClaimTally.dropped`, `dropped_specific`); the grounded
share is the lower bound (drops in the denominator), `grounded_share_resolved` the upper, the unresolved share counts
drops as unplaced, and `<c>_dropped` is a new diagnostic. A criterion's loss records its step
(`EvalResult.claim_failure_steps`: `extract` or `truth`). Core schema minor 15.33. The extractor's identity moved
(`drop-v2`), so grades under the old rule do not pool with new ones. Recorded after the merge into `evals/main`
(08f019344), which went in without its fragment.

## Consumer note
A host reading grounded shares across arms reads `<c>_dropped` beside them: the grounded share is now a lower bound.
A report's per-arm drop caveat is #1510. A host claim reader sees the drops through `ClaimView.dropped`
(`evals-claim-view-drops`).
