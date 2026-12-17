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
    before). Integration may renumber it only while no consumer pin or `discodon-*` tag carries a commit that writes
    17.17; once one does, 17.17 is shipped as it stands and a sibling arriving later takes the next minor (learnings:
    a minor is shipped once any consumer pins a commit that writes it).
12. **The statistics certificate is left stale on this branch, by instruction.** `analysis/bundle/comparisons.py` is
    a `DECIDES` file, so `test_stats_certificate.py::test_the_certificate_is_current` fails here (223 claims, that
    file alone). The coordinating session re-certifies (`packages/evals/scripts/certify_stats.py`) when it lands the
    evals line, before any tag or consumer pin; this branch does not.
13. **Every comparison the bundle states is enumerated through one accessor.** `MultipleComparisons.stated_families()`
    yields the decision family and then the exploratory one, for what states or explains a comparison (the page's
    number forms and number sets, the confound catalog, the contrasts section's plan-of-looks and equivalence notes,
    the methods' uncarried and no-margin lists); a decider reads `families` alone. The one writer, the judge's
    re-score noise (`with_rescore_noise`), fills both families directly, since it rebuilds the model. `contrast_rows`
    stays on `families`: only the quick path reads it, and the quick path declares no primary readings. The campaign
    code page's per-aspect `compared` list (`PageForms.of_campaign`) reads `stated_families()` too: where a lead's
    intervals have no width its places come from its figures, and its change can need a decimal its levels do not
    (3.0 and 3.5 ms, a change of 0.5), so without the leads the code page would print it at other places than the
    aspect page.
14. **The measure rule is shared, not restated.** `kernel.declaration.family_measure` is the one predicate for which
    measures a question's family may hold; the family (`_family_readings`) and the primary-readings gate both read it.
15. **Primary readings set on a finished round: path C, the coordinator's call 2026-12-15, satisfying #1551's
    late-criteria ask.** A declaration is frozen once an aspect holds a run, and adoption takes an aspect whole, so a
    host that decides a finished round on its primary readings creates a campaign adopting it (`aspects_from`) with
    `primary_readings: {label: [...]}` beside it, mirroring `margins`: set on the adopted aspect's design, gated as a
    design is, and dated now in `Aspect.primary_readings_declared_at`; `late_criteria` times primary readings at that
    date, else `asked_at`. Only the primary readings read late; the adopted aspect keeps its times; the source
    campaign is untouched. Additive in 17.17, which no consumer pin carries (`discodon-search-extract.24` is 17.16).
    Rejected: re-declaring the aspect over the same runs (everything in it would read late), and re-dating the
    adopted aspect (it would hide that the readings were chosen after the data).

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
- Every reader of a late criterion's kind (`packages/evals/src/threetears/evals/analysis/report/campaign/provenance.py`
  and the rest a grep finds).
- Tests: `packages/evals/tests/test_primary_readings.py`.

### Chunk 03: the page, docs, CHANGELOG, MIGRATIONS, API surface

- `packages/evals/src/threetears/evals/analysis/report/aspect/contrasts.py`: the exploratory family's table and note.
- `CHANGELOG.md`, `packages/evals/MIGRATIONS.toml`, `packages/evals/docs/*`, `packages/evals/api/surface.json`.

Critic mode: one `cumulative` review at the end.
