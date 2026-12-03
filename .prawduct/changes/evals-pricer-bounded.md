---
schema: 1
type: fix
scope: evals-pricer-bounded
date: 2026-12-03
title: The launch pricer's closest-priced-run read is bounded by the answer, not by history
---

`history_launch_pricer` timed out for any template with no priced run of its own, so `launch_estimate` and
`run_launch` both failed on Discodon (statement_timeout 4 s, from 12:46Z on 2026-12-03). To name the closest priced run
among same-kind siblings, or among an earlier revision's runs, it made one `result_groups` count over every candidate
run. A store that answers `grouped` by reading each result's document reads the scope's whole sibling history in that
one statement.

The candidate runs are now ordered by fewest differences from the arm (read off each run's own document, ties kept in
listing order). They are asked about eight at a time, and the read stops at the first batch that holds a priced run.
Each statement names at most eight runs. Where nothing is priced, every run is still asked about once, eight at a time.
A priced arm's figure, band and basis are unchanged.

**Changed (owner ruling, 2026-12-03):** an arm that no sibling prices names only the one sibling whose priced run
comes closest to its launch. Before, it named every sibling that held a priced run.

## Consumer note

No API change. A host whose arm reads unpriced now sees one "template X's priced runs differ in …" clause where it saw
one per sibling. A host reading launch prices on a large scope no longer pays a read of the scope's history per arm.
