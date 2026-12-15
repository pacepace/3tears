---
artifact: build-plan
version: 1
scope: evals-primary-readings-1551
branch: evals/primary-readings-1551
base: evals/main
partition: "One builder in the worktree .claude/wt/evals-primary-readings-1551, cut at a69f48d273; each chunk one commit. The coordinating session integrates and lands."
last_validated: 2026-12-15
---

# Build plan: declare primary readings to scope a decision's comparison family (#1551)

## Goals

**Response taken:** Proceed, citing #1551 (filed by the Discodon consumer session).

**Problem:** a declared aspect's multiple-comparison family is every contrast × every directed reading on an asked merit
axis, plus the capability judged dimensions and the pass rate, all under Holm (`analysis/bundle/comparisons.py`
`multiple_comparisons`). `merit_axes` scopes only by axis, and the quick path's `measure_order[0]` primary is not a
host's declaration. Two candidates × 28 readings is 56 comparisons, intervals of about ±35 points at 20 cases, where a
pre-registered single reading would separate.

**Success (the issue's Ask):**
1. `AspectDesign.primary_readings`: a declared list, pre-registered, timed against the aspect's first result the way its
   bars are, and named in `reading_scope.late_criteria` when set after it.
2. With primary readings declared, the aspect's decision family (`multiple_comparisons.families`) is exactly the primary
   readings, corrected together.
3. Every other reading the question's axes cover is reported as exploratory, in a family of its own with its own
   correction, never in the decision family.

**Decisions (mine, flagged for the boundary review):**
1. **No primary readings declared reads exactly as before.** The field defaults empty and is left out of the stored
   design while empty, so a campaign stated without it is stored, fingerprinted and read byte for byte as before; every
   path in `multiple_comparisons`, `reading_scope` and `late_criteria` is the unchanged one, and the new bundle fields
   (`MultipleComparisons.exploratory`, `ComparisonFamily.primary_readings`) are left out while unset. Bundle shape stays
   66 (additive, unmoved by an empty declaration, as `primary`/`lean` and #842 were).
2. **Where the exploratory readings live: `MultipleComparisons.exploratory`, never in `families`.** Every reader that
   decides anything (verdicts, the first screen, the answer, caveats, floors, gates, the report input's contrast
   families) reads `families`, so the decision cannot consult an exploratory reading by construction rather than by
   each reader remembering to skip a flag. The aspect page renders the exploratory family as its own table, after the
   decision table, with its own disclosure.
3. **The exploratory family's correction: Holm over the exploratory readings alone, at the same α**, through
   `_corrected_family` (the step every family is corrected by; `ComparisonFamily.correction` is `holm`). Why: it keeps
   one correction method in the package and in the statistics certificate's claims; it holds the family-wise error
   over the exploratory readings, so a reader scanning dozens of leads is not handed a chance difference as one; and it
   is separate, so the leads never dilute the decision family. Rejected: no correction (the issue asks for one), and
   Benjamini-Hochberg (an FDR method is a fair fit for screening, but it is a second correction with its own intervals
   and certificate claims, a change of its own).
4. **The pass rate joins the decision family only when named** (`passed`). With primary readings declared the decision
   family is exactly what was declared; an unnamed pass rate is read in the exploratory family. The aspect's pass-rate
   reading against the margin (`campaign_readings`, floors) reads `floor_contrasts` as before and is not this family.
5. **Primary readings apply only under an asked question.** A create or update naming them on an aspect of a campaign
   that asks no question is refused, as `merit_axes` is (they scope the question's family). At analysis, a stored design
   whose question was withdrawn reads the exploratory no-question family as before.
6. **Names:** a measure by its key, a goal-state check by its verbatim text (as a bar or floor names one), a judged
   dimension by its name, `passed` for the overall pass rate. The declaration gate refuses a name that is not a
   reading a family on the aspect's asked axes could hold: unknown, no better end, text or categorical, a per-label
   classifier statistic, a guardrail (a measure declared one, a boundary dimension), or off the asked axes; the
   refusal lists every name offered. Each name at most once, none blank.
7. **Late timing is the bars'**: each primary reading is a `LateCriterion` of the new kind `primary_reading` (name = the
   reading as declared), timed at the aspect's `asked_at`, listed after the bars. Disclosed, never enforced (owner
   2026-10-21/23): a late declaration still scopes the family, as a late bar is still read.
8. **The A/A check is unchanged**: it reads every reading the contrasts read; the decision and exploratory families
   together are exactly the readings it read before, so its family does not move.
9. **The quick path is unchanged**: `_question_primary` (`measure_order[0]` on a re-readable family) applies only where
   no primary readings are declared; a quick-path `Eval` declares none.
10. **The report input is unchanged**: its contrast families are the decision family; the exploratory readings are in
    the bundle (MCP `analysis_context`) and on the aspect page. `reading_scope.exploratory_measures` and
    `exploratory_dimensions` name the readings outside the primary ones, so the page's "Unasked readings" and the
    report input's `exploratory_measures` label them as they label off-axis readings.
11. **Durable minor 17.17** for the stored field (additive; a 17.16 build keeps it opaquely and reads the family as
    before). Integration renumbers if a sibling takes 17.17 first.

**Out of scope:** a quick-path `Eval(primary_readings=...)`; a second correction method; the campaign-level aspect
readings (`campaign_readings`), which read the pass rate on their own family per candidate.

## Build Chunks

### Chunk 01: the field, its validation and its doors

- `packages/evals/src/threetears/evals/kernel/declaration.py`: `AspectDesign.primary_readings` (blank and repeated
  names refused); `_refuse_unread_primary_readings` in `refuse_an_undeclarable_design`.
- `packages/evals/src/threetears/evals/analysis/campaigns.py`: refused on a campaign asking no question.
- `packages/evals/src/threetears/evals/ops/analysis.py` `ASPECTS_DESCRIPTION`: the MCP `aspects.design` names it.
- `packages/evals/src/threetears/evals/schema/versioning.py`: durable 17.17; durable pins.
- Tests: refused names, no-question refusal, stored without it byte for byte.

### Chunk 02: the decision family, the exploratory family, the labels and the late criterion

- `packages/evals/src/threetears/evals/analysis/bundle/comparisons.py`: `multiple_comparisons` splits the asked readings
  into the decision family (the primary readings) and the exploratory family, each corrected on its own;
  `reading_scope` labels the rest exploratory.
- `packages/evals/src/threetears/evals/analysis/bundle/schema.py`: `MultipleComparisons.exploratory`,
  `ComparisonFamily.primary_readings`, `LateCriterion` kind `primary_reading`, `late_criteria` times it as a bar.
- Every reader of a late criterion's kind (`report/campaign/provenance.py` and the rest a grep finds).
- Tests: `packages/evals/tests/test_primary_readings.py`.

### Chunk 03: the page, docs, CHANGELOG, MIGRATIONS, API surface

- `packages/evals/src/threetears/evals/analysis/report/aspect/contrasts.py`: the exploratory family's table and note.
- `CHANGELOG.md`, `packages/evals/MIGRATIONS.toml`, `packages/evals/docs/*`, `packages/evals/api/surface.json`.

Critic mode: one `cumulative` review at the end.
