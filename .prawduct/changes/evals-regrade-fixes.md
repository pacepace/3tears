---
schema: 1
type: fix
scope: evals-regrade-fixes
date: 2026-12-12
title: A claims re-grade counts a lost write's grade once, and a lost cell does not split a stored-web run
---

Two defects in the claims re-grade under today's definition. A retry after a lost result write counted that write's grade twice before spending, so a cell with room was refused or lost to the cap. A cell the re-grade lost read its definition without the stored-web mark its siblings carry, so a run re-graded whole was held out of pooling, for good where the loss is one no re-grade takes.

## Consumer note

Nothing to change. A run held out for the second reason pools once read by this build.
