---
artifact: build-plan
version: 1
scope: evals-report-takeaway
branch: evals/report-takeaway
base: evals/main
partition: "Chunks 01 and 02 in parallel, one Opus builder each in an isolated worktree; I integrate on evals/report-takeaway, run Chunk 03 myself, and review. Chunk 04 waits on the owner's read of Chunk 03."
last_validated: 2026-12-10
---

## Goals

**Level:** Proceed, citing the owner's rulings of 2026-12-10 (night) and (night, later) in `.prawduct/owner-rulings.md`,
and the governing section they produced, `information-architecture.md` §3.4 "The first screen's words: the most
important takeaway".

**Problem:** The headline has had no governing rule for what it says. The code page's lead grew one ruling at a time
in `report/verdict.py`, and the analyst's skill and editor have drifted toward checklists (`writing.md`'s bolded
rules, the editor's static rubric). The owner: the eval system should "focus on helping the model present the most
useful report to the user, not a report that checks some static list of boxes."

**Success:**
- The analyst skill frames the headline as the single most important takeaway for the reader's decision, chosen and
  worded by the model's judgment, with cost free to lead when it matters. Its hard rules are §3.4's truth lines
  (T1 to T5) only; every other rule reads as a consideration with its reason, which the writer may depart from when
  the reader is better served.
- The editor's first rubric item is "Most important takeaway: does the page lead with what matters most to this
  reader, and is it true?"; the 11-of-14 pass bar is unchanged.
- A campaign shows one headline: where its analysis has a readable report document it is served the analyst's page
  whole (already so; code's line is not on it, owner 2026-12-10 night, last), and a report over evidence that has since
  moved says so at the top of its page (Chunk 05).
- `report/verdict.py` states that code ranks nothing by importance and changes only to keep its sentences true.
- The owner has read real pages written under the old and new skill on the same campaigns before the new skill ships.

**Out of scope:** the editor's pass bar and scoring scheme (revisited after Chunk 03, by the owner); the reporter
(code-only) page's own wording rules beyond the docstring; any new ranking rule in code; stored-schema changes (if one
proves needed, stop and say so: a schema minor is shipped once Discodon pins a commit writing it, learnings/core.md).

**Decisions:**
- [DECISION (inferred, 2026-12-10): the new skill is built as a candidate skill directory first (retired at
  Chunk 04 once promoted; its record is the shipped skill's `PROMOTIONS.toml` entry and git history), measured against the shipped skill with
  `writer_acceptance --candidate-skill`, and promoted into the shipped skill only after the owner reads the pages
  (Chunk 04). It starts from the shipped skill, not from the `headline-answers` candidate, whose rules (a 25-word
  headline that answers the declared question) are the recipe the owner ruled against | reversible]
- [SUPERSEDED 2026-12-10: the inferred rule that the code page shows the analyst's headline only from a finished,
  current report. The analyst's page already replaces the code page (next entry), and the owner settled the rest in
  the 2026-12-10 (night, last) ruling: code's line stays off the analyst's page; moved evidence is said on the page]
- [DECISION (2026-12-10, Chunk 02 builder's stop, verified at `analysis/service.py:1154-1163`): ruling (1) already
  holds. `campaign_report`, the one route every surface reads, serves the analyst's page whole wherever the campaign's
  analysis has a readable report document (drafts included, under their draft line); the code page appears only
  without one, so a campaign never shows two headlines. Chunk 02 shrinks to the docstring, the docs note and the stale
  "report document it is stored as" row. My earlier recommendation to the owner assumed the two pages coexisted |
  reported to the owner]
- [DECISION (owner, 2026-12-10 night, last): an analyst page over evidence that has since moved says so in one line
  at its top; built here as Chunk 05]
- [DECISION (inferred, held: the run used it and the readout says so): the judge of the before-and-after run is the harness's scoring and pairwise judge as run 5
  ran it; its spend counts against the $40 cap. If it cannot run on a promo-credit Anthropic key, the OpenRouter
  judge is used as run 5 did (owner: "openrouter and all", 2026-11-09) and the readout says so | reversible]

## Chunks

### Chunk 01: the candidate skill, most-important-takeaway
- **Delivers (the candidate directory was retired at Chunk 04, its text promoted into the shipped skill):** a candidate
  skill directory, most-important-takeaway, under packages/evals/tests/fixtures/writer_cases/candidates, a copy of the shipped
  analyst skill (`packages/evals/src/threetears/evals/analysis/analyst/skill/`) with:
  - `SKILL.md`: the `headline` row and the opening reframed to the most important takeaway for the reader; cost may
    lead; "Code computes and verifies; you judge" kept.
  - `principles.md` "What a report is for": the purpose in §3.4's terms, with what the judgment weighs.
  - `writing.md`: the truth lines (T1 to T5: figure keys, nothing stronger than the evidence, signs agree with words,
    a reversing caveat travels with the takeaway, arms named as the reader knows them) stay hard; every other rule
    becomes a consideration with its reason. "Headlines and claims are findings" reframed to the takeaway.
  - `stories.md` and exemplars: headline examples that show judgment (including a cost-led headline), each with why
    it served its reader; no example that teaches a fixed template.
  - `editor.md`: item 1 renamed "Most important takeaway" with its definition; the review opens on the question
    "is this the most useful takeaway for this reader, and is it true?"; the 11-of-14 bar and the must-fix list kept.
  - `README.md`: the candidate's record in the `headline-answers` README's form (files changed, rules, digests).
- **Acceptance:** the candidate loads (`writer_acceptance --dry --candidate-skill <dir>` completes);
  `test_candidate_skills.py` passes. No file under packages/evals/src changes.
- **Refs:** §3.4; the headline-answers candidate's README (the form; retired at Chunk 04, in git history); owner
  rulings 2026-12-10 (night).
- **Verification:** `./scripts/test.sh packages/evals/tests/test_candidate_skills.py` and the dry run.
- **Critic mode:** chunk.

### Chunk 02: one headline per campaign on the code page
- **Delivers (as shrunk 2026-12-10, see Decisions):** the analyst's page already replaces the code page wherever a
  readable report document exists, so no page change. `packages/evals/src/threetears/evals/analysis/report/verdict.py`'s
  module docstring states §3.4's code paragraph (code ranks nothing by importance; it changes only to keep its sentences
  true; its line leads only the code-only page). `packages/evals/docs/reading-reports.md` says the same and drops the
  stale "report document it is stored as" row. No behaviour change, so no changelog fragment.
- **Acceptance:** no behaviour change; `test_doc_blocks.py` and `test_stats_certificate.py` stay green.
- **Settled:** ruling (1)'s second half (code's sentence under the analyst's headline) withdrawn by the owner,
  2026-12-10 (night, last); §3.4 amended to match (Critic R-1).
- **Refs:** §3.4; `packages/evals/src/threetears/evals/analysis/service.py` (`campaign_report`); ruling 2026-12-10
  (night, later) (1).
- **Verification:** the touched test files only, plus `test_public_api_has_a_caller` if a public name moves.
- **Critic mode:** chunk.

### Chunk 03: before and after, live
- **Delivers:** one live `writer_acceptance --candidate-skill` run, shipped skill vs the candidate, on 8 held-out
  writer cases, hard cap $40, on the promo-credit Anthropic keys; the readout, plus the old and new page of each case
  side by side for the owner.
- **Acceptance:** spend at or under $40; every case has both pages or the readout says why not; the owner has the
  side-by-side.
- **Refs:** ruling 2026-12-10 (night, later) (3); `writer_acceptance.py`.
- **Critic mode:** none (no code).

### Chunk 04: promote (waits on the owner's read of Chunk 03)
- **Delivers:** the candidate's files become the shipped skill; tests naming the first rubric item move to
  "Most important takeaway"; the shipped digests recorded; changelog fragment.
- **Critic mode:** final, then cumulative before any PR.

### Chunk 05: an analyst page over moved evidence says so
- **Delivers:** where `campaign_report` serves the analyst's page and the campaign's evidence has moved since the report
  was written (the listing's own check, `packages/evals/src/threetears/evals/ops/analysis.py` `_runs_moved` and
  `_finished_since`, moved to one owner both read), the page opens with one line saying so and how (e.g. "Written before
  3 more runs finished; regenerate to include them"), in HTML, markdown and text alike. A changelog entry with a Hosts
  line; Discodon told.
- **Acceptance:** moved evidence shows the line on every page form; current evidence and the code-only page are
  unchanged; the listing's `why_regenerate` reads the same owner and still says what it said.
- **Refs:** §3.4 (T2); owner ruling 2026-12-10 (night, last) (2).
- **Critic mode:** chunk.
