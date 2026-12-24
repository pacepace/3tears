---
artifact: build-plan
version: 1
scope: evals-report-editor-reversal
branch: evals/report-editor-reversal-1675
last_validated: 2026-12-24
---

# Build plan: the report editor is shown what it asked for, and a finding that reverses it is named

## Goals

Issue #1675. On the first production report written on `evals/main`, the editor's last review raised a `must_fix`
against a clause the editor itself had prescribed in the first review, and the report was stored as a draft with no
revision left. The owner's goal for this line is real, valuable evals with reports a decider can act on; a report made
a draft by its editor's change of mind, after the analyst did what it was told, fails that.

What the stored sessions show, and what this plan does about each:

- **The editor could not see what it had asked for.** Each review is given the previous review's findings only. The
  first review's finding was resolved in the second, so the third review never saw it and marked its own reversal
  `new`. So every later review is also given the findings earlier reviews resolved, with their words.
- **A reversal is named by structure.** A finding may name the resolved finding it reverses (`reverses`). Code checks
  only that the id is one of the editor's own findings, raised in an earlier round and no longer open; it never
  compares what two findings say (prose is judged by models, never by code).
- **A reversal alone makes no draft.** The issue's "Done when" asks that it "does not, alone, store the report as a
  draft". A finding that names what it reverses blocks nothing, at either severity: it is sent back while a revision
  remains, and then stored and listed open on a finished page. Any other blocking finding still makes a draft.
- **The editor's own wording is held to its own rules.** `editor.md` says so: wording it proposes is read against
  "How sure a finding is" and the must_fix list before it is sent, and where it cannot vouch for words it says what
  the fix must do and leaves the words to the analyst.
- **A decision headline says what happened on what the question is decided on as well as the cost** (owner,
  2026-12-23, on the issue). In the writer's `writing.md` and the editor's lists. It has to read right for several
  candidates and for a campaign with no control (owner, same day: "don't over-optimize for this one report").

Decided here, each an inference of the builder's for the review to show the owner:

- **Not blocking, instead of one more revision.** The other shape that meets "Done when" is a third revision granted
  when a last review's only blocking findings are reversals. It would fix the page instead of listing the finding
  open, at the price of a fourth paid review that can raise something new, and it moves the two-revision limit every
  budget and session name is built on. Not built; said to the owner as the alternative.
- **`reverses` follows `raised_as`.** An optional field on `ReportFinding`, left out of the stored record while unset,
  at report document schema 15 still, with a migration note: a build before this one refuses a record that carries it.
- **A continued finding keeps what it reverses**, as it keeps its id and round, so a reversal raised in the second
  review and still open in the third is still one.
- **The page prints a reversal as any open finding.** The page's files are the layout branch's
  (`evals/report-readability`); how a reader's page words it waits for that branch.
- **Slot keys `in_its_favour` and `against_it` are kept and their printed titles are not quoted** in any new
  instruction text (the layout branch's constraint, on the issue).

Also on this branch, in a commit of its own: the first cumulative review read the merged #1659 work this branch is
cut from and found three defects in it (a temperature typed as text switched the refusal off; a tool-turn
recording's refusal had no `paid` attribute; the guide told a host to pass the temperature its client "asks for"
where the check reads what the answers report). They are fixed here, since the branch's review gate holds them.

And two defects in the page-one layout that `evals/main` gained while this branch was built, found when its review
covered the merge, fixed here at the layout branch's session's request so one suite and one review cover them: the
heading over page one's entries raised on an unknown arm in `compare.arms`, and the facts the editor is sent named an
entry by its index in the document, which the page no longer prints in that order. They are named by printed title.

Not in this plan, said on the issue and filed apart (#1678, #1679): Method printing what a pass is twice; the capability gap for one
judged dimension's paired gap on every aspect at once.

Not proven here: that the edited instructions change what an editor writes. No paid write is approved; the code half
is proven on a scripted loop of the stored report's shape, and the instruction half ships unmeasured, with its own
`PROMOTIONS.toml` entry.

## Chunks

Review: one cumulative over the chunk (`cumulative-final`).

### Chunk 01: Resolved findings reach the editor, a reversal is named and blocks nothing, and the instructions

- `packages/evals/src/threetears/evals/kernel/report_doc.py`: `ReportFinding.reverses`.
- `packages/evals/src/threetears/evals/ops/report_writer/editor.py`: `review_report` takes `answered`, the request
  lists them, an answer's `reverses` is read and checked, `Review.blocking` leaves a reversal out.
- `packages/evals/src/threetears/evals/ops/report_writer/loop.py`: the findings each review resolves are kept and
  handed to every later review; the revision request marks a reversal.
- `packages/evals/src/threetears/evals/analysis/analyst/skill/editor.md` and `writing.md`: the instruction edits
  above; `PROMOTIONS.toml`: the new digest's entry, unmeasured.
- Tests: `packages/evals/tests/test_editor_clearing_rule.py` (a reversal blocks nothing; the stored record carries
  `reverses` only where set) and `packages/evals/tests/test_report_writer_loop.py` (the stored report's shape ends
  `stored`, the third review's request holds the resolved finding's words, a reversal beside another `must_fix` is
  still a draft, a `reverses` that names an open or unknown finding is asked for again, the revision request names
  the reversal, a continued reversal stays one).
- Records: `CHANGELOG.md`, `packages/evals/MIGRATIONS.toml`, `docs/eval-report-kit/ANALYST.md`,
  `packages/evals/api/surface.json` and the reference page where they move, `.prawduct/owner-rulings.md` (the
  relayed rulings on the issue), a change record.

Done when: the named tests pass and each new one fails without its change; `packages/evals` and `tests/enforcement/`
are green on the pool; lint and typecheck clean; the cumulative Critic has no blocking finding. Then Discodon is told
the sha, and the merge into `evals/main` is the owner's to grant.
