---
schema: 1
type: feature
scope: evals-claims-nominate-1587
date: 2026-12-18
title: A host's claim reader sees each claim's web check
---
Discodon asked (#1603) for its confirmed share of specific claims read over the claims the grader got to check,
because the claims past `max_checked_per_cell` read undetermined and pull the share down, more so for an arm that says
more. That share is Discodon's own derived reading, over asserted specific world claims, and its reader could not see
which claims the web left unchecked. `ViewedClaim.web` now carries each claim's stored web state (`checked`,
`skipped_cap`, `lost`, `none`; a restatement reads its original's), copied by `claim_view`, with a default of `none`
so a host-built view still constructs. Launch's synthetic world claim reads `skipped_cap`, so a reader dividing by the
claims checked fails there before any spend. No schema change: the view is not stored.

The issue also asked what `_confirmed_share`, `_undetermined` and `_undetermined_share` each count. The two shares
are Discodon's, over asserted specific world claims, and held back on a cell that dropped such an item. The engine's
`<c>_undetermined` counts every asserted world claim, specific or not. The two share no denominator, so dividing one
by the other overcounts.

## Consumer note
Declare the new share as a derived measure and re-measure finished runs: a measure a run never recorded is read
from each cell's stored grade through the host's reader, with no model call.
