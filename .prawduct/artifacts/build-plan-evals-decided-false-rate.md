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
- [DECISION (revised on the boundary review): one stored count, `ClaimTally.asserted_true` (optional, default None,
  left out while None), in core minor 15.27. Not folded into 15.26: no release shipped 15.26, but Discodon's pinned
  evals-line commit reads and writes it, and its `extra="forbid"` read would refuse the field. On the tally, not per
  judge, so a stored tally with no world claim still tells "counted none" from "counted before the field". The tally
  holds no per-tag split of `unverifiable` or `true_ungrounded`, so the asserted true count cannot be derived from
  what is stored. A tally without it carries none of the three readings until its cell is counted again (a re-judge,
  or a re-measure that re-cuts it) | additive minor | user can veto]

## Chunks

### Chunk 01 -- the true count, the undetermined count and the decided false rate (#1399)

- `packages/evals/src/threetears/evals/schema/models.py`: `ClaimTally.asserted_true` (optional), checked against its
  judges' counts.
- `packages/evals/src/threetears/evals/kernel/claims/readings.py`: `claim_tally` writes it; three reading specs;
  `claim_readings` reads them, absent when the tally lacks the field.
- `packages/evals/src/threetears/evals/schema/versioning.py` (15.27 ledger line), `packages/evals/MIGRATIONS.toml`,
  `CHANGELOG.md`, `packages/evals/tests/test_core_schema_pins.py`.
- Tests beside the `false_share` tests in `packages/evals/tests/test_claim_readings.py`: the baseline, a lie, a doubted
  detail, a cell with only unverifiable asserted claims (outside the rate's population), a tally stored without the
  count; and the refusals in `packages/evals/tests/test_claim_schema.py`.

**Acceptance:** the issue's three checkboxes; the readings' unit tests and the core shape pins green.
**Critic mode:** final.
