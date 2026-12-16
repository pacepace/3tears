---
artifact: build-plan
version: 1
scope: evals-unit-material-1566
branch: evals/unit-material-1566
base: evals/main
governed_by:
  - artifact: project-preferences
    dispositions:
      - "a failure reaches the caller or is recorded (docs/exceptions.md) → conforms: no broad handler; a cell with no stored claim evidence is counted as left out of a queue or a read, with its reason"
      - "leading underscores are a stability contract → conforms: tests go through the runner, the actions and unit_judge_evidence"
      - "lockstep family versions; API growth ships in a MINOR → conforms: no version bump (work PRs never bump)"
      - "a schema minor is shipped once a consumer pins a commit that writes it → conforms: .27 is pinned, so each addition goes in the next core or durable minor, nothing shipped is reshaped, and every document this writes is loaded with .27's code"
partition: "Serial, one builder in the worktree .claude/wt/evals-unit-material-1566: 01, 03 and 04 all edit schema/models.py and share the per-unit evidence. The coordinating session reviews, runs the declared suites and merges into evals/main."
last_validated: 2026-12-16
lifecycle: active
---

# Build plan: a unit judge reads the host's material, and people can check its verdicts (#1566, #1563 item 8)

## Goals

**Response taken:** Proceed, citing #1566, #1563 item 8 and the owner ruling of 2026-12-16 ("Yes, but again once, and
correctly").

**Problem.** (1) A unit dimension's judge (#1552) reads the cell's subject, its case material and one unit's segments.
What a conversation's research delivered lives in the transcript, which the unit call replaces, so the judge answers
from memory or cannot tell, and a can't-tell leaves the rate's denominator. (2) The run summary, the label queue and
blind reads read `rubric_scores` alone, so no person can check a unit judge's verdicts.

**Success:**
1. A kind may hand one optional text for the whole cell that only the unit judge's calls read, joined to the case
   material. A per-cell judge, the claim lister and every claims call never see it.
2. It is stored on the cell's trace, so a later lens can send the very call. Absent, every call, prompt, fingerprint,
   digest and stored document is today's, byte for byte.
3. A host can build an authored judge case from the rendering a live cell gets: the join is documented and reachable
   from code, and such a case has the live unit's label key and judge config id.
4. The run summary has a line for each unit dimension: its rate and how many units it was read over.
5. The label queue offers a unit's verdict to a person, who sees exactly what the judge read of that unit; the label is
   stored, leaves the queue, and is paired with the judge's score of that unit.
6. A blind read can ask a unit dimension; its answers become such labels, and a reviewer that is the unit judge's own
   model is refused, as for any criterion.

**Constraints.** Consumer (Discodon, agreed on #1566): one text for the whole cell, never split by unit, since the
failure graded is one unit's story told over another's and the judge must see both findings to name it. Discodon runs
its own tests on the candidate commit before the tag. Stored results of .27 read unchanged.

**Decisions (inferred by this session, not the owner's, flagged for the boundary review):**
1. **`ClaimEvidence.unit_material: str | None`**, beside the segments the host cuts. Not on `JudgeEvidence`, which every
   per-cell judge reads and whose three strings are the label key.
2. **The join lives in `unit_judge_evidence` alone**: the cell's case material, a blank line, then the unit material as
   the host wrote it. No heading is added: a host that wants one writes it. A host builds a case from that function's
   returned `case_material` and `artifact`.
3. **Outside the claims evidence digest** (no claims call reads it, so changing it changes no grade), **inside the
   trace's size cap** (it is stored there).
4. **A person's label of a unit is a document of its own** (revised 2026-12-16, coordinator): a new durable type,
   `unit_rating` (`UnitRating`), its `unit` required and in its derived id, sharing `CalibrationRating`'s fields and
   rules through one base. `CalibrationRating` does not change.
   - *First form, dropped:* `CalibrationRating.unit`, in the derived id only when set. A shipped build re-derives a
     rating's id from four fields and refuses one that differs, so `.27`, sharing the store, refused such a rating, and
     `query_calibration_ratings` raised for the whole scope: one unit label broke its queue, agreement and bundles. The
     ledger's rule makes a newer document an older reader refuses a major. With the unit out of the id, one person's
     labels of two units of a cell overwrote each other. An older build never reads a new type, so a new type is a minor.
   - No reader of `CalibrationRating` can meet a unit label. They are read only where wanted: the label queue, the
     pairing with that unit's judge score, and the agreement and calibration tier built on it. Never
     `person_scores_by_result`, the whole-cell agreement rows or `_cases_of_labels`.
   - This build's operator wipe covers the type. An older build's wipe and deletes miss it (the ledger's two disclosed
     costs of a new type), which the CHANGELOG says.
5. **A blind read asks cell criteria or unit criteria, never both**: an item shows one text, a cell's output or one unit.
   A mix is refused, naming two reads as the remedy. Revised 2026-12-16, coordinator:
   - **One unit is drawn per case**, among every unit of the case's repeats, so a case is one item, as it is today. The
     first wording ("clustered, never counted as independent cases") had no mechanism behind it: the catch rate's exact
     interval takes every answer as independent, which two units of one case are not. The label queue offers every unit.
   - **A unit read is over one arm.** A control/candidate pair is refused, saying why: the read checks the judge, and
     unit k of one arm is not unit k of the other, nor read against the same material.
   - `BlindOutput.unit` stores which unit an output is, so a read knows it once the result is gone.

6. (Builder, Chunk 01) A blank `unit_material` is refused, as a document's text is: a host with nothing to say leaves it
   out.
7. (Builder, Chunk 01) `provenance_free` leaves the unit material out and `measured` adds it back, so the digest and the
   cap each read one definition. A stored trace's read does not count it: the write that stored it did.
8. (Builder, Chunk 02) A unit dimension has its own summary list (`EvalSummary.unit_dimensions`), never a row of `judged`:
   a row there counts results, and this one must also count units, losses and can't-tells. Its rate is the mean of the
   results' rates, as the report's is, never the units pooled; a result excluded as a fault of the rig is in none of it.
   Its lines print in `dimension_lines`, after the judged ones, each saying it counts units. Revised 2026-12-16,
   coordinator: its shape is exported, since a host that serves the summary serves this type in its schema.
9. (Builder, Chunk 03) A person's second label of a unit replaces their first, as their second rating of a result does:
   the derived id holds one per person per unit, and the answer says it replaced one.
10. (Builder, Chunk 03) A unit's item and a whole output's are never one item, even under one label key, since each is
    labelled by a document of its own type. A unit's item leaves the queue by label key alone, and its handle's digest is
    over the unit, so two units of a result do not show that they share one.
11. (Builder, Chunk 03) Agreement on units is `unit_judge_agreement`, by the one matching rule and statistic; `results`
    stays distinct results, and one rater's units of one result enter the interval as one fully dependent measurement.
12. (Builder, Chunk 04) A read naming no criteria asks those of whole outputs, and the unit dimensions only where nothing
    else was judged, so every existing call draws what it drew.
13. (Builder, Chunk 01, review) A cell whose claim evidence is over the trace's limit asks no unit: each is recorded lost
    with what to shorten, decided by the claims phase's own check before any unit call.
14. (Builder, Chunk 03, review) Whether a judge was asked per unit is part of `JudgeKey`, so agreement, tiers and every
    lookup by key keep the two apart. A tier and an agreement row say so (`per_unit`, left out while false).
15. (Builder, Chunk 03, review) A unit criterion's digest is the whole-output digest marked `unit:`. The stored judge
    profile and judge trial already hold that digest, so neither changes shape and `.27` reads both.
16. (Builder, Chunk 03, review) A judge case says it is of one unit on its test case (`EvalTestCase.judged_per_unit`,
    durable 17.21), not in its payload, which `.27` would refuse to launch. It is set when the case is written and is
    part of its content digest and id where true, so one text judged both ways is two cases. Revised 2026-12-16,
    coordinator: cases `.26` and `.27` stored are never marked later, since none is deployed with a unit dimension; they
    are read as cases of whole outputs.

**Out of scope, said so** (agreed with the consumer, for a later tag; nothing stored here would change for them): the
second judge, judge repeat, temperature and drift lenses over unit dimensions, re-judging a unit whose call failed, the
quick path, freezing judge cases from stored units. They stay on the CHANGELOG's "Not yet" list.

**Level:** High on 01 and 02. Medium on 03 and 04: what would raise it is reading how blind reads cluster and how
`judge_agreement` pairs a rating, which each chunk does first.

## Build Chunks

### Chunk 01: the unit material, stored and read by the unit call alone

- `packages/evals/src/threetears/evals/schema/models.py` (`ClaimEvidence.unit_material`, left out of the document when
  None), `packages/evals/src/threetears/evals/schema/versioning.py` (the next core minor, additive),
  `packages/evals/src/threetears/evals/kernel/unit_rubric.py` (the join),
  `packages/evals/docs/judges-and-calibration.md` ("Calibrating it" names `case_material` as well as `artifact`, and the
  join; what a host puts in it).
- Tests: a unit call's prompt holds the joined text, and a per-cell judge's and the lister's do not; absent, the unit
  call, its label key and the stored document are unchanged; the claims digest does not move with it; the trace cap
  counts it; an authored case built from `unit_judge_evidence` has the live unit's label key and config id.
- **Done when:** those pass, with the schema pins and surface snapshot updated.

### Chunk 02: the run summary reads unit verdicts

- `packages/evals/src/threetears/evals/analysis/summary.py`: a line for each unit dimension, through
  `projected_unit_dim_readings` (never a second computation of the rate); a trial's judged grades name its units'.
- Tests: the rate and unit count; a lost cell and a can't-tell cell counted apart; a run with no unit dimension prints
  as before.

### Chunk 03: a person labels a unit from the queue

- `UnitRating` (a new durable type, the next durable minor), `packages/evals/src/threetears/evals/run/ratings.py`,
  `packages/evals/src/threetears/evals/analysis/label_queue.py`, `packages/evals/src/threetears/evals/ops/label_queue.py`
  (criteria worded from `unit_rubric` too), `packages/evals/src/threetears/evals/kernel/storage.py` (a batch read of the
  cells' claim evidence beside `load_judge_evidence`, one store call), and the pairing in
  `packages/evals/src/threetears/evals/analysis/agreement.py`.
- Tests: two units of one cell are two items, each showing its own `unit_judge_evidence`; labelling one leaves the
  other; the label pairs with that unit's score and no other; every cell item's handle and every stored rating's id is
  unchanged.

### Chunk 04: a blind read asks a unit dimension

- `BlindOutput.unit` (the next durable minor), `packages/evals/src/threetears/evals/analysis/blind_read.py`,
  `packages/evals/src/threetears/evals/ops/blind_reads.py`.
- Tests: a read over a unit dimension shows one unit an item; closing it writes unit labels that pair; a mixed read is
  refused with its remedy, and so is a pair; a case is one item however many units it holds; the unit judge's own model is refused as reviewer; a read of cell criteria draws, shows and
  closes as before.

### Chunk 05: records

- `CHANGELOG.md` (what a host does; the "Not yet" list corrected), the change record under `.prawduct/changes/`,
  `packages/evals/api/surface.json`, the toy host exercising `unit_material` end to end.
- **Type:** cumulative-final
