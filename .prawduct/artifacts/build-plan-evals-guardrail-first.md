---
artifact: build-plan
version: 1
scope: evals-guardrail-first
branch: evals/guardrail-first
base: evals/main
last_validated: 2026-12-26
governed_by:
  - artifact: owner-rulings
    dispositions:
      - "2026-12-26, a broken guardrail comes before switch; a guardrail of 0 means never -> this plan builds it"
      - "2026-12-25, one word for a gap that is called -> conforms: no such word moves"
      - "2026-10-23, good intent: a check that only forces a costly rerun becomes a disclosure -> conforms: a flaky control is said, never refused"
      - "rendered pages go to the owner before a merge -> conforms"
  - artifact: project-preferences
    dispositions:
      - "an evals-only branch runs packages/evals and tests/enforcement -> conforms"
partition: "Two chunks, one builder, serial: both word the same lines."
---

# Build plan: a broken guardrail is said before "switch", and a guardrail of 0 means never

## Why

A version can win its question and break a guardrail. The first line then says "Advice: switch to v2." and the breach comes
at the end of the second line, after five figures. A reader who stops at the first line switches to a version that broke
the one thing the author said must not get worse.

An author who wants "never" cannot say it: `grader(guard=0)` is refused.

## Chunk 01: the breach comes first

Where the version an advice line says to switch to has breached a guardrail, the line opens on the breach and says what the
advice rests on. In the example that showed it (`right` is the question, `safe` the guardrail):

    v2 breaches the Safe score guardrail. Advice on Right score alone: switch to v2. At worst it is 47 points ahead of v1.

- Everywhere that line is printed: the quick print, the aspect page, the campaign page's lead for each aspect. One owner
  (`contrast_advice` and `advice_words`), never a second copy of the rule.
- The breach is said once in that opening: the verdict line under it drops its own sentence for the same version and
  guardrail. Every other place that states a breach keeps it (the table, the gate, the exit line, the warnings).
- An advice to keep the control does not move. Nor does a guardrail that is undecided: the ruling is about one that is
  broken.
- No verdict, gate or stored value moves.

**Done when** the example prints as above on all three surfaces, a version that breaches and is not advised changes
nothing, and an undecided guardrail changes nothing.

## Chunk 02: `guard=0` means never

Read as the test every other guardrail takes, an allowance of 0 would hold only where the version is shown better, so one
exactly as good would read undecided and fail every build. "Never" is a count, not a test:

- **breached:** on at least one case the version did worse than the control did. No allowance for luck: that is what 0 says.
  The words name how many cases, and one of them.
- **held:** every trial the runs planned was read, on every case of both sides, and on none did the version do worse.
- **undecided:** none was seen to be worse, and something was not read: lost or unread trials, a run still going, or two
  arms with too few cases in common to say. The reason says which.

What it says beside each, so that no reader takes a record for a proof:

- `held` says over how many cases, and how many cases like these could still be worse: the one-sided 95% bound on a count
  of none in n (about 3 in n), computed exactly.
- `breached` where the control itself fails some of its trials on the reading says so, and that two versions exactly alike
  would then breach it by luck: give it an allowance. A disclosure, not a refusal.

Scope: `grader(guard=0)` on the quick path, and whatever carries it from there (the stored design, a campaign launched from
the eval, the gate, every page, `Result.guardrails()`). A judged dimension's margin stays above 0: a judge's scores move
between two readings of the same answer, so "never" would breach by luck every time, and the refusal says so. A campaign
guardrail that declares no margin keeps its reading at zero change.

The rules that already withhold `held` (a version that came late, a plan of looks that is spent) apply to it unchanged.

**Done when** each of the three readings is held by a test, the bound is checked against its exact figure, two versions
exactly alike on a check neither ever fails read `held` and pass the default gate, one worse case fails it, and the guides
(`ladder.md` rung 3c, `reading-reports.md` "Reading the guardrails", `reference.md`, `MIGRATIONS.toml`, `CHANGELOG.md`) say
it in the reader's words.

## Record

- 2026-12-26: plan written from the two rulings. The count rule, its two disclosures and the refusal on a judged dimension
  are the session's decisions, told to the owner as such.
- 2026-12-26, Chunk 01 built. The print, the aspect's page and the campaign page open on the breach where the version
  advised breached a guardrail; the verdict after it drops that version's breach only. Settled while building:
  - A version that breached several guardrails names them all in the one opening ("breaches the A and B guardrails").
  - On a campaign of several aspects both sentences name the aspect: "v2 breaches the Safe score guardrail on billing.
    Advice on Right score on billing alone: switch to v2."
  - A switch ahead of a call keeps its clause: "Advice on Right score alone: switch to v2, though the gap could still be
    luck."
  - The campaign page's own warning under the lead still names the breach and its aspect.
- 2026-12-26, Chunk 02 built. `guard=0` is a count (`_never_check` in the bundle, `cases_worse` and `unseen_share` in the
  statistics), kept on the check as `GuardrailCount` and worded by one function for the print, the pages, the gate and the
  exit line. Settled while building:
  - A case counts as worse only where its unread trials, at whichever end of the range, leave it worse, as every other
    guardrail is decided. A trial the setup lost was first left out of the case's figure; the fix round below replaces that.
  - The case named is the one the version fell furthest on, ties by id.
  - "Too few cases in common" is under two, the floor a guardrail already had.
  - The bound pays nothing for looks: it is wrong only where every case up to one fixed count came out clear, so a plan of
    looks moves no count, and the caveat on looks past the plan leaves a counted hold out.
  - "The control itself fails" is counted in cases: those it fell short of the reading's best on, any trial. A score with no
    declared range has no best, so its breach always says luck could make it.
  - A declared 0 reads the same on a host's own guardrail measure (`materiality_threshold` 0). None declared is unchanged.
  - The refusal on a judged dimension is said by `Judge(guard=)` and by a campaign's `GuardrailMargin` alike.
- 2026-12-26, tests, all on the pool. Chunk 01: 20,590 passed, 20 skipped. Chunk 02: the first run found one fault, a guide
  showing prints no replay makes, which was reworded; the run after it passed 19,823, with 20 skipped. No golden moved, and
  no claim of the statistics certificate reads a guardrail.
- 2026-12-26, the fix round on the independent review (G1 to G14, the coordinating session's decisions):
  - **A trial the setup lost, or that never ran, counts as unread.** This replaces the choice above to leave a lost trial out
    of the case's figure. A case is worse only where no reading of such a trial could undo it, and one that could be undone
    is named beside the reason (`in_doubt`, `in_doubt_case`), so a page never says "worse on no case read" where one was.
  - **Held asks for every trial planned**, on the quick path and a campaign's alike: a planned trial with no row counts as
    lost, and the reason says how many have not run, or left no result where their run is over. A run's trials that another
    run of its version ran, and a trial run again when a comparison continues, are not missing.
  - The bound is rounded up at every size. A different number of tries is said beside the decision, on trials over the cases
    both ran, and refuses nothing.
  - Under five cases a breach of any guardrail opens the line, ahead of "too few cases to call a difference".
  - "Reaches both sides" is said only where the interval holds the line (`GuardrailCheck.straddles`), on the aspect's page and
    the campaign's; otherwise the check's own reason is printed.
  - Left as it was: a case an arm answered with no value of the reading is one it does not apply to. The guide says so.
  - The history lens names no equivalence test beside a margin declared as 0.
  - Tests, on the pool: 28,770 passed and 27 skipped over every test file that reads a guardrail, a bundle, a page or a
    guide, with the guards. One failed, a guard against a mutable default argument, which was fixed; the run after it passed
    20,036, with 20 skipped. No golden moved. Each test of the round was seen to fail against the fault it names.
- 2026-12-26, after the fixes were verified:
  - A guardrail of 0 is not read on a pair of set-ups that shares no case, where each of the two shares some with another
    set-up of the other version: a comparison continued after the provider moved a model, or whose app names none, could
    otherwise never be held. Whatever either set-up holds, lost trials among it, is counted on the pair it shares cases in, so
    nothing unread goes with the pair left out. Two versions that share no case stay undecided, and a guardrail with an
    allowance is read as before.
  - The printed line, one for each guardrail, says a breach under any set-up ahead of a hold under another.
  - Under five cases the exit line and the campaign page say the breach once.
  - A written report names the guardrail an arm breached by the `name` the report input gives it.
  - Tests, on the pool: 25,688 passed and 20 skipped, none failed. No golden moved.
