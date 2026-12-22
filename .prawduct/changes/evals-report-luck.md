---
schema: 1
type: feat
scope: evals-report-luck
date: 2026-12-22
title: A report's evidence says how often luck alone would give each gap, and lists every comparison on each aspect
closes: []
---

An analyst's report input now carries `Contrast.luck`: how often two identical arms would differ by at least the observed gap (the paired sign-flip share, exact for shares of a case's trials). It is a figure for a reader. No verdict, gate, floor or stopping rule reads it.

It also carries `ReportInput.exploratory`: every measure and judged dimension beside the ones the question is decided on, against the control, aspect by aspect, the least likely by luck first. `contrasts_list` lists them after the corrected contrasts, each row saying its `standing`. The figure keys `contrast.<arm>.<measure>.luck` and `aspects.<aspect>.contrast.<arm>.<measure>.*` read them.

## Consumer note

Additive: both fields are left out of the document when unset, so a stored snapshot reads as before. A snapshot frozen from now on holds more, so freezing unchanged evidence again names a new snapshot. `contrasts_list` returns more rows than it did where a campaign declared primary readings.
