---
schema: 1
type: feature
scope: evals-report-luck
date: 2026-12-22
title: A report says how often luck alone would give each gap, on a short page one that names what could overturn it
closes: []
---

A written report opens on a short page one: a headline, a table of the one or two candidates against the control, what explains the result, what favours each side, and the caveats that could change the call, the rest folded behind their count. Each gap is said with how often two identical versions would differ this much ("6% of the time"), in three bands: clear, likely, could be chance. "The evidence cannot tell them apart" is no longer written by code; no check reads a document's words, so the editor judges a writer's. Charts of changes draw a likely range that agrees with that figure. The stricter corrected test still decides every verdict, gate, floor and stopping rule, and has a fold of its own in the appendix.

The appendix lists every other comparison an arm at a time, says in words what a pass is, and says what each arm's cost is made of. An arm is named by its name alone, with no letter tag.

The analyst's instructions teach the figure, the bands and the page's limits. The editor is shown clear differences a draft does not mention, a cost gap it does not explain, and each word of strength beside the luck it rests on.

An analyst's report input carries, for each contrast, `luck`, `luck_range`, `luck_withheld` and the control's mean it was read on (`baseline`), and beside the contrasts `exploratory`, `descriptive` and `cost_sources`. The figure keys, `contrasts_list` and `arms_compare` read them. Luck is withheld where the two arms ran too different numbers of repeats.

## Consumer note

Report documents move to `REPORT_DOC_SCHEMA_VERSION` 15. One stored at 14 is refused by its version and its campaign reads as the code-only page until the report is generated again; analyses, snapshots and insights are untouched.

The input's and the bundle's new fields are additive, so stored ones read as before. A bundle assembled from now on holds more, and so does a snapshot: freezing unchanged evidence again names a new snapshot. `contrasts_list` returns more rows where a campaign declared primary readings. `threetears.evals.analysis` exports `DocCompare`, `DocCompareGroup`, `DocCompareRow` and `DocEntry`, the new parts of `DocPage`.
