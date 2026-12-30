---
schema: 1
type: fix
scope: evals-listing-one-unreadable
date: 2026-12-30
title: One stored analysis that does not read stops no listing
closes: []
---

A stored analysis this build cannot read failed `campaigns_list`, `analyses_list` and `analyses_undescribable` whole. It is
listed as needing regeneration, with why, beside every other. Nothing is kept in its row, since another build may read it.
A report whose frozen snapshot lost a part failed `report_read`, and those listings where its headline holds a figure; it now
reads as any report that no longer reads. An analysis whose words were kept when it was stored is still listed by them, its
evidence unread, so a fault its row does not hold is met by `report_read` and not by a listing.

The first listing after an upgrade reads each older analysis whole. It read four in one statement, and a statement stopped
by a host's time limit kept none of them, so every later listing began again at the same four. Each is read alone and kept
before the next is read.

The `aspects` of `campaign_create` and `campaign_update` say what `planned_looks` is, which callers were told to declare.

## Consumer note

`analyses_undescribable` answers with a new field, `unreadable`: the analyses it could not read, by id, which it no longer
counts in `analyses_read`. A rollback from this line is mended, for each analysis the earlier build stored and this one only
listed or archived, by removing the field `listed` from every `eval_analysis` row. `EvalStorage.iter_analyses`, never
released, is removed: read by id with `load_analysis`.
