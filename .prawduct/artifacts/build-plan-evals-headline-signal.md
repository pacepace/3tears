---
artifact: build-plan
version: 1
scope: evals-headline-signal
branch: evals/headline-signal
base: evals/main
partition: "serial -- one chunk over the campaign lead and the bundle's unreported observations; one Opus builder, I integrate and review"
last_validated: 2026-12-10
---

## Goals

**Level:** Proceed, citing it: pacepace/3tears#1465 (stage:ready), the owner's 2026-12-09 ruling on item 2 (the same for
declared and exploratory campaigns) and the 2026-12-10 "Yes to all" in `.prawduct/owner-rulings.md`.

**Problem:** On the prod campaign "grounding mini" (3 arms: C reference, R-ground, Bad told to state unsourced claims as
fact; 5 cases, k=3), the host's claim grader puts Bad below C (grounded share 0.486 vs 0.608, paired -0.123, t=-3.1,
lower on 4 of 5 cases). The page's headline said "cannot tell them apart ... Bad does not stand out". Two defects:
1. A registered host measure whose family is `graded_by="judge"` is dropped by `_is_reportable`
   (`analysis/bundle/measures.py`) and named nowhere.
2. Three judged pass/fail dims sit at floor in every arm, so every arm reads 0% pass^k, and the page leads on that while a
   code measure separates the arms.

**Success (the issue's Done when):**
- A judge-graded host measure family appears in the bundle's `unreported_observations`, named, with its reason, in the
  form the other drops use: e.g. `<name> (a judge-graded host measure: only an engine claim criterion or rubric dim
  ranks; dropped, not pooled)`.
- A pass rate / pass^k that is the same in every arm is never the headline lead, on declared and exploratory campaigns
  alike. The page says the pass rule could not separate the arms, and leads on what does separate them.

**Out of scope:** ranking a judge-graded host measure (design-claims-boundary.md: a judge-derived count ranks only through
the engine's `ClaimCriterion`); the grounding counts (#1466); arm naming (#1438). No version bump: the evals line bumps
at merge. No stored-schema change is expected; if one proves needed, stop and say so (a schema minor is shipped once
Discodon pins a commit writing it; learnings/core.md).

**Decisions:**
- [DECISION (inferred, 2026-12-10): item 1 is built here with item 2, since the issue's Done when names both and item 1
  has no open question | reversible | user can veto]
- [DECISION (inferred): "the same in every arm" means equal pass counts over equal graded trials, so no contrast on it
  can come out separated; a rate that differs only by noise is not constant and keeps today's rule | reversible]

## Chunks

### Chunk 01 -- the headline does not lead on a pass rule that cannot vary, and a judge-graded host measure is named (#1465)

- Item 1: `packages/evals/src/threetears/evals/analysis/bundle/measures.py` (the reportability filter's drop of a
  described, judge-graded host family becomes a named unreported observation; the existing quiet drops stay quiet).
- Item 2: the campaign lead (`analysis/report/campaign/page.py` `_lead_blocks`) and the aspect verdict line
  (`analysis/report/verdict.py`) it shares words with, so the page and the quick print agree.
- Tests beside the existing ones for each surface: a 3-arm campaign with pass^k identical (0%) in every arm and a code
  measure that separates them leads on that measure and says the pass rule could not separate the arms; the same with a
  declared question; a rate that differs keeps today's lead; a judge-graded host measure is named in
  `unreported_observations`, and an undescribed string or a directionless count stays quiet.

**Acceptance:** the issue's two checkboxes; the touched surfaces' unit tests and the goldens green.
**Critic mode:** final.
