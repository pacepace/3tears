---
schema: 1
type: fix
scope: evals-luck-uneven
date: 2026-12-23
title: The luck figure is withheld at trials uneven by one and a half times, code's page says why, and the certification can check the claims some jobs count
closes: []
---

The luck figure is withheld where one arm's per-case values are one and a half times as noisy as the other's for being averaged over fewer trials (six a case against four, three against two), as it was only past that. There it read 10% or less about 10.3% to 10.7% of the time on skewed costs.

An aspect's own page, the one code writes with no report, says under its contrasts table why a change holds no luck figure where the arms ran different numbers of repeats. It printed "no luck figure" with no reason.

Three exemplar notes of the analyst skill (r1, r2, r3) said page one has no table because the campaign has no control. With no control the table reads against the reference arm; each note now says its call compares no two arms. The skill has a new digest and an unmeasured ledger entry.

`packages/evals/scripts/certify_stats.py --jobs <job>,<job>` runs the shards of the jobs named, judges the claims they count as the certificate would, writes no certificate and exits 1 if one does not hold.

The statistics certificate is written again, since `analysis/luck.py` is one of the files its claims are counted over.

### Verification

Each new test was seen to fail with its guard broken: the fallback to the pass rate's counts removed from `comparison_luck` (either path), the boundary put back to "past one and a half", the line under the table removed, and a cost under several rigs read by its first rig alone, by the rule itself and through the bundle's own second cost contrast.

## Consumer note

A report or page over a campaign whose arms ran six trials a case against four, or three against two, now prints no luck figure for those comparisons and says the repeats are why. The luck beside a control run twice (the A/A check) is withheld by the same rule. No verdict, gate, floor, margin or stored value moves. The analyst skill's digest changes, so recordings keyed by the old digest do not replay against the new skill.
