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
- A reader who is not on the team asked "what's an arrival". Each aspect says, in one short line saved with its eval, what it tests, with how many checks a
  trial has to meet.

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
- The reader line is presentation, as `goal_check_names` is: in `TEMPLATE_PRESENTATION_FIELDS`, in no digest, filled by the seed on a stored template that
  lacks it, so a finished campaign's page can say it and no run is parted from another.
- An aspect with no line saved is left out of the block, never guessed at; no line at all, no block.

## Chunks

Review: one cumulative over both (`cumulative-final`).

### Chunk 01: The layout and the framing

- `packages/evals/src/threetears/evals/analysis/report/kit/kit.css`, `kit.js` and their copies under `docs/eval-report-kit/kit`; `chart_svg.py`: the faces, the panel grid, the entries, the caveat.
- `packages/evals/src/threetears/evals/analysis/report/doc_page`: `words.py`, `model.py`, `build.py`, `html.py`, `markdown.py`, `text.py`: the heading and the two titles.
- Docs: `docs/eval-report-kit/GENERATOR.md`, `docs/eval-report-kit/kit/API.md`, `packages/evals/docs/adopting-a-host.md`.

Done when: a page of each shape is drawn and looked at, wide and at a phone's width, and each new test fails under the mutation it names.

### Chunk 02: What each aspect tests

- `EvalTemplate.tests_line`, a durable minor; the seed's fill; the bundle, the report input's `Aspect`, `DocPage`; the block under the headline.
- The check count is code's, read off the aspect's pass rule.

Done when: a template with the line and one without it digest alike, a stored template is filled once and never overwritten, and a campaign of two aspects
with one line saved prints that one alone.

## Status

- 2026-12-23: planned.
