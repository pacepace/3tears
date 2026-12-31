---
artifact: build-plan
version: 1
scope: evals-report-readability
branch: evals/report-readability
last_validated: 2026-12-23
---

# Build plan: page one reads at a glance, and says what was tested

## Goals

The owner read the first production report (Discodon, round B) and called it good enough to decide on, with faults in how it reads. Their words and
the approvals are in Discodon's `.prawduct/owner-rulings.md`, 2026-12-23; this branch serves "real, valuable evals with great reports".

- Page one's entries were a wall of same-size paragraphs. They become a label column and a text column, and the caveat to weigh first has its own box.
- Three chart panels were laid out in room for four. A row of panels fills its width.
- Headings looked squeezed: the stack named a condensed face nothing ships and then Arial Narrow. Headings use the body's faces.
- "In its favour" did not say what "it" is. The entries sit under a heading that names the subject.
- A reader who is not on the team asked "what's an arrival". Each aspect says in one short line what it tests, with how many checks a trial has to meet.
  The owner: "this needs to be automatic, so tomorrow when we do a classifier test for whether a dungeon master should respond, the tests are populated int
  he report without you or me doing it manually".

Out of scope: a rewrite of any stored report, a paid write, the editor's rules and the headline rule (#1675), a merge (the owner's to approve).

**Every campaign shape, by the owner's word** ("don't over-optimize for this one report"):

| shape | heading over the entries | for / against |
|---|---|---|
| a control and one compared candidate | What switching to <candidate> would change | What gets better / What gets worse |
| a control and two compared candidates | What switching from <control> would change | the same; an entry names its candidate in its text |
| no control | How the options differ | In favour / Against, since nothing is switched from |

The owner approved the first row from a mockup. The other two are this plan's inference, to be shown to them drawn.

Decided while planning, each the durable choice:

- The heading and the two titles are code's, read off the comparison, so a stored report gets them without being written again. The slot keys do not move.
- A page with neither a for nor an against entry has no heading: "What is tangled" is no answer to "what would change".
- The line is the report writer's, written from the eval's own definition, never a field somebody fills: a field would be empty on exactly the eval made
  tomorrow. The snapshot carries each aspect's definition (its template's intent and description), so the writer reads it and the editor holds the line to it.
- A report that lacks a line for an aspect it compares is refused by the page's own check, as any missing part is, so it cannot be left out in silence.
- What a stored report never had, its page leaves out: no line is guessed for it.
- `REPORT_DOC_SCHEMA_VERSION` stays 15. The document has one integer and no minor, and a bump drops every stored report, the first
  production one among them, for a field a document may lack. The cost is that an older build refuses a report carrying the lines
  without naming a version, so the changelog gives the upgrade order.
- The definition is part of the report input's digest where it is held, since the writer reads it: a campaign frozen before this
  build, or over words since corrected, freezes as a new snapshot, and a report written again says what was tested.
- The count of checks is code's, off the aspect's pass rule, whatever the eval's kind; an aspect with no countable rule states none.

## Chunks

Review: one cumulative over both (`cumulative-final`).

### Chunk 01: The layout and the framing

- `packages/evals/src/threetears/evals/analysis/report/kit/kit.css`, `kit.js` and their copies under `docs/eval-report-kit/kit`; `chart_svg.py`: the faces, the panel grid, the entries, the caveat.
- `packages/evals/src/threetears/evals/analysis/report/doc_page`: `words.py`, `model.py`, `build.py`, `html.py`, `markdown.py`, `text.py`: the heading and the two titles.
- Docs: `docs/eval-report-kit/GENERATOR.md`, `docs/eval-report-kit/kit/API.md`, `packages/evals/docs/adopting-a-host.md`.

Done when: a page of each shape is drawn and looked at, wide and at a phone's width, and each new test fails under the mutation it names.

### Chunk 02: What each aspect tests, for any eval

- The report input's `Aspect` carries the definition its template states; the analyst's tools show it.
- `ReportDoc.tests`, one line per compared aspect; the page's check; the block under the headline in every form of the page.
- The writer's and the editor's instructions (`packages/evals/src/threetears/evals/analysis/analyst/skill`), with a `PROMOTIONS.toml` entry. Merge order with #1675 is agreed with that session first.

Done when: a persona campaign and a classifier campaign, neither with anything written for it by hand, each ask the writer for a line per aspect from its own
definition; a draft lacking one is refused naming the aspect; and a document stored before the field still draws.

## Status

- 2026-12-23: planned; both chunks built.
