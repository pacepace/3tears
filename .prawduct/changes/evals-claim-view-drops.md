---
schema: 1
type: feature
scope: evals-claim-view-drops
date: 2026-12-15
title: A host's claim reader sees the items a cell's extraction dropped
---
Since #1478 a cell whose extraction dropped items is graded over the claims kept, and a host's `ClaimReader` was
handed a `ClaimView` built from those claims alone, so a reading counted over them could not know its population
shrank: an arm whose extractor drops items read cleaner than one that drops none. `ClaimView.dropped` now holds each
dropped item as a `ViewedDroppedClaim` (`threetears.evals.kernel.host`, provisional): the model's text and excerpt,
its scope, specific, hedged and attributed tags, its unit (its segment's under the view's evidence, as a kept claim's
is), its segment, and the failure that dropped it. The field defaults to empty, so a view a host builds itself still
constructs. Launch now reads each reader on a third synthetic cell, one whose only listed item was dropped, and
refuses a reader that fails there. The engine does not mark a host reading on a cell with drops as a bound: what a
host reading means is the host's to say.

## Consumer note
A host whose claim reader counts per unit or as a share over `view.claims` decides, for a cell with
`view.dropped`, whether to withhold the reading or count the drops (as the grounded share does: a dropped asserted
specific world item in the denominator, a lower bound), then raises that measure's `definition_revision`
(`ClaimReading.revision` on the quick path). A reader that does not change is still read; its readings on a cell with
drops are over the claims kept.
