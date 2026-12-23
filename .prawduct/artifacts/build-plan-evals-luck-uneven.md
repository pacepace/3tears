---
artifact: build-plan
version: 1
scope: evals-luck-uneven
branch: evals/luck-uneven
last_validated: 2026-12-23
---

# Build plan: the luck figure is withheld at one and a half times, and a check of some claims

## Goals

Three follow-ups to the luck report work (`build-plan-evals-report-luck.md`), each put to the owner with its
recommendation on 2026-12-23 and answered "Yes to all, including flaky test" (`.prawduct/owner-rulings.md`, that date,
"three follow-ups to the luck work"). They serve the owner's goal for this line: real evals with reports a decider can
trust.

- The luck figure read "likely" a little too often where one arm ran every case one and a half times as often as the
  other, the most uneven design still shown. It is withheld there.
- Three exemplar notes gave a reason the skill's own rule contradicts.
- A change to the runner, the engine or the store makes no certificate stale and can still move a count, and nothing
  short of the whole certification could check it.

Decided while building, each the durable choice:

- The rule is one comparison, "at one and a half times and past it", so two cases of twenty cut to one trial (also
  exactly one and a half) are withheld too, though that row read 10.3%, as even arms do. A rule that told them apart
  would need a second figure nobody has measured.
- Writing the owed test of code's own page showed it printed "no luck figure" with no reason where the written page
  gives one. The aspect page now says why under its table; the campaign scorecard's cell does not, and folds the
  aspect's page beneath it.
- `--jobs` selects by `Shard.job`, the one name every shard and so every claim has exactly one of, and writes no
  certificate: a certificate holds every claim counted on one tree.

## Chunks

Review: one cumulative over the three (`cumulative-final`).

### Chunk 01: Withheld at one and a half times, and said on code's page

- `analysis/luck.py`: `luck_misled` withholds at `_LUCK_UNEVEN` and past it.
- `report/aspect/contrasts.py`, `report/keys/luck.py`: a line under the contrasts table says why a row holds no figure.
- Tests: the boundary both ways; a bundle stored before a comparison carried its counts; code's page; a cost read
  under several rigs.
- The certificate is written again: `luck.py` is a counted file.

Done when: each new test fails under the mutation it names in the change record, and the certification holds.

### Chunk 02: The exemplar notes

- `skill/exemplars/r1`, `r2`, `r3`: no table because the call compares no two arms, never because there is no control.
- `PROMOTIONS.toml`: the new skill's entry, unmeasured.

Done when: the skill ledger test passes.

### Chunk 03: A check of the claims some jobs count

- `tests/stats_certificate.py`: `chosen`, `verdicts`; `scripts/certify_stats.py`: `--jobs`.
- `docs/testing.md`, `CHANGELOG.md`.

Done when: the command's tests pass and one small job has run on the pool.

## Status

- 2026-12-23: all three built on `evals/luck-uneven`, off `evals/main` 425550287.
