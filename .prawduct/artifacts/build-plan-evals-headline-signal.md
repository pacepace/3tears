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
  alike. The page leads on what does separate them. (Superseded by the 2026-12-10 (later) ruling: the page no longer
  says the pass rule could not separate the arms; see the bullet below.)

- (2026-12-10 later, owner) The headline states the campaign's single most important conclusion. A measure, rate or
  check every arm ties on never leads and is not named there, and no "the pass rule could not separate the arms"
  sentence is said (true but obvious). Where nothing separates the arms, the headline says so plainly, without listing
  what was compared ("no difference in X, Y, or Z" is needless detail).

**Out of scope:** ranking a judge-graded host measure (design-claims-boundary.md: a judge-derived count ranks only through
the engine's `ClaimCriterion`); the grounding counts (#1466); arm naming (#1438). No version bump: the evals line bumps
at merge. No stored-schema change is expected; if one proves needed, stop and say so (a schema minor is shipped once
Discodon pins a commit writing it; learnings/core.md).

**Decisions:**
- [DECISION (inferred, 2026-12-10): item 1 is built here with item 2, since the issue's Done when names both and item 1
  has no open question | reversible | user can veto]
- [DECISION (inferred): "the same in every arm" means equal pass counts over equal graded trials, so no contrast on it
  can come out separated; a rate that differs only by noise is not constant and keeps today's rule | reversible]
- [DECISION (inferred, 2026-12-10, Chunk 01): the tie's cause is `_lead_blocks` reaching the pass-rate rows (a change)
  or pairs (a choice) with no graders' order, branches that never asked whether the rate can vary. A tied change leads on
  the aspect's verdict line (what separates first, then `The pass rule could not separate the arms: ...`), which the
  quick print's first line also says; a tied choice, whose bundle compares nothing but the pass rate in pairs, leads on
  that sentence alone; a fold and a several-aspect listing say the clause in place of the tied rows or pairs | reversible]
- [DECISION (inferred, 2026-12-10, Chunk 01): a tie a margin settles (a row no worse than the margin, or a `trial`
  comparison read equivalent) is no tie to say: it answers the question asked, so it keeps today's lead | reversible]
- [DECISION (inferred, 2026-12-10, Chunk 01 fix round): one predicate, `verdict.pass_rule_tie`, decides a tie for
  the lead, the fold and the verdict line. A margin settles a tie through `floors.margin_held`, the floor reading a
  change's row reads `within_margin` from, so no surface reads the row and none the bundle alone. The tie is
  `VerdictLine.tie`, said in `text` and never in `lead`, so why a gate failed cites the decision alone. A tied choice's
  lead sets "the pass rule could not separate the arms" in bold as its decision and leaves `undecided` unset: it says
  no arm is one the evidence cannot tell apart, so the glossary's undecided term has nothing to link | reversible]
- [DECISION (inferred, 2026-12-10, Chunk 01): two existing tests asserted a tied rate as the lead (6 of 20 each under a
  superiority question; alpha and beta 30 of 60 each on refunds); the ruling changes that contract, so the first moves
  to 7 against 6 (still undecided) and the second expects the tie sentence | reversible]

- [DECISION (owner, 2026-12-10 later): the tie sentence is removed from every surface (`VerdictLine.tie`, the
  campaign lead, the fold, the several-aspect listing, the quick print); this replaces the 12-09 "the page says the pass
  rule could not separate the arms" and the Chunk 01 decisions that built it. A tied rate still never leads.]
- [DECISION (owner, 2026-12-10 later): a grader-listed check (or any measure) every arm ties on never leads, on the same
  footing as the pass rate: equal counts over equal graded trials | reversible]
- [DECISION (inferred, Chunk 02): tied rows stay in the scorecard and the aspect page's tables, as data; only the
  headline/lead and the verdict line drop them. A tied choice, which compares nothing else, leads on the plain
  no-difference conclusion in the existing undecided words | reversible | user can veto]

- [DECISION (inferred, Chunk 02 fix round): the advice always reads the reading fixed in advance (the question's
  measure, else the first listed grader), whatever the lead skips as tied, so its "switch at most one time in three"
  promise holds; picking a later grader after seeing a tie would add switches. Where that reading ties, the advice says
  its action alone (`Advice: keep v1.`), without the "level with it" clause, which is the tie the owner called obvious.
  The lead after it still skips tied readings | reversible | user can veto]

## Chunks

### Chunk 01 -- the headline does not lead on a pass rule that cannot vary, and a judge-graded host measure is named (#1465)

- Item 1: `packages/evals/src/threetears/evals/analysis/bundle/measures.py` (the reportability filter's drop of a
  described, judge-graded host family becomes a named unreported observation; the existing quiet drops stay quiet).
- Item 2: the campaign lead (`packages/evals/src/threetears/evals/analysis/report/campaign/page.py` `_lead_blocks`) and the aspect verdict line
  (`packages/evals/src/threetears/evals/analysis/report/verdict.py`) it shares words with, so the page and the quick print agree.
- Tests beside the existing ones for each surface: a 3-arm campaign with pass^k identical (0%) in every arm and a code
  measure that separates them leads on that measure (and, until Chunk 02, said the pass rule could not separate the arms); the same with a
  declared question; a rate that differs keeps today's lead; a judge-graded host measure is named in
  `unreported_observations`, and an undescribed string or a directionless count stays quiet.

**Acceptance:** the issue's two checkboxes; the touched surfaces' unit tests and the goldens green.
**Critic mode:** final.

### Chunk 02 -- the headline is the campaign's most important conclusion: no tie sentence, no tied check leads (#1465)

- Remove the tie sentence from every surface; delete what only it needed (`pass_rule_tie_sentence`, `VerdictLine.tie`,
  `PASS_RULE_TIED` if nothing else reads them), keeping the one predicate that decides a tie for the lead.
- Generalise the tie predicate from the pass rate to any grader-listed check (the quick Eval path: e.g. "Sourced score:
  Bad level with C" at 0 of 15 each must not lead); the lead goes to the first thing that does separate the arms.
- Where nothing separates the arms, the lead says the arms could not be told apart in the existing undecided words,
  with no list of the measures or checks compared.
- Tests: Chunk 01's tie tests move to the new contract (no tie sentence anywhere; the lead is what separates); a tied
  check never leads on the quick Eval path; nothing separating gives the plain conclusion with no measure list.

**Acceptance:** the touched surfaces' unit tests and the goldens green; the statistics certificate re-certified.
**Critic mode:** final.
