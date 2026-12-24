---
artifact: build-plan
version: 1
scope: evals-aa-replicate-842
branch: evals/aa-replicate-842
base: evals/main
partition: "One builder in the worktree .claude/wt/aa-replicate-842, cut at f0b07a983; each chunk one commit. The main session runs the Critic, the declared suites and the merge into evals/main."
last_validated: 2026-12-15
lifecycle: completed
archived: 2026-12-15
maintained: false
---

> **Archived — no longer maintained.** This plan records what was built, not what will be. Do not edit it to reflect later changes; write those where they are true.

# Build plan: an A/A control inside a campaign — a declared replicate and the A/A check (#842, judges C1)

## Goals

**Response taken:** Proceed, citing #842 (brought current 2026-11-15) and `design-judges.md` §4 (revision 3.1), with
the issue's coordinator override (2026-11-14) in place of §4.1 item 1 and §9.2's identity step: no `IDENTITY_VERSION`
bump; absent `replicate` is the first set-up.

**Problem:** a campaign cannot hold an A/A control. `sweep_launch` refuses two arms that set every setting alike, and
two runs of one variant under one rig pool into one cell, so the control run twice merges into the control. Discodon's
Kairo campaign (pacepace/discodon#1812) needs the A/A arm inside the campaign, read as a check of the rig.

**Success (the issue's Done when):**
1. A campaign with arms A, A run twice (replicate 2) and B holds three cells; A against its replicate is read as the A/A
   check, A against B as the question.
2. Every new run records `replicate`; a stored run with none reads as replicate 1; no stored identity or golden key
   moves (`test_identity_golden_keys.py` unchanged).
3. A separated A/A sets the covered `improved` contrasts aside with `identical_arms_separated`; a quiet A/A raises no
   caveat.
4. Undeclared identical arms are still refused, the remedy naming `replicate`.
5. No public name contains "null".
6. `tests/test_simulated_aa_check.py` passes its rows (§4.3).

**Prerequisites checked (2026-12-15, at f0b07a983):** `Check` exists in `analysis/checks.py` (not
`kernel/evidence_tiers.py`) with the rig fields B0 named (`delta`, `interval`, `p_adjusted`, `reading`,
`covers_arms`, `state`); the shared states are `schema/reading_states.py` (`identical_arms_separated`, `not_recorded`,
`replayed`, `identity_unrecorded`); the bundle carries `checks` (rig) and the report input's `Contrast` carries `aa`
and `state`, none filled; `first_screen.py` ranks `identical_arms_separated` at 2 and `caveats.py` maps it to
`repair_rig`. `paired_equivalence` (`analysis/stats.py`), `Sweepable.no_rig_coordinate`, `LaunchRequest`, `SweepArm`,
`sweep_launch` and `Eval` exist as the design assumes. #1195 step 2 (engine coordinates as `Sweepable` entries) is not
built; the replicate is declared as a `Sweepable` entry regardless, needing no split function.

**Existing "replicate" in the code:** a simulation's Monte Carlo draws (`significance.py`, `claim_read.py`) and
"best-replicated" for repeat depth (`kernel/campaign.py`, `bundle/schema.py`). None is an identifier a host sets; the
new coordinate's docstrings say it is a declared second set-up, never a repeat (`k_runs`) or a draw.

**Decisions (mine, flagged for the boundary review):**
1. **Flag name `Sweepable.no_confound`** (prose, the mirror of `no_rig_coordinate`): an apparatus input that is a
   coordinate of the rig, entering the class id only where a run recorded it (its blank is its first level), and that
   no confound scan, coverage row, divergence, aliasing read or bisection names. The design calls for the flag and
   names none. *Owner to confirm the name.*
2. **`host_declarations_digest` leaves a `no_confound` declaration out**: the partition it makes is carried wholly by
   the runs (evidence), so adding the core `replicate` moves no stored bundle fingerprint and no stored analysis
   reads "the host changed its declarations".
3. **`CELL_MODEL_VERSION` stays 17**: the coordinate is additive (no stored cell moves), as identity's additive rule.
4. **The replicate runs are held out of every arm reading** at assembly and read only by the A/A check (Q6: a replicate
   never pools into the control; IA M1: one cell per reading). The arm's figures are its first set-up's.
5. **Recorded on `EvalRun.apparatus_settings["replicate"]`** (design §4.4), always, 1 unless the launch said otherwise;
   the context digest leaves out `replicate: 1`, so a first set-up keys as every run did before. A resumed run carries
   its replicate back through `LaunchRequest.replicate`, never as a host apparatus setting.
6. **One Holm family per pair over every aspect** (design C-8). *Ruled by the owner, 2026-12-15*, replacing the
   per-aspect Holm with each aspect at α over the aspects that this plan first built. The one place every aspect's
   readings meet is `assemble_aspects` in
   `packages/evals/src/threetears/evals/analysis/bundle/assemble.py`: each aspect is assembled with its pairs tested and
   uncorrected (`aa_pairs`), and `aa_checks` in `packages/evals/src/threetears/evals/analysis/aa_check.py` groups the
   pairs by arm and set-up across aspects and corrects each group once through `identical_arms_family`
   (`packages/evals/src/threetears/evals/analysis/bundle/comparisons.py`), the step the contrasts' families use. The
   contrasts keep their per-aspect families. An aspect assembled alone (`assemble_context_bundle`) holds its checks
   only where the campaign has one aspect, since otherwise the family is not its own; the campaign bundle's aspects
   always hold them (`packages/evals/src/threetears/evals/analysis/service.py` assembles through `assemble_aspects`).
7. **A replicate with nothing to be read against** is one `insufficient` check. *Ruled by the owner, 2026-12-15*:
   reason `split` on coordinate `rig` where the arm has first set-ups but none under the replicate's context, and
   reason `not_recorded` where the arm has no first set-up. Both rows are in design-judges §4.2 (revision 3.2).
8. **One owner for comparing recorded settings** (review, rev-20261215T114253Z-ec8fd39b): `comparable_settings` (the
   replicate left out at 1) and `first_setup_settings` (left out whatever it is) in `packages/evals/src/threetears/evals/schema/models.py`; the context
   digest, a schedule's boundary, the price lens, the detectable-effects lens, a resumed launch, the A/A check's
   context and a launch's apparatus settings all read through them. `HostProfile.kind_seats` holds a `no_confound`
   coordinate seated on every kind, the one predicate the profile's seat check and the reader conformance kit read.

**Out of scope:** #1517 (a pre-run control declared by coordinate; C1 leaves room: the replicate is a plain coordinate
on the launch, the arm and the stored run, so a declaration by coordinate can name it). A clause requiring an A/A; any
first-screen line (S5b); E1's interplay of the set-aside with other reasons beyond what §4.2 states.

## Build Chunks

### Chunk 01: the replicate coordinate — declared, launched, recorded, and its own cell

- `packages/evals/src/threetears/evals/kernel/host/sweepables.py`: `Sweepable.no_confound`; validation; the core `replicate` declaration;
  `SweepableRegistry.rig_dimensions` excludes it, a read of the flagged ones beside it.
- `packages/evals/src/threetears/evals/run/launch.py`: `start_run`/`admit_launch`/`_admit_run`/`admit_resumed_run` and `LaunchRequest.replicate`; `launch_run`
  records it on the run's `apparatus_settings`.
- `packages/evals/src/threetears/evals/kernel/identity.py`: the context digest leaves out `replicate: 1`.
- `packages/evals/src/threetears/evals/analysis/bundle/design.py`, `packages/evals/src/threetears/evals/analysis/bundle/observations.py`: the class reads the replicate where above 1;
  `packages/evals/src/threetears/evals/analysis/bundle/schema.py` digest rule (Decision 2); the bisection skips it.
- Tests: golden keys unchanged; a launched run records replicate 1 and keys as before; replicate 2 moves the context and
  the class; three cells for A, A×2, B; refused as a host apparatus setting.

### Chunk 02: the doors — a sweep's arm and the refusal's remedy

- `packages/evals/src/threetears/evals/ops/sweeps.py` `SweepArm.replicate`, `packages/evals/src/threetears/evals/kernel/campaign.py` `SweepArmArguments.replicate` (core minor 15.34); the
  identical-arm refusal names `replicate`.
- Descoped from this chunk, said so: `packages/evals/src/threetears/evals/quick/contract.py` `Eval(replicate_control=True)` (the quick path keys its
  summaries, continuation and per-arm cap share by arm, so a second set-up of the control is a change of its own) and
  `packages/evals/src/threetears/evals/ops/runs.py` `run_launch` (no design door names it; `start_run(replicate=...)` is the engine's).

### Chunk 03: the arm reads its first set-up; the A/A check reads the rest

- `packages/evals/src/threetears/evals/analysis/bundle/assemble.py`: runs above replicate 1 are held out of every lens and handed to the A/A check, their
  results read and digested as every member's are.
- `packages/evals/src/threetears/evals/analysis/bundle/comparisons.py` `identical_arms_readings` and
  `identical_arms_family`: the two set-ups on every reading the contrasts read, through `_compare`, two-sided, and
  every reading of a pair on every aspect corrected once through `_corrected_family` (Decision 6, as ruled).
- `packages/evals/src/threetears/evals/analysis/bundle/assemble.py` `assemble_aspects` and
  `packages/evals/src/threetears/evals/analysis/service.py`: a campaign's aspects assembled together, the one place the
  A/A family is corrected.
- `packages/evals/src/threetears/evals/analysis/aa_check.py` (new): `met` only by `paired_equivalence` at a declared margin; `undecided`; `not_met` with
  `identical_arms_separated`; `insufficient` with `not_recorded` (another launch group) or `identity_unrecorded`;
  `not available`, `replayed`; filled into the bundle's `checks`.
- `packages/evals/tests/test_aa_check.py`, `packages/evals/tests/test_simulated_aa_check.py` (§4.3 rows).

### Chunk 04: a separated A/A sets the covered improvements aside

- `packages/evals/src/threetears/evals/analysis/report_input_build.py`: each contrast's `aa` and, where the check is `not_met`, `state` set aside with
  `identical_arms_separated` on a covered `improved` contrast; the caveat follows from `from_states`; a quiet check
  raises none.

### Chunk 05: docs, CHANGELOG, API surface

- `CHANGELOG.md` `## Unreleased`; the surface snapshot `packages/evals/api/surface.json`; `packages/evals/docs/concepts.md`,
  `packages/evals/docs/design.md` and the generated `packages/evals/docs/reference.md`, where the cell rule and the
  launch arguments are described.
