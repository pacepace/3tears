---
artifact: build-plan
version: 1
scope: evals-claim-recut
branch: evals/claim-recut
base: evals/main
partition: "serial -- chunk 02 re-tallies onto the cut field chunk 01 adds to ClaimTally, and both edit the durable minor and the claim tally's module"
last_validated: 2026-12-08
---

## Goals

**Level:** Proceed, citing it: pacepace/3tears#1439 and its scope comment (Discodon session), filed by the owner. Three
design choices were put to the owner on 2026-12-08 (`.prawduct/owner-rulings.md`): two ruled, one left to the
engine's judgment ("What's the real, correct, long term way to do this?"), decided below. Level: High for chunk 02 (the
issue's acceptance is concrete), Medium for chunk 01's reach, which rests on every pooling reader computing the
definitions level through one of two functions (`measure_definition_levels`, `pass_hat_k_cell`). A grep confirmed
that today; the full suite and the cumulative review confirm it at the boundary.

**Problem:** a host that changes how it cuts claim evidence into stops cannot re-read stored runs under the new cut.
`run_remeasure` re-derives claim readings from the stored evidence as it was cut, and stamps them as the current
definition. A claim's stop comes from the number stored on its grade, never from its segment. Nothing reads
`ClaimEvidence.segmentation`. And runs under two cuts pool on the per-stop counts (`units`, `units_with_false`) and on
every host reading derived from the criterion.

**Success (the issue's acceptance, plus its comment):**
- A run stored under cut v1, re-measured by a host whose current cuts are {v2} with no re-cut hook: refused, naming
  both cuts.
- The same with a re-cut hook: a claim in a segment that only v2 makes a stop counts toward that stop, in the engine's
  counts and in the host's derived readings. A mutation that reads the stored `claim.unit` goes red.
- Runs under v1 and v2 do not pool on `units`, `units_with_false`, or any reading derived from the criterion, and the
  host raises no `definition_revision` by hand for it. Runs under a cut that did not move (journals) keep pooling.

**Out of scope:** reading-scoped pooling. Today a run pools whole: a cut change splits its rubric readings too, exactly
as any moved measure definition does. Making a coordinate split only the readings that depend on it is a cell-algebra
redesign, filed as its own backlog item. The per-tally cut built here is what that design would read, so nothing here
is thrown away. No package version bump: the evals line bumps at merge (the 2026-12-01 ruling).

**Decisions:**
- [DECISION (owner left it to judgment): the cut keys pooling through the EXISTING measure-definition coordinate, not a
  new one. Each tally records the cut it was counted under (`ClaimTally.segmentation`), and a run's definitions level
  is a digest of its recorded `measure_definitions` together with the cuts its tallies hold, per criterion. Why: the
  cut is part of what every claim reading measures (the per-stop denominator, and which stop a claim counts toward).
  So two cuts ARE two definitions of those readings, and the coordinate's words ("read per definition") and its remedy
  (`run_remeasure`) are both true of a cut change. A separate coordinate would duplicate about 20 surfaces
  (vocabulary, state words, caveats, scorecard, pivot, frontier, comparisons) to say the same thing with the same
  remedy. | user can veto]
- [DECISION (revised 2026-12-08 on the cumulative review, R-3/R-8/R-9): the cut is recorded once per CELL, on its
  result (`EvalResult.claim_cut`, a `ClaimCut`), never per tally, never stated on the run at launch, and never written
  into `EvalRun.measure_definitions` | one cell has one claim evidence, so one cut: per tally it went missing where a
  criterion was lost (a lost run left its cut's cell) and drifted from the evidence after a re-cut. A re-cut records
  each segment's unit and tags beside the cut name, on the result (etag-guarded), so one owner
  (`kernel.claims.cuts.counted_evidence`) rebuilds the evidence a cell is counted under for every reader: re-measure,
  re-judge, settling a pending row, the quick path's cells. The trace keeps the grade and the evidence it graded
  (the owner's Q3 ruling); no reader calls the host again to re-read a cut it already recorded | user can veto]
- [DECISION (inferred): a tally stored before this field (no cut) is unrecorded, and a run holding one pools with
  nothing until re-measured, as a run with host measures and no recorded definitions does | "a silence is never
  evidence of a match" (`pass_hat_k_cell`). The trace always holds the cut, so a re-measure backfills it with no spend
  and no host statement. Consequence: stored claim-graded runs split from new ones until re-measured; Discodon is told
  so with the SHA | user can veto]
- [DECISION (owner ruling 2026-12-08): `HostProfile.claim_cuts`, the set of cut names that are current, and
  `HostProfile.claim_recut`, an optional hook beside `claim_readers` that rebuilds a stored trace's claim evidence under
  a current cut. The quick-path `Claims` grader declares its own cut. A re-cut keeps every segment's text and position
  and may move only units and tags; anything else is refused as the host's defect]
- [DECISION (owner ruling 2026-12-08): a re-cut re-tallies the whole tally from the stored grade, with each claim's
  stop read off the re-cut segment, so the engine's counts and the derived readings move together under the new cut.
  The trace keeps the grade and the evidence it graded, so the grade's evidence digest stays true]
- [DECISION (inferred): a host declaring no current cuts (an empty set, the default) refuses nothing on a cut: there
  is no "current" to compare to. Its re-measure only backfills an unrecorded cut from the trace | refusing every
  stored cut for a host that never declared one would break every existing host on upgrade | user can veto]
- [DECISION (inferred): a host reader's view (`ClaimView`) reads each claim's stop from its segment, never the number
  stored on the grade, everywhere, not only on a re-cut | one rule; a fresh grade's two agree by the tally's own check,
  so nothing moves for a cell that was not re-cut | user can veto]

## Chunks

### Chunk 01: a cell records its cut, and runs under two cuts pool apart (#1439, core 15.26)

**Delivers:** `EvalResult.claim_cut` (a `ClaimCut`: the cut's name, and each segment's unit and tags where a re-measure
re-cut the cell), written whenever a cell held claim evidence, graded or lost; left out of results stored before;
core minor 15.26. The definitions level read by `measure_definition_levels` and `pass_hat_k_cell` composes the set
of cuts the run's cells were counted under. A run holding a claim tally on a cell with no recorded cut is unrecorded
(alone). A run with no claim-graded cell composes nothing new, so its level is byte-identical to today's. The callers
of `pass_hat_k_cell` pass the cuts. Docs (the coordinate's words name the cut), CHANGELOG, MIGRATIONS, surface
snapshot.

**Acceptance:** two runs of one arm whose cells were cut under v1 and v2 are two cells on the measure-definition
coordinate in a campaign, in pass^k and in `bisect_runs`. Two runs under one cut, with the same recorded definitions,
are one cell, also where one of them lost a criterion on every cell. A run with no claim criteria keeps the level it
has today. A run holding a tally with no recorded cut pools with nothing.

### Chunk 02: re-measure refuses a stale cut, or re-cuts it through the host's hook (#1439)

**Delivers:** `HostProfile.claim_cuts` and `HostProfile.claim_recut`, and the quick-path `Claims` registering its cut.
In `run_remeasure`: a tally with no recorded cut is backfilled from its trace's evidence when that cut is current (or
no cut is declared); a stored cut outside a declared set is re-cut through the hook, or refused naming the stored cut
and the current ones. A re-cut keeps segment texts and positions, or is refused as the host's defect. A re-cut cell
is re-tallied whole and its derived readings read again, both under the new cut. `claim_view` reads each claim's stop
from its segment. Docs (concepts.md, beside the measure-definition coordinate: declaring cuts and the hook), CHANGELOG, surface snapshot.

**Acceptance:** the issue's three checks and its comment, as listed in Success. Also: a re-cut that changes a
segment's text is refused, naming the segment. A host with no declared cuts re-measures a legacy run into a recorded
cut with no hook. A re-cut cell re-measured again under a moved derived definition, re-judged, or settled from a
pending row is counted under the re-cut, never the graded cut. A re-measure that records or re-cuts a cell's cut says
so on the run (`MeasureRemeasure`), on the result (`MeasureReread`, keeping the tallies it replaced) and in its log
line. The quick path's `Claims` declares its cut current. Every new refusal has a test.
