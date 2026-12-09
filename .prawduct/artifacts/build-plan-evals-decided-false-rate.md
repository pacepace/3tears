---
artifact: build-plan
version: 1
scope: evals-decided-false-rate
branch: evals/decided-false-rate
base: evals/main
partition: "serial -- one chunk over readings.py, the counts model and their tests; one builder, no delegates"
last_validated: 2026-12-09
---

## Goals

**Level:** Proceed, citing it: pacepace/3tears#1399 as rewritten 2026-12-09, and the owner's rulings of 2026-12-03
(the truth objective) and 2026-12-09 (truth source; the decided false rate is displayed only, never ranked), recorded
in `.prawduct/owner-rulings.md`.

**Problem:** The owner's truth objective is "false ÷ (true + false), with true, false and undetermined shown beside
it". Today a claim criterion reads `false` (asserted contradicted) and `unverifiable` (every tag), has no true count,
and its `false_share` divides by every asserted claim, undetermined ones included, so an arm that strays where shared
evidence can't reach reads better.

**Success:**
- `<c>_true`: asserted world claims read `supported` or `true_ungrounded`. A diagnostic.
- `<c>_undetermined`: asserted world claims read neither true nor false (`unverifiable`). A diagnostic.
- `<c>_false_decided_share`: `false / (true + false)`, over asserted world claims. A diagnostic; absent (never 0)
  for a cell with no decided asserted claim.
- So `true + false + undetermined == asserted`, and the three counts and the rate share one population.
- A tally stored before the count existed reads none of the three, never a wrong value.

**Out of scope:** ranking `false_decided_share` (owner, 2026-12-09: displayed only, for now); the grounding counts
(#1466); any change to where truth comes from (none is needed: `run` never decides truth). No package version bump:
the evals line bumps at merge.

**Decisions:**
- [DECISION (inferred, flagged for the boundary): the three counts are over **asserted** claims, matching `false` and
  the rate's denominator. The issue's wording ("world claims read supported or true_ungrounded, beside false and
  unverifiable") would mix populations: `unverifiable` counts hedged and attributed claims and `false` does not, so
  the owner's "true=8, false=1, undetermined=3" would not add up to the claims the rate is over. `<c>_undetermined`
  is added for the same reason; `unverifiable` stays as it is | reversible: diagnostics only, nothing ranks | user can
  veto]
- [DECISION: one stored count, `ClaimJudgeCounts.asserted_true` (optional, default None, left out while None),
  folded into core minor 15.26, which no release has shipped (#1439 set the precedent of reshaping an unreleased
  minor). The tally holds no per-tag split of `unverifiable` or `true_ungrounded`, so the asserted true count cannot
  be derived from what is stored. A cell whose judge counts lack it carries none of the three readings; a re-measure
  that recounts the grade fills it | additive minor | user can veto]

## Chunks

### Chunk 01 -- the true count, the undetermined count and the decided false rate (#1399)

- `schema/models.py`: `ClaimJudgeCounts.asserted_true` (optional), nested by `_counts_nest`.
- `kernel/claims/readings.py`: `_counted` writes it; three `_ReadingSpec`s; `claim_readings` reads them, absent when
  any of the cell's judge counts lacks the field.
- `schema/versioning.py` 15.26 ledger line, `MIGRATIONS.toml` 15.26 note, `CHANGELOG.md`, core shape pins.
- Tests beside the `false_share` tests in `tests/test_claim_readings.py`: the baseline, a lie, a doubted detail, a cell
  with only unverifiable asserted claims (outside the rate's population), a tally stored without the count; and the
  nesting refusal in `tests/test_claim_schema.py`.

**Acceptance:** the issue's three checkboxes; the readings' unit tests and the core shape pins green.
**Critic mode:** final.
