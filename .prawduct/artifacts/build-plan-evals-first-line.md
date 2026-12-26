---
artifact: build-plan
version: 1
scope: evals-first-line
branch: evals/first-line-1696
base: evals/main
last_validated: 2026-12-26
governed_by:
  - artifact: owner-rulings
    dispositions:
      - "2026-12-25, one word for a gap that is called -> conforms: shown, likely and not shown are said as they were"
      - "2026-12-24, both facts of a drop inside the margin -> conforms: shown worse, within the margin you accept"
      - "2026-12-10 (later), a reading every version ties on is not named in a headline -> conforms: the line names none"
      - "rendered pages go to the owner before a merge -> conforms"
  - artifact: project-preferences
    dispositions:
      - "an evals-only branch runs packages/evals and tests/enforcement -> conforms"
partition: "One chunk, one builder: one surface."
---

# Build plan: a campaign page's first lines say what is shown, a line a version (issue #1696)

## Why

A campaign page of several versions and several aspects opens on one bold paragraph with every reading in turn. Three
versions on three aspects take 489 words to the first heading, and "on at least one of 9 comparisons" is said nine
times. A reader cannot see at a glance which versions were shown better or worse.

## Goals

Response to the alignment pass: proceed, citing the issue, whose done-when is the target.

- The first screen leads with what is shown, a line for each version.
- Where some readings are not shown, one line closes it: "Nothing else is shown; see the table."
- How many comparisons the luck covers is said once: by the line that explains luck.
- A page of one version on one aspect keeps its sentence. A likely gap still says how many cases would settle it.
- A test of three versions on three aspects holds a limit on the words of the first screen.

Not in it: the aspect's own page, the quick print, a written report's page, any verdict, gate or stored value.

## Chunk 01: a line a version

    v2 shown better than production on billing and refunds. Pass rate 40% → 100% on billing (luck 0.9%) · 40% → 100% on refunds (luck 0.9%)
    v3 likely worse than production on refunds, not shown. Pass rate 40% → 5% on refunds (luck 8%)
    Nothing else is shown; see the table.
    To show v3 worse on refunds four times in five takes about 40 cases in all, if it differs as it did here.

- It applies wherever the page compares more than one reading: several aspects, several versions, or both. The decision is
  bold and the figures after it are regular, as in the one sentence.
- `[DECISION, the builder's: a likely gap has a line, though it is not shown | "Nothing else is shown" alone would hide a
  version likely worse | user can veto]`
- `[DECISION, the builder's: with nothing shown the lead opens "No version is shown better or worse than production; see
  the table." | "nothing else" needs something before it | user can veto]`
- `[DECISION, the builder's: on such a page the cases that would settle a row open against its margin are left to the "To
  settle" table under it, which lists every one | nine rows took nine sentences | user can veto]`
- `[DECISION, the builder's: how many cases would settle a likely gap is said for a candidate's pass rate against the
  control's, with no margin declared, and for no other reading | the sentence sized those alone before, and nothing in the
  evidence sizes another | user can veto]`
- `[DECISION, the builder's: a comparison with no control takes the same lines, a version against each it is shown better
  than | it opened on every pair in turn, the same fault | user can veto]`
- `[DECISION, the builder's: trials nothing graded are counted once for the page, "Trials not graded, so in no rate here: 25
  of 3,116, listed under Trials." | each version's took a sentence on each aspect and named its cases, which Trials lists
  first under each aspect; a version ahead by more than the trials it lost still says what its rate would be had they
  failed | user can veto]`
- `[DECISION, the builder's: on a page of one aspect where every version ties on the pass rate, the sentence that says so
  stays | it is one short sentence, and the print says the same | user can veto]`
- `[DECISION, the builder's: a reading beyond the one an aspect leads on that is shown or likely, such as cost, has a line,
  its figures left to the aspect's table, wherever a line on the page speaks for it: one that says nothing, or nothing else,
  is shown, or an aspect's own sentence, which speaks for all its readings and may name one version of several | the claim
  would be false, or hide a version likely worse, and a cost is never what a page leads on; a page that makes no such claim
  says nothing of it, as before | user can veto]`
- `[DECISION, the builder's: a version that came late, or whose run is still going, is said to be not judged for that before it
  is said to have too few cases | more cases would not get it judged, and the tables under the lead say it so | user can veto]`
- `[DECISION, the builder's: in Markdown a lead of one line stays bold throughout, figures and all | every verdict of one
  line is, on every page, and a host may read it so; in HTML its decision alone is bold | user can veto]`
- `[DECISION, the builder's: the line that nothing is shown names no reading; where a cost is shown beside it, it says "on any
  reading but cost" | the owner ruled on 2026-12-10 that a reading every version ties on is not named there, and the aspect's
  own line already says it so | user can veto]`
- `[DECISION, the builder's: "see the table" names an aspect's contrasts instead where the aspect leads on a reading the
  scorecard's table does not hold | the table has the pass rate alone, so the reader would find nothing | user can veto]`
- `[DECISION, the builder's: an aspect that leads on its graders' readings and whose test setup failed says that alone; one that
  leads on its pass rate keeps its rows, which count each version's lost trials, and says nothing of its other readings, which
  count none | its own page gives it no verdict, and the scorecard judges each row on its own | user can veto]`
- What a bet read (a quick comparison) keeps its own sentences, which the print says too, a line each, its advice
  opening the aspect's first.
- What no table row holds is still said: why a reading is not judged, and an aspect with no pass or fail.

**Done when** the goals hold on the rendered page, in Markdown and HTML, and the guide shows the page as it opens.
