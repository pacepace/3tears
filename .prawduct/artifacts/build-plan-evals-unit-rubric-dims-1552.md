---
artifact: build-plan
version: 1
scope: evals-unit-rubric-dims-1552
branch: evals/unit-rubric-dims-1552
base: evals/main
partition: "One builder in the worktree .claude/wt/evals-unit-rubric-dims-1552, cut at a69f48d27; each chunk one commit. The coordinating session runs the declared suites and the merge into evals/main."
last_validated: 2026-12-15
lifecycle: active
---

# Build plan: unit-scoped rubric dims, judged once per host-supplied unit (#1552)

## Goals

**Response taken:** Proceed, citing #1552. Its four Ask bullets are the success criteria; nothing beyond them is
built.

**Problem:** a rubric dimension is judged once per cell over the whole `JudgeEvidence`, so a cell holding several
independent units (each answer of a multi-part task) cannot say how often a dim holds: one bad unit fails the cell,
and n is cells. Per-unit grading exists only for claim criteria, over the host's segmentation
(`ClaimEvidence.segments`, each `Segment` with its `unit` and `tags`). A host measure with its own model step is
dropped from every report by design (`_JUDGED_HOST_DROP`).

**Success (the issue's Ask):**
1. A template declares a dimension judged once per unit of the host's cut; the judge is shown that unit's segment(s)
   and each segment's tags, as context, and nothing else of the output.
2. It reports as a rate over units, with its n, and ranks as a claim criterion's per-unit readings rank: a per-cell
   share on 0 to 1, compared on the t-path over per-case means, its losses counted apart and the reading withheld when
   arms lose cells at shares that differ.
3. A cell with no units carries no reading, never 0.
4. It is calibrated through judge cases like any dim: an authored judge case names it, and its judge kind trial asks
   the very call a run's unit asks (same criterion, same built-in config id, same label key over the same evidence), so
   a judge profile measured on those cases is the tier its readings stand on.

Defining units stays the host's: the engine reads the kind's `ClaimEvidence` and gains no domain word.

**Decisions (mine, flagged for the boundary review):**
1. **A template field of its own, `EvalTemplate.unit_rubric: list[RubricDim]`** (durable v17.18), not a flag on
   `RubricDim`. Every reader of `template.rubric` (the composite, pass^k, a trial's exclusion for a dim it lacks,
   re-judge of failed dims, repeat/second/temperature judges, bars, the quick path) assumes one score per dim per cell;
   a separate list leaves each of them correct by construction. Each entry is a plain `RubricDim`, so its judge
   declaration, judge config binding by name, criterion fingerprint, label key and judge cases are a rubric dim's.
2. **pass_fail only.** A rate over units is the share of units that pass; an ordinal unit dim has no rate without a
   threshold the template does not own, so the template refuses one, naming the scale.
3. **Judged once per unit, not per segment.** A unit may span several segments (`Segment.unit`); the judge is shown
   every segment of the unit, in order, each with its tags, so n is units, as the claim criteria's per-unit
   denominator is. The issue's "segment of a given unit" is read as the unit's own text.
4. **The unit's evidence is a `JudgeEvidence`** (`unit_judge_evidence`): the cell's subject and case material, and as
   its artifact the unit's segments rendered with their tags. Its call is the dim's ordinary rubric call
   (`JudgeService.dimension_request`) over that evidence, worded as a document (`JudgedArtifact.DOCUMENT`) whatever the
   kind, since a unit is text read against case material, never a transcript. So the criterion, config id and label
   key are a rubric dim's, and an authored judge case over the same evidence asks the same call (Ask 4).
5. **Inside the rubric dims' phase, under its one hold.** The unit calls are built with the dims' calls
   (`judge_requests(..., units=)`), priced into the phase's ceiling (`_judging_ceiling`), sent with the same
   concurrency and recorded on the same cut-off/deadline paths. N units multiply the hold, so the run's cost cap holds
   the whole phase before the first call (the issue's spend concern). The launch's call floor is unchanged: it prices
   calls every judged result is bound to make, and a cell with no units makes no unit call.
6. **Stored on the result, `EvalResult.unit_scores`** (core v15.37): per unit dim, the cut it was judged under, the
   judge config id, and one `UnitScore` per unit (its `RubricScore`, or why it has none: `cannot_tell` or `error`).
   The cell's claim evidence is stored on its trace (`EvalTrace.claim_evidence`, unchanged) when a unit dim was judged,
   so what each unit's judge read is kept.
7. **Readings, computed on read, never stored:** `<dim>` (ranked, higher better: units passing / units scored) and
   `<dim>_units` (a diagnostic, the n). A unit whose call failed loses the cell's reading (`unit_lost`, a null row
   counted apart, as a claim loss is); units the judge could not tell are out of the denominator, and a cell all of
   whose units it could not tell is a `judge_cannot_tell` null row; a cell with no unit has no row at all.
8. **A row marker of its own, `ScoreRecord.unit_dim`**, never `instrument`: every `instrument` reader means a claim
   criterion (its unit noun, its claim check, its web counts). `describe_judged_reading` dispatches on it.
9. **A boundary unit dimension is refused** (coordinator, 2026-12-16), wherever a template is admitted, since every
   admission builds the template through its model's validator: a unit dimension's rate is ranked as a capability
   and nothing reads its axis, so a boundary one would be read as a gain. Refusing is reversible: a later minor can
   admit one once there is a design for it. Holding a unit rate as a guardrail is that design, and no one has asked
   for it yet.

**Out of scope, said so:** re-judging a unit dim's failed units, the judge-repeat / second-judge / temperature / drift
lenses over unit dims, the quick path, freezing judge cases from a stored result's units and rating a unit through
`rate_result` (calibration is through authored judge cases), a unit noun for its reader name, pooling refusal across
two segmentations (the cut is recorded on each `UnitDimScores` for it).

## Build Chunks

### Chunk 01: the declaration and the stored shape

- `packages/evals/src/threetears/evals/schema/models.py`: `EvalTemplate.unit_rubric` (pass_fail only; names unique
  across rubric, claim criteria and the readings each owns); `UnitScore`, `UnitDimScores`, `EvalResult.unit_scores`.
- `packages/evals/src/threetears/evals/schema/versioning.py`: durable v17.18, core v15.37 (renumbered from 17.17 and 15.35, which sibling branches landing first take).
- Tests: the template refuses an ordinal unit dim and a shared name; a result refuses a unit score of another dim,
  units out of order, a unit with both a score and an error; pins.

### Chunk 02: the unit's evidence and its readings

- `packages/evals/src/threetears/evals/kernel/unit_rubric.py` (new): `unit_judge_evidence`, `unit_dim_readings`,
  `projected_unit_dim_readings`, `describe_unit_dim_reading`, the `unit_lost` outcome.
- Tests: rendering with tags; rate, n, no-unit cell, lost and cannot-tell cells.

### Chunk 03: judged in the dims' phase

- `packages/evals/src/threetears/evals/run/judge_service.py`: `JudgeRequest.unit`, `JudgeService.unit_requests` (taking
  each unit's `JudgeEvidence` by index, so the public surface names no claim-evidence shape as a parameter).
- `packages/evals/src/threetears/evals/run/runner.py`: `judge_requests`/`judge_dims`/`_judging_ceiling` with `units`;
  `_JudgePhase.units`; `_judge_record` splits the unit calls into `unit_scores`; claim evidence required and stored.
- `packages/evals/src/threetears/evals/run/launch.py`, `packages/evals/src/threetears/evals/run/authoring.py`: unit dims' judge configs and declarations.
- Tests: one call per unit with its segment and tags; the hold prices every unit call; a cell with no units asks
  none; a failed unit call is the unit's, never a judge error.

### Chunk 04: reported and ranked

- `packages/evals/src/threetears/evals/analysis/reporting.py` rows;
  `packages/evals/src/threetears/evals/kernel/claims/readings.py` `describe_judged_reading` dispatch;
  `packages/evals/src/threetears/evals/analysis/bundle/cell_reads.py`, `packages/evals/src/threetears/evals/analysis/bundle/comparisons.py`,
  `packages/evals/src/threetears/evals/analysis/bundle/bars.py`; `packages/evals/src/threetears/evals/analysis/agreement.py` unit judge keys;
  `packages/evals/src/threetears/evals/analysis/judge_profiles.py`; `packages/evals/src/threetears/evals/kernel/result_reading.py`;
  `packages/evals/src/threetears/evals/analysis/bundle/evidence.py`; bundle schema `JudgedMeasure.unit_dim`, `JudgedArm.n_units`,
  `n_unit_lost`.
- Tests: a campaign's bundle carries the rate with its n, ranks it, withholds it on differential loss.

### Chunk 05: calibrated through judge cases

- `packages/evals/src/threetears/evals/run/judge_kind.py` `author_judge_case` names a unit dim; a trial of it asks the run's unit call.
- Tests: an authored case over `unit_judge_evidence` has the run's label key and config id.

### Chunk 06: docs, CHANGELOG, API surface

- `CHANGELOG.md` `## Unreleased`; `packages/evals/api/surface.json`; `packages/evals/docs/judges-and-calibration.md`
  (Step 3b: where a rubric dimension's author reads, rather than `concepts.md`); `Segment.tags`'s description.
