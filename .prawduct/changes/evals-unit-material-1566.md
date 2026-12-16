---
schema: 1
type: feature
scope: evals-unit-material-1566
date: 2026-12-16
title: A unit dimension's judge reads the host's material, and people can check its verdicts
---
A unit dimension (`EvalTemplate.unit_rubric`, #1552) judged each unit of a cell against the case material alone, so a
judge asked whether an intro's story is about its own track could not see what the research found. A kind may now hand
`ClaimEvidence.unit_material` (core 15.38), one text for the whole cell, joined to the end of the case material in every
unit's call by `unit_judge_evidence` and nowhere else. No per-cell judge and no claims call reads it, and without it
every call, label key, digest and stored document is unchanged.

Nobody could check the unit judge's verdicts either. A run's summary now prints each unit dimension's rate in
`dimension_lines`, saying it counts units, with the figures on `unit_dimensions`. The label queue offers each judged unit
as an item, and a blind read can ask a unit dimension over one arm, one unit drawn per case. Both write a person's label
as a `unit_rating` (`UnitRating`, durable 17.19), which pairs with the judge's score of that unit's text alone and
decides the unit dimension's evidence tier. It is a document type of its own because a shipped build re-derives a
calibration rating's id from four fields and refuses one that differs: a unit in that id would have broken every read of
a scope's ratings on an older build sharing the store. Each stored addition was loaded with `.27`'s code from a shared
store.

Two defects found on the way are fixed. A run whose template declares unit dimensions could not be re-judged, repeated,
frozen or rated with its content, because its recorded judges named dimensions its cells are not scored on once. And no
campaign holding a rating that carries what was rated could be assembled into a bundle.

## Consumer note
Render what the unit judge must know beside the case into `unit_material`, whole, with your own heading if it needs one.
Author a unit dimension's judge cases from the `artifact`, `case_material` and `subject`
`threetears.evals.kernel.unit_judge_evidence` returns. A queue or a blind read over unit
dimensions uses the operation names your `attests_person` already answers (`label_queue_rate`, `blind_read_answer`). A
store class of your own behind the lenses gains `query_unit_ratings`. An older build's operator wipe, deletes and
campaign exports miss `unit_rating` documents.
