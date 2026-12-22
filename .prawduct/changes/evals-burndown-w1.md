---
schema: 1
type: fix
scope: evals-burndown-w1
date: 2026-12-22
title: Eval backlog burn-down, wave 0
---

Wave 0 of `program-evals-burndown.md`. evals/main takes #1597 (#1587, #1603) and the reviewed test-speed branch
`perf/evals-test-long-poles`. A web step cut by the cost cap, the criterion's hold or the deadline says so on each claim
(`GradedClaim.web_cut`, core minor 15.41), and the skipped-claims caveat counts it (#1604). The statistics certificate
refuses a shard that failed an assertion and then passed (#1576), and the take-up simulations draw each coin from its own
seed (#1561). The certificate itself is stale until the shared certification run with the report branch.

## Consumer note

Hosts: one new optional stored field and a caveat that can newly appear on criteria that opted into
`nominate = "uncited"`. No fingerprint moves.
