---
artifact: build-plan
version: 1
scope: evals-claims-nominate-1587
branch: evals/claims-nominate-1587
base: evals/main
working-branches: []
last_validated: 2026-12-18
governed_by:
  - artifact: project-preferences
    dispositions:
      - "a failure reaches the caller or is recorded (docs/exceptions.md) → conforms: no new handler; a refused state raises ValueError by name"
      - "leading underscores are a stability contract → conforms: tests reach the nomination through WebBudget, grade_cell/WebChecker.check and GradedClaim"
      - "lockstep family versions; API growth ships in a MINOR → conforms: no version bump (work PRs never bump)"
      - "a schema minor is shipped once a consumer pins a commit that writes it → conforms: the new field and the new nominated_by value go in core minor 15.39; nothing shipped is reshaped"
partition: "serial, one builder in .claude/wt/evals-claims-nominate-1587 cut at origin/evals/main (a70ca5345); one commit per chunk; the coordinating session reviews, integrates into integrate/discodon-search-extract and tags for the Discodon pin"
---

# Build plan: nominating uncited, undoubted claims for the web check (#1587)

## Goals

**Response taken:** Proceed, citing #1587 ask 2 (filed by the Discodon consumer session; it blocks Discodon as of
2026-12-18, figures in the issue's comment of that date). Ask 1 (the undetermined share split by cause) is Chunk 02,
after the pin.

**The problem.** A world claim no case evidence bears on and that the judge does not doubt reads `unverifiable` and is
never searched: `truth_verdict` nominates only `not citations and suspect`. On Discodon v2.45.8 the no-key arm decides
91 of 135 true controls (67%); 31 of the 44 undecided were never searched, and even every searched claim decided would
reach 104 of 135 (77%). Discodon's gate needs 75%.

**Success.** (1) A criterion can opt in, on its `WebBudget`, to nominate every world claim that restates nothing and
that no case evidence bears on, up to the cell's cap, doubted ones first. (2) Such a claim is graded by the web as a
doubted one is (`true_ungrounded`, `contradicted`, or `unverifiable`) and stored with its own `nominated_by` value. (3)
A criterion that does not opt in grades, stores and fingerprints exactly as today. (4) An opted-in criterion has a new
fingerprint, so its runs never pool with today's. (5) A grade stored before the change loads and reads as it did.

**Decisions (mine, flagged for the boundary review; the consumer agreed to a new value and a moved fingerprint):**

1. **The opt-in is `WebBudget.nominate: Literal["doubted", "uncited"] = "doubted"`**, left out of the dump at its
   default (`exclude_if`), so every criterion declared today keeps its `web_definition` digest and fingerprint.
   `uncited` adds every claim with no case citation (cited for or against, before precedence) that the judge did not
   doubt. A claim with case evidence is never nominated: the web never overrules case evidence.
2. **The new value is `nominated_by="criterion"`**: the criterion's budget nominated it, not the judge. `judge` still
   means `suspect`; `criterion` means not suspect and no truth citation. `GradedClaim`'s validator holds both.
3. **Doubted first, then the rest, each tier spread across units** (#1554's `web_order`): the cap is spent on the
   judge's nominations in the spread order, and what is left on the criterion's, in the spread order, counting the
   doubted checks already taken as each unit's turns. A finished lost step continues in the same order. The rule joins
   `_ORDER_RULE`'s text only through the budget dump (the dump differs only when `nominate` is `uncited`), so a
   default criterion's digest does not move.
4. **The web step's prompts are unchanged** where they are neutral about who doubted the claim; if a prompt tells the
   model the claim is doubted, the `uncited` tier gets its own wording, which is in the definition only when the
   criterion opts in. The builder reports which.
5. **Re-grades and repeats nominate as the first grade did**, read from the criterion's budget (`grading.py`
   `nominated`, `repeat.py`), so a stored opted-in grade re-reads its stored checks and a default one is unchanged.
6. **Readings are unchanged in formula**: `web_skipped`, `web_units` and the shares count every nominated claim
   whoever nominated it. Splitting by cause is ask 1 (Chunk 02).
7. **#1553's post-run re-check is not the place for ask 2**: it already re-checks every unverifiable claim, undoubted
   ones included, but as a separate reading beside the grade. Discodon's gate reads the arm's own grade, so the
   in-run opt-in is what raises it. The re-check is untouched.
8. **Core minor 15.39** carries the field and the widened `nominated_by` Literal (MIGRATIONS.toml, the schema pins,
   `api/surface.json`, CHANGELOG).

## Chunk 01: nominate uncited claims, opt-in (#1587 ask 2)

- `packages/evals/src/threetears/evals/schema/models.py`: `WebBudget.nominate`; `GradedClaim.nominated_by` widened,
  its validator.
- `packages/evals/src/threetears/evals/kernel/claims/verification.py`: `truth_verdict` takes the criterion's
  nomination rule; `TruthVerdict.nominated_by` widened; the web outcome refusal holds for a claim neither rule
  nominates.
- `packages/evals/src/threetears/evals/kernel/claims/web.py`: the two-tier order; the definition.
- `packages/evals/src/threetears/evals/kernel/claims/grading.py`, `repeat.py`, and every other `truth_verdict` caller.
- `packages/evals/src/threetears/evals/schema/versioning.py` (15.39), `packages/evals/MIGRATIONS.toml`, pins,
  `packages/evals/api/surface.json`, generated docs, root `CHANGELOG.md` (the evals entry).
- Tests: an uncited undoubted claim is searched under `uncited` and never under the default; a cited claim is never
  searched under either; doubted claims take the cap first and the rest are spread; a default criterion's fingerprint
  equals today's (a pinned digest, not a recomputation); an `uncited` criterion's differs; a stored grade with
  `nominated_by="judge"` loads; `criterion` on a suspect claim, or `judge` on an undoubted one, is refused; a repeat of
  an opted-in grade re-reads its stored checks.
- Critic: mid-build (`chunk`), then integrated for the Discodon pin.

## Chunk 02: say why a claim is undetermined (#1587 ask 1)

Ordered before #1587 item 3 by the owner (2026-12-18, `.prawduct/owner-rulings.md`).

**The problem.** `<c>_undetermined` (asserted world claims neither true nor false) mixes claims the web searched and
could not settle with claims nobody searched. A reader of the no-key arm cannot tell how much of it more search would
reach. (The issue says `undetermined_share`; the reading that exists is the count `<c>_undetermined`, and this splits
that.)

**Design (mine, flagged for the boundary review):**

1. **Five diagnostics that add up to `<c>_undetermined`**, each a count of asserted world claims whose verdict is
   `unverifiable`, by one cause, checked in this order so each claim has one:
   - `<c>_undetermined_conflict`: case evidence both supports and contradicts it (`evidence_conflict`);
   - `<c>_undetermined_unsettled`: checked on the web, which did not settle it (`web` `checked`);
   - `<c>_undetermined_skipped`: nominated and not checked: past the cell's budget, the cost cap, the deadline, or no
     stored check to read (`web` `skipped_cap`, `web_unstored` included);
   - `<c>_undetermined_lost`: nominated and left undecided by a failed web step (`web` `lost`);
   - `<c>_undetermined_unsearched`: never sent to the web: nobody nominated it, or the criterion has no web budget
     (`web` `none`).
   Counts, not shares, as `<c>_undetermined` is: they sum over cells, and a share is a ratio the reader takes over the
   population they choose. Diagnostics (no better end). A conflict carries case citations, so it is never nominated:
   the order only makes the partition explicit.
2. **Stored on the tally as one optional record**, `ClaimTally.undetermined_causes: UndeterminedCauses | None` (the
   five counts), counted in `claim_tally` beside `asserted_true`, over every judge. None (left out) on a tally stored
   before it, so the five readings are absent there, never 0. The tally's validator holds that it needs
   `asserted_true` and that its parts sum to the asserted claims neither true nor contradicted. A restatement counts
   as `asserted_true` already counts it (by its own stored verdict and web state, which are its original's).
3. **No new calls; filled where a tally is counted.** A new run, a re-judge, a re-grade, or a re-measure that re-cuts
   the cell counts it. A plain re-measure keeps the stored tally (`packages/evals/src/threetears/evals/run/remeasure.py` re-reads only what a moved
   definition touches), so a stored run does not gain the split from it. [DECISION 2026-12-18, correcting the first
   draft, which assumed re-measure recounts: no backfill step. Discodon's opted-in arm takes a new fingerprint and
   never pools with stored runs, and Discodon computed the split for its stored passes itself. A re-measure step that
   recounts a tally lacking the record is the follow-up if a host asks; MIGRATIONS and the CHANGELOG say which actions
   fill it.] Nothing in a grade or a criterion's definition or fingerprint moves; a newly counted tally's bundle
   evidence fingerprint does, as it did when `asserted_true` arrived.
4. **Core minor 15.40, additive**: a 15.39 build reads a tally carrying it under its newer-minor tolerance, keeps it
   and writes it back. MIGRATIONS.toml, the versioning ledger, schema pins, `packages/evals/api/surface.json`, generated docs, the
   root CHANGELOG's evals entry.
5. `<c>_undetermined`'s description names its five parts; each part's description says what would move it (more
   budget reaches `skipped`; opting in to `uncited` reaches `unsearched`; neither reaches `unsettled` or `conflict`).

- Files: `packages/evals/src/threetears/evals/schema/models.py` (`UndeterminedCauses`, `ClaimTally`),
  `packages/evals/src/threetears/evals/kernel/claims/readings.py` (`_READINGS`, `claim_readings`, `claim_tally`), `packages/evals/src/threetears/evals/schema/versioning.py`,
  `packages/evals/MIGRATIONS.toml`, pins, `packages/evals/api/surface.json`, generated docs, `CHANGELOG.md`; whatever lists claim
  reading names (`packages/evals/src/threetears/evals/quick/claims.py`, golden reading lists).
- Tests: one cell holding one claim of each cause reads each count 1 and `undetermined` 5; a tally without the record
  reads none of the five and still reads `undetermined`; the validator refuses parts that do not sum, and the record
  without `asserted_true`; a hedged or attributed unverifiable claim counts in no part; a tally stored at 15.39 loads.
- Critic: `final` (the plan's last chunk then).

## Chunk 03: re-ask an uncited, undoubted claim against its key facts under `uncited` (#1587 item 3)

Ordered after ask 1 by the owner (2026-12-18, `.prawduct/owner-rulings.md`).

**The problem.** The re-ask gives a doubted claim (no citation, suspect) that names a key entity a second look against
that entity's key facts before the web decides it. Under `nominate = "uncited"`, a claim with no citation that the judge
did not doubt goes to the web with no such look, so a web page can confirm a claim that a key fact the judge did not
cite contradicts. It cannot arise in an arm with no key facts, so Discodon's keyed arm stays on `"doubted"` until this
lands.

**Design (mine, flagged for the boundary review):**

1. **Under `uncited`, the re-ask's doubted kind widens to every truth answer citing nothing that names a key entity**,
   the judge's doubt or not. The selection (`_names_subject` over the proposition and its restatements'), what it is
   shown, and how its answer is read are the doubted claim's: an answer citing evidence replaces the batch's and is
   graded from the case (so the web never checks it); one citing nothing leaves the batch's answer standing and the
   claim goes on to the web as `nominated_by="criterion"`. Under `doubted` nothing moves.
2. **The verifier takes the criterion's rule**: `ClaimVerifier(nominate=...)`, from `criterion.web.nominate` in
   `criterion_steps` (`doubted` where the criterion has no web budget, where an undoubted claim is never searched and
   so never confirmed by a page).
3. **Identity.** `verifier.definition` gains one entry naming the widened selection only under `uncited`, so a default
   criterion's verifier definition and fingerprint do not move (a pinned digest proves it). An opted-in criterion's
   fingerprint moves again: its cells graded at `.29`/`.30` never pool with this build's. No schema change, so no core
   or durable minor.
4. **Cost.** The re-ask stays one call per cell; its ceiling already prices every claim of the cell (`claims` at twice
   the cell's echo allowance) at the truth step's whole evidence, so the price ceiling does not move, contrary to the
   issue comment's expectation. What moves is the call's frequency (a keyed `uncited` cell now makes it far more
   often) and its share of the truth step's repair budget (`max_items_per_cell`): more items asked can exhaust it and
   lose the cell as `ClaimGradingFailed` where it did not before. The CHANGELOG says both.
5. **The prompt is unchanged**: `_REASK_SYSTEM`, `_REASK_RULES` and `_REASK_TEMPLATE` say nothing of doubt. Only
   `_REASK_RULE`'s identity text and the docstrings name the doubted kind.
6. **Docs drop the limit**: `WebBudget.nominate`'s description and the CHANGELOG's `Limit:` line are replaced by the
   behaviour; the module docstring's re-ask section names the widened kind.

**Owed, rides this commit** (Chunk 02's verify review, observation on rev 95613e0c): MIGRATIONS 15.40, the versioning
ledger and `web_skipped_criterion`'s description say a tally stored before 15.40 reads 0 "which is true: no criterion
nominated before 15.39"; a tally a 15.39 build stored under `uncited` may hold criterion nominations left unchecked,
which it reads as 0 and its skipped-claims caveat counts as doubted. Bound the statement to what is true.

- Files: `packages/evals/src/threetears/evals/kernel/claims/verification.py` (`ClaimVerifier`, `_reask`, the module
  docstring, a new rule constant), `packages/evals/src/threetears/evals/kernel/claims/grading.py` (`criterion_steps`),
  `packages/evals/src/threetears/evals/schema/models.py` (`WebBudget.nominate` and `web_skipped_criterion`
  descriptions), `packages/evals/MIGRATIONS.toml`, `packages/evals/src/threetears/evals/schema/versioning.py`,
  generated docs, `CHANGELOG.md`.
- Tests: under `uncited`, an uncited undoubted claim naming a key entity whose re-ask cites a contradicting fact reads
  `contradicted` from the case and is never searched; one whose re-ask cites nothing is searched as `criterion`; under
  `doubted` the same claim is not re-asked (no re-ask call in a cell with no doubted claim or conflict); a default
  criterion's verifier definition equals today's pinned digest; an `uncited` one's differs.
- Critic: `final` (the plan's last chunk), then integrated for the Discodon pin.

## Chunk 04: a host's claim reader sees each claim's web check (#1603)

Added to this PR by the owner (2026-12-18: "build 1603 as part of the 1597 PR").

**The ask.** Discodon asks for a reading beside `<criterion>_confirmed_share` of confirmed / (listed − `skipped_cap`):
the share confirmed among the claims the grader got to check, so the claims past `max_checked_per_cell` stop pulling
the share down, and an arm that says more specific things stops reading worse for it. `run_remeasure` should fill it
for finished runs at no spend. The issue also asks what `_confirmed_share`, `_undetermined` and `_undetermined_share`
each count, since one session's claim count derived from them came to 225.

**What each one counts (read from the code, 2026-12-18).** `_confirmed_share` and `_undetermined_share` are not the
engine's: Discodon's claim reader (`discodon/evals/kinds/persona/claim_verdicts.py`) derives them per cell over its
asserted *specific* world claims, and holds both back on a cell whose extraction dropped such an item. The engine's
`<c>_undetermined` is a count over every asserted world claim, specific or not, and is never held back for drops. They
share no denominator, so a count derived as `_undetermined` / `_undetermined_share` counts each non-specific
undetermined claim in the numerator and not in the share's population, and comes out too large. Read over an arm,
both are means of per-cell values, which dividing one by the other cannot turn back into a count.

**Design (mine, flagged for the boundary review):**

1. **The reading is the host's, beside the host's confirmed share.** Built as an engine reading over the tally, it
   would count every asserted world claim and would sit beside a share over the specific ones: the very disagreement
   the issue asks to settle first. The host's reader already holds the population, so it gets the one fact it lacks.
2. **`ViewedClaim.web`**, the claim's stored web state (`checked`, `skipped_cap`, `lost`, `none`; a restatement reads its
   original's, as `GradedClaim.web` does), copied by `claim_view`. It is added at the end with a default of `none`,
   so a view a host builds in its own tests still constructs. The view is not stored: no schema change.
3. **A re-measure fills it at no spend**: a measure a run never recorded reads as moved, and a moved derived reading is
   read again from the stored grade through the host's reader
   (`packages/evals/src/threetears/evals/run/remeasure.py`). `GradedClaim.web` is on every
   stored grade (a grade from before the web check reads `none`).
4. **The launch's synthetic world claim reads `skipped_cap`**, so a reader dividing by the claims the web checked or
   left alone fails at launch, by name, on a cell whose every claim went unchecked, not on a paid cell.
5. **Which web states leave the denominator is the host's call**, stated in its measure's definition. The ask names
   `skipped_cap`; a `lost` claim was not checked either, but a re-judge reaches it, so leaving it in keeps a failed
   step visible. The issue comment says so and gives the reader as a specimen.

- Files: `packages/evals/src/threetears/evals/kernel/host/measures.py` (`ViewedClaim.web`, the `ClaimReader`
  comment), `packages/evals/src/threetears/evals/kernel/claims/derived.py` (`claim_view`, the synthetic world claim),
  `CHANGELOG.md`, `.prawduct/changes/evals-claims-nominate-1587.md`.
- Tests (`packages/evals/tests/test_claim_derived_readings.py`): the view carries each world claim's web state; launch
  refuses a reader that divides by the claims checked and reads a guarded one; a re-measure reads a newly declared
  host reading of the web state from the stored grade, calling no model.
- Critic: `final` over this chunk.

## Verification

Evals package tests touched plus `tests/enforcement/` (ruling 2026-12-15), `lint.sh`, `typecheck.sh`, and
`test_stats_certificate.py`; a re-certification only if a `DECIDES` file moved.
