# Owner Rulings

<!-- The owner's own words, each time they decided something about this product, newest first
     by the date that opens each entry; entries of one date are in no promised order. Each entry
     says where the decision landed; the governing text lives there. A ruling that reverses an
     earlier one is a new entry naming the one it replaces, by its date and subject, never by
     "above" or "below". Plain prose. tests/enforcement/test_owner_rulings_order.py fails on an
     entry dated after the one before it and on a paragraph that appears twice. -->
**2026-12-31 (Discodon's four asks are built, and a judge battery asks the approved prompts).** Told what Discodon asked at
`fbb572ad4` and what the code does today, and asked two questions, each with yes recommended. (1) "Should I build all four on
one branch off `evals/main`?": a judge battery's prompts, the host name read for every page (`packages/search`), the names of
the documents a split left whole, and an estimate that names the smallest cap that does not stop a run early. (2) "Should a
judge test use your approved prompts by default?", with the note that it records which prompt it used, that the built-in one
is asked for by name, and that a setup leaving the prompt out to get the built-in one starts measuring the approved one: "Yes
to all, and go ahead and Pr and merge to evals/main when satisfied". Landed by
`build-plan-evals-judge-battery-live-prompts.md`. The questions' wording is the session's. Not covered: a merge of #1447 or
any other pull request, a push to `develop` or `main`, a version bump, a tag, or a paid run.

**2026-12-31 (#1447's branch is brought up to evals/main).** Told that the branch of #1447 was 9 commits behind `evals/main`
(`fbb572ad4`), so that its maintainer would review it without the day's fixes, and asked "May I bring #1447, the PR that takes
evals into `develop`, up to date with this push?", with yes recommended and the note that it is a plain push that merges
nothing: "Yes". The question's wording is the session's. Not covered: a merge of #1447 or any other pull request, a push to
`develop` or `main`, a version bump, or a tag.

**2026-12-31 (a finding that reverses the editor's own earlier one keeps blocking nothing).** Told that the 2026-11-09 ruling
says every `must_fix` blocks, that the code on `evals/main` excepts one that reverses advice the writer had followed (the
report is stored finished, with that finding listed open), and that the alternative is one more revision and a fourth paid
review, and asked "When the report's editor reverses its own earlier advice, should that block the report?", with keeping
the exception recommended: "keep". This narrows the 2026-11-09 clearing rule ("Every `must_fix` still blocks") by that one
case, and settles what the 2026-12-23 entry on #1675's limits recorded as not ruled. It lands in `Review.blocking`
(`ops/report_writer/editor.py`) and the loop beside it. The question's wording is the session's.

**2026-12-31 (page one's headings for several candidates and for no control stand).** Shown the words, with an offer to see
them drawn first: "What switching from {control} would change" for several candidates against a control, and "How the
options differ", with "In favour" and "Against", for no control; keeping them recommended: "yes those are good". They are
`SWITCH_FROM`, `OPTIONS_DIFFER` and `SLOT_TITLES_NO_CONTROL` (`analysis/report/doc_page/words.py`), which the readability
plan had promised to show.

**2026-12-31 (four faults Discodon found are fixed, and go onto evals/main).** Told which of the findings from its paid
report were confirmed (a scoreboard table of field names and unscaled money, an example that opens on raw JSON, a split that
hides a lost race, a drop that loses the judge profiles' runs), and asked "Should I fix the four confirmed faults now, on one
branch off `evals/main`?": "Yes fix". Then, told that they passed their suites and their review, and asked "Push this to
`evals/main`?", with yes recommended and the note that the rollback note (`evals/rollback-note`) goes with it, that Discodon
is then given the commit, and that two issues are filed (two saves of one analysis at once; stale descriptions of the report
page): "yes". Landed by `build-plan-evals-report-page-names.md`. The questions' wording is the session's. Not covered: a
merge of #1447 or any other pull request, a push to `develop` or `main`, Discodon's production release, a version bump, or a
tag.

**2026-12-30 (the listing fix goes onto evals/main, for Discodon to pin).** Told that the fix for Discodon's findings on
`439b68085` (`build-plan-evals-listing-one-unreadable.md`) passed its suites and its review, what it leaves out (#1717,
#1718), and that the version check stays red until the next minor, and asked "May I push this fix to `evals/main`?", with
yes recommended and the note that the push carries this day's other ruling, adds the commits to #1447, and is followed by
sending Discodon the new commit to pin: "Yes please do". The question's wording is the session's. Not covered: a merge of
#1447 or any other pull request, a push to `develop` or `main`, Discodon's production release, a version bump, or a tag.

**2026-12-30 (Discodon is asked to pin evals/main's tip, and one paid report is written in dev).** Told that evals are ready
for Discodon production by a pin and need no merge into develop, what Discodon has to change with the move, and that no live
model has written a report with the report writer's nine changed instructions, and asked two questions, each with yes
recommended. (1) "May I ask the Discodon session to move its pin to `439b68085`, with the three items above?", with the note
that it goes through Discodon's dev and full checks first and that the production release still needs the owner's go: "yes".
(2) "May it generate one paid report in dev on a real campaign before release, capped at $10?": "yes". The questions' wording
is the session's. Not covered: Discodon's production release, a second paid report or a paid eval run, a push to
`evals/main`, `develop` or `main`, a merge of any pull request, or a tag.

**2026-12-29 (develop goes into evals/main, and #1447's maintainer is asked for a version).** Told that `evals/main` failed
one YugabyteDB nightly test whose fix (#1577) is in `develop`, and that #1447 is red on the version check alone, and asked
two questions, each with yes recommended. (1) "May I bring `develop` into `evals/main` and push it?", with the note that
`evals/main` would also fail the version check until the next minor version: "yes please do". (2) "May I comment on #1447 to
ask the maintainer for the next minor version and a fresh look?": "yes please do". The questions' wording is the session's.
Not covered: a merge of #1447 or any other pull request, a push to `develop` or `main`, a version bump, or a tag.

**2026-12-28 (v0.102.0's two late pull requests, the red tests, and monad-1).** Shown that v0.102.0 was in develop
without #1695 (security) and #1702, that develop was red, and that #1689, #1692 and #1447 conflicted with it, and asked
three numbered questions. (1) Comment on #1695 and #1702 asking the maintainer to merge them before v0.102.0 goes to
`main`, and add #1702's changelog line: "yes". (2) Find why the NATS live test failed, refresh #1447 and fix the
conflicts in #1689 and #1692, pushing to the pull request branches only: "yes please". (3) Stop `monad-1` running the
YugabyteDB suite until #1521 is fixed: "yes, but this may need work from @testament to either debug or exclude
monad-1". The questions' wording is the session's; only the quoted words are the owner's. Not covered: a merge into
develop, `main` or evals/main, or a tag.

**2026-12-26 (one subject a cell, which may be a group; no host's specifics in the engine).** Asked "Should the engine keep to
one subject per test, where the subject may be a pair?", with yes recommended and nothing built until a host has a real case,
the owner: "Yes to all", and then "A subject may be a group, not just a pair. But it's the same thing". On evals of two
agents in one conversation, relayed by the Discodon session the same day: both are wanted, as separate campaigns (one agent
with a given partner, and the pair as one subject), and "I really hope none of those requires special case work in 3tears,
or 3tears knowing anything at all about our scenarios. It's ok if we need new features from 3tears [but] they must not leak
the specifics of discodon". Landed in `architecture.md` § Direction. The same "Yes to all" covered deleting the merged branch
`evals/first-line-1696` and filing two issues. Not covered: building any of it, a push of this entry into `evals/main`, or a
consumer's pin.

**2026-12-26 (the last review of the line-a-version build may be forced past the version check).** The budget of six full
review rounds was spent, and the follow-up review, which reads only the last fixes, refuses while the family version check
is red, as it is on the base too. Asked whether it may be run with `--force` over `9a157b7ea..c5e42bba3`, the owner: "Yes to
forcing the follow up". Built under `build-plan-evals-first-line.md` (#1696). Not covered: a larger review budget, a version
bump, or forcing anything else.

**2026-12-26 (a line for each version is approved, and merges into evals/main).** Shown six pictures of rendered pages, told
that the review had found five blocking faults, by then fixed, and asked "Are you happy with how the pages read?", which kept
the line for a cost or other score that is shown or likely, and "If the review passes, may I push the branch and merge it into
`evals/main`?", each with yes recommended, the owner: "Yep, looks great. Ship when ready. Ship meaning merge it into evals/main,
not develop." Built under `build-plan-evals-first-line.md` (#1696). The session reads "when ready" as a full suite red on
nothing but the version check, which the base fails too, and a review with nothing blocking. Not covered: `develop`, `main`,
the merge of any pull request, a tag, a release, or a consumer's pin.

**2026-12-26 (the guardrail build merges into evals/main; the nightly test fix joins #1692 after a review).** Asked two
questions, each with yes recommended: "May I push the guardrail work and merge it into `evals/main`, then delete its branch
and worktree?" and "May I add the nightly database test fix to #1692 once it passes an independent review?", the owner:
"Yes to all recommendations". The owner had been told that no reviewer saw the build's last small change (bf37ffafb), and
that a guardrail already declared at 0 gets stricter. Not covered: a merge of #1692 or any other pull request, a merge into
`develop` or `main`, a tag, a release, or a consumer's pin.

**2026-12-26 (a broken guardrail comes before "switch"; a guardrail of 0 means never).** Asked "When a version wins but
breaks a guardrail, should the page's first line say so before it says "switch"?" and "Should setting a guardrail to 0 mean
"never get worse"?", each with yes recommended, the owner: "2. Yes 3. Yes". Built under
`build-plan-evals-guardrail-first.md`. The rule that reads a 0 (any case on which the version did worse breaches it, with
no allowance for luck) is the session's own, and so are the words both print. Not covered: a push, a merge into
`evals/main`, `develop` or `main`, or a tag.

**2026-12-26 (where a test runs).** Asked whether to stop running even single test files on this machine while the pool is
up, the owner: "Use judgment. If a single test is light snd fast, sure, if heavy, use the pool. If it's too complex to
decide that, pool always is better".

**2026-12-25 (one word for a gap that is called: "shown"; a range's head gives no percentage).** Shown a page whose Billing
row read "Likely worse" at 2% luck, which counts as shown worse, and asked two questions, the owner: "1. Yes 2. Yes". So,
in the session's wording: (1) every gap the campaign calls, at 5% luck or less, reads "shown better" or "shown worse", in
place of "clearly" and "likely"; from 5% to 10% it reads "likely better, not shown"; over 10% it could be chance; the luck
figure stays beside the word. This replaces the bands approved on 2026-12-22 (under 1% clear, 1 to 10% likely). (2) The
head over a range reads "Likely range (adjusted for N comparisons)", and each range's exact level is in Methods. This
replaces the 2026-11-09 ruling that heads state the joint 95%, which is true of the calls together and of no one range.
Built under `build-plan-evals-more-than-luck.md`. Not covered: a push, a merge into `evals/main`, `develop` or `main`, or
a tag.

**2026-12-25 (#1691 rides 0.102.0).** While 0.102.0 was being built, the owner, in the metallm-deploy session: "this
one too: 3tears 1691 fixes 21 flaky tests". So #1691 (fix flaky tests at their causes, head 51b8e089e) is merged into
release/0.102.0, and the 2026-12-24 entry on what 0.102.0 carries gains it.

**2026-12-24 (a drop inside the accepted margin does not fail a build).** Asked "If a version is shown to be a little
worse, but also shown to be within the drop you said you'd accept, should the build still pass?", with the page to say
"shown worse, within the margin", and yes recommended, the owner: "yes". So the build fails on a drop only when it is not
shown to be inside the margin the campaign accepted. This is question 2 of `build-plan-evals-more-than-luck.md`;
Chunk 03 rests on it.

**2026-12-24 (what decides a campaign when nobody says).** Asked "When nobody says what decides a campaign, should it be
each test's pass rate, plus cost, speed or reliability if the question asks about them?", with yes recommended because
every further reading makes each one harder to call, the owner: "yes". So a campaign that declares nothing is decided by
each aspect's pass rate, and by the readings on cost, speed or reliability when its question names them; every other
measure shows its numbers with no word for better or worse. This is question 1 of
`build-plan-evals-more-than-luck.md`; Chunk 01 rests on it.

**2026-12-24 (a chart's colours are safe for a colour-blind reader).** Shown the round B report pages redrawn before the
truth wave merges, the owner, with a picture of a two-arm cost chart on the dark theme: "The pages you sent look great,
except color choices on graphs which I think are not colorblind safe". So the pages stand as drawn and the arm colours
change. The session's reading, not the owner's words: "safe" is every pair of arm colours, the control's gray among
them, 8 or more apart in OKLab x100 to a reader without red or green cones, and 15 for the first two arms; the arms keep
clear of the pass, warn and fail hues as before. Landed in the report kit's `kit.css` and measured by
`test_presentation_quiet_look.py`.

**2026-12-24 (page one's new first screen; money in cents under $100; no low-score line).** Relayed by the Discodon
session, which showed the owner a mock of the report's first screen and asked three things. The owner: "1. Yes, I like
that. There's some weird verbosity like "how to read this", where it could just say "The blue line is...". 2. Let's do
significant digits. $16.23 makes sense. $4576.23 does not make sense. Either include cents or don't, $994.5 also
doesh't make sense. Let's use cents if under $100, whole dollars otherwise. 3. I'm not sure what "warn" means here.
won't the user just see low scores? is there a reason to say "warning: all scores are low"?" So: the mock's design is
approved (a strip of what to do, how sure, what switching costs and what would change this; a likely range drawn in
each quality row); a caption starts with the fact, with no lead-in label; money prints exactly two decimals under $100
and whole dollars from $100, which replaces the two-significant-figures ruling of 2026-11-07 for money; no line warns
that every score is low. The sessions' inferences, not the owner's words: the lead-in rule covers other lead-ins of
that kind, and an amount under one cent keeps the per-1,000 scaling so none prints as $0.00. Nothing here grants a
merge or a paid report write; rendered pages go to the owner first.

**2026-12-24 (a pass is the aspect's own checks; the conversation score leaves the switching list; land it).** Relayed by
the Discodon session, which recorded it in its own rulings file. It asked four things, each recommended yes: (1) the
checks that make a pass on each of its three aspects, everything else reported on its own row; (2) two sentences for its
judge's instructions; (3) code instead of the judge for some voice rules; (4) the judge's 1-5 whole-conversation score
leaves the "what switching would change" list and stays in the full table, which reverses part of what he asked for on
2026-12-23. The owner: "1. yes, good finds. make this accurate! / 2. yes / 3. yes, be careful of multilingual concerns!
/ 4. yes", then "please just run and land this!" For this package: an aspect declares its pass checks (goal checks,
judged criteria and host measures alike), and a build merges into evals/main through the normal gates without stopping
to ask. The sessions' readings, not the owner's words: a pass rule declared after results is disclosed as set late with
the every-check figure beside it; with no rule declared nothing changes; a check measure declared a guardrail stops
failing trials only under a declared rule. Not covered: a paid run or report write, a tag, a merge into develop or
main, replacing the strict statistical test, or reordering the judge's prompt.

**2026-12-24 (what "shown" promises; "maybe" over 10% luck; the wave's landing plan; the certification).** Asked in one
closing list, the owner: "Yes to all, except possibly 4. I still worry that this "certification" is empty ceremony that
burns wall clock. Is it truly useful? If so great, keep it and do it." So, in the session's wording: (1) "shown better"
and "shown worse" promise that the gap is more than luck on the cases tested, and the page says it can miss a kind of
failure never tested; "safe to switch" claims keep the stricter test; (2) "maybe better" and "maybe worse" read "no clear
difference" where the luck figure is over 10%, with the figure still beside them; (3) the pages sent merge as they are;
(4) develop merges into the wave before its last checks. Item 4 of the plan (certify, run the suite, merge, push) is
approved except the certification, which stays only if the session finds it useful. The session's finding,
told to the owner the same day: not useful as a gate (62 runs since 2026-11-22, about 27 hours, no claim failed), so the
committed certificate, its staleness rule and the tag check are removed and the simulations run by choice. That ends the
2026-12-23 ruling that a tag is held to the deciding files. Housekeeping is approved too: a
backlog item for the flaky `test_delta_fold.py` test, and deleting the merged remote branches. Not covered: a merge into
develop or main, a tag, or a paid run.

**2026-12-24 (a loop hold of a few milliseconds is judged by the best of three; relayed).** Relayed by the coordinating
session, not heard directly in the session that recorded it. Asked whether a test that bounds a loop hold of a few
milliseconds may pass if any one of three runs of the same work is under the limit, the owner: "yes, again as a PR to
open but not merge". No limit changes: a hold the code makes is in all three. Landed in `own_hold()`
(`packages/core/tests/own_hold_support.py`) and `docs/testing.md`.

**2026-12-24 (what 0.102.0 carries).** Asked in the metallm-deploy session whether 0.102.0 should hold #1676, #1677,
#1637, the fix for tool arguments that accept an empty call their code refuses, #1645, #1646, #1651, #1623 to #1625,
#1685, #1661 and scriob's two asks (a public renderer for the default metrics registry, and a per-attempt close hook
in `@3tears/web-chat`), holding #1643 for a design talk and leaving #1447 out, the owner: "Yes to both". The
question's wording is the session's; only the quoted words are the owner's.

**2026-12-23 (a tag is held to the deciding files).** Relayed by the Discodon session, which recorded it in its own
rulings (0371f2442). The owner asked whether certification serves a real purpose. Discodon showed: claims failed only on
2026-11-18 while being written; no committed certificate since has a failing claim; seeds are fixed, so a rerun over
unchanged deciding files reproduces the same counts; yet the tag check refused a tag when any of the 542 files the
certification imports differed. The owner: "Yes to all recs", to three recommendations: (1) Discodon certifies once for
its report branch, after it merges this wave's evals/main; (2) the tag check (`scripts/check-stats-certificate.py`, the
release workflow, the pre-push hook, docs/testing.md) reads the files that decide the numbers, as
`test_stats_certificate.py` already does, not the whole closure; (3) Discodon adds certified claims for the luck figure.
This amends the 2026-12-01 ruling that a tag is held to the whole closure. Only the four quoted words are the owner's;
the rest is the sessions' wording. Found while building (2), and sent to Discodon for the owner: a rerun does not
reproduce the counts of the cut and second-interrupt claims, where the clock decides which cells a cut strikes; and 48
of 223 claims run through the runner, the engine and the stores, which no check now holds. Chunk 15 of
`build-plan-evals-burndown-w1.md`.

**2026-12-23 (run through evals/main).** The owner, stepping away: "Please run as far as you can, including merging to
evals/main and updating the PR to develop, but do not merge to develop."

**2026-12-23 (seven asks, "Yes to all").** Asked seven things in one closing list, the owner: "Yes to all". The asks,
in the session's wording: (1) merge `evals/luck-final` (1362e1759: certificate 257/257, suite green, review clean) into
`evals/main`; (2) start the YugabyteDB suite re-measurement (Chunk 05 of `build-plan-test-speed.md`) on the pool, once
no CI YugabyteDB run is on it; (3) the 48 product claims and the 22 engine claims re-run when runner, engine or store
files change (Discodon builds the `certify_stats.py` subset option, this session the trigger); (4) a plain replay
refuses a client at another temperature (#1659); (5) the devcontainer gets `libzstd-dev`; (6) the comment at
`.testament.toml` lines 446-451, now false, is corrected (that comment only); (7) the merged branches are tidied and
the two branches the advisories named (`fix/reply-arrow-first-build-unmeasured`, `fix/keyset-postgres-page-plan`) are
decided by this session. Nothing here grants a merge into develop or main, or a tag.

**2026-12-23 (three follow-ups to the luck work, asked in the Discodon session).** That session put seven asks with
its recommendations; three are this repository's: correct the three exemplar notes of the analyst skill (r1, r2, r3
give "no control" as the reason for no table), with a new skill digest and an unmeasured `PROMOTIONS.toml` entry;
withhold the luck figure at exactly one and a half times uneven trials (6 against 4, 3 against 2), a second
certification; and a subset option in `certify_stats.py` so the product claims can be rerun when runner, engine or
store files move. The owner: "Yes to all, including flaky test". Landed on `evals/luck-uneven`
(`build-plan-evals-luck-uneven.md`). Nothing here grants a merge, a pin move or a tag.

**2026-12-23 (the luck follow-ups merge into evals/main).** Relayed by the Discodon session, which recorded it in its
own rulings file: asked "Merge evals/luck-uneven into 3tears evals/main?", the owner: "1 yes". The merge is of
fa37e2d19 (certificate 257 of 257, whole unit suite green, review clean, as that session reports). Not covered: a
merge into develop or main, a tag, or Discodon's pin move. The owner gave the same answer in this session, to the same
question: "1 yes".

**2026-12-23 (the product claims are checked by judgment; a measurement never holds Discodon).** Shown that the six
product jobs are 1,805 of the certification's 2,280 shards and asked how their re-run should fire (nightly, at every
tag and pin, or at a tag over a named list of files), the owner: "We're making this too complex. It should just be a
judgment call to run when there are major changes." So no trigger, record or check is built: `certify_stats.py --jobs`
is run by choice after a major change to the runner, the engine or the stores, as `docs/testing.md` already says. This
narrows ask (3) of the 2026-12-23 ruling on seven asks, "Yes to all". Asked whether to run the YugabyteDB suite measurement while CI's own
YugabyteDB jobs are on the pool, the owner: "Yes wait, but don't block shipping to discodon".

**2026-12-23 (#1659 ships; two recording clients on one file wait for #1672).** After five review rounds on #1659, every
finding left was about two recording clients sharing one file or a file replaced under a client mid-run: duplicate ask
numbers (the same on `evals/main`, reproduced there), a client that pays once when its file is replaced at another
temperature (the same on `evals/main`), and a client refused on what it held once its file is removed or replaced (new
on the branch, and it needs another client to remove or replace the file mid-run). Three ways of reading the file again
before a call were built and removed. Asked whether to ship #1659 as it stands with those findings deferred to #1672
(the session's recommendation), fix two-client recording inside the branch, or park it, the owner: "yes to recs". The
third finding ships as a known limit, stated in the changelog. The question's wording is the session's; only the quoted
words are the owner's.

**2026-12-23 (#1659 merges into evals/main).** Relayed by the Discodon session, which recorded it in its own rulings
file. It asked the owner: "Should #1659 merge into 3tears? Recommend yes, once that session confirms its full test
suite passed on the final version." The owner, answering three numbered questions at once: "that's all good, except the
"in its favor" table isn't clear about what "it" is." The exception is about the report's layout. The whole unit suite
passed on f578c25f2, the commit merged (76,922 passed, 0 failed). Not covered: a tag, a release, or a merge into develop
or main.

**2026-12-23 (a decision headline says quality as well as cost; #1675's limits).** Relayed by the Discodon session and
quoted on #1675. On the first production report written on `evals/main`, the owner: the judge's higher conversation
scores seem "to indicate that quality is better on 1214, but this wasn't reflected in the initial heading", and
"Marginal quality gain for signifcantly higher price" is a fair call "but the heading is only price". For that report,
saying "1214's quality is mixed" beside the cost in the headline was approved. On the shapes a rule must cover:
"please keep in mind what it would look like with more than control + one experiment. What if there were control, two
experiments? Or just 3 options, none of which are the control. We don't  have to solve all of this now, but don't
over-optimize for this one report". The slot keys `in_its_favour` and `against_it` are kept, and their old printed
titles are not quoted in new instruction text; the page's layout and printed titles are the Discodon session's branch.
Landed in `writing.md` (the headline) and `editor.md` on `evals/report-editor-reversal-1675`. Not ruled by the owner,
the session's own reading of #1675's "Done when": a finding that reverses an earlier one blocks nothing, in place of a
third revision.

**2026-12-23 (the YugabyteDB batch groups go to develop as a pull request).** Asked whether to open a pull request into
develop for Chunk 05 of the test-speed plan (the tests that share a migrated schema run in one batch on YugabyteDB;
measured at 34,062 s of test time against 64,891 s ungrouped), the owner: "yes open PR but don't merge it". The
maintainer merges. The question's wording is the session's; only the quoted words are the owner's.

**2026-12-23 (YugabyteDB runs on a merge, not on every push to a pull request).** Every push to a non-draft pull
request into develop or main started a whole YugabyteDB run on the shared pool, and four were competing for it for four
hours. Asked (the session's wording) whether to stop pull-request pushes from starting a YugabyteDB run, the owner:
"Yes please draft a pr to do that"; then: "Can we move the trigger to be on merge to develop or main rather than push to
the PR?" This amends the 2026-12-15 test-speed ruling, which put the run on every pull request into develop or main: it
now runs on a merge into either (`yugabyte-on-merge.yml`), nightly, and through `check-all.sh --boundary`.

**2026-12-23 (every 3tears setting is named `THREETEARS_`; relayed).** Relayed by the scriob session, not heard
directly in the session that recorded it: 3tears defines its settings and reads them only under `THREETEARS_` names.
A setting with a foreign or missing prefix is a 3tears setting with the wrong name, and it gets a clean rename, with
no fallback to the old name and no deprecation shim. Pace had already applied it to
`FOURTEENAIBOTS_NATS_USER_JWT_TTL_SECONDS` (renamed on `fix/nats-key-watch-renewal-handover`). Landed in
`tests/enforcement/test_settings_are_threetears_named.py` and the v0.101.0 CHANGELOG entry "each setting 3tears reads
is named `THREETEARS_...`".

**2026-12-23 (a write's USING / FROM tables are reads).** Asked "Should the no-whole-reads gate also judge the
USING/FROM tables of an UPDATE or DELETE as reads, in v0.101.0?": "1 yes". So in 0.101.0 every data relation an
`UPDATE ... FROM` or a `DELETE ... USING` names beside its target is judged as a `SELECT`'s relation is, bounded or
not: one read by no key of its own, no join to a keyed relation and no partition bound is reported; bound rows
(`unnest($1::uuid[]) AS u(id)`) read no table; a whole read of one (a dedup's self-join before a unique index) takes
the exemption or declaration a read takes. Landed in `threetears.enforcement.no_whole_reads.sql` (`_judge_write`,
`_source_reads`), tests in `packages/enforcement/tests/no_whole_reads/test_write_sources.py`; PR #1657.

**2026-12-23 (a table bounded by one story reads whole, in 0.101.0).** Asked in the metallm-deploy session whether
to add the "bounded by one story" category of accepted whole read to the no-whole-reads gate in 0.101.0: "yes, but
why wait to 101.1? Is there a reason we can't do it now?" So the category ships in 0.101.0: a table that holds one
partition's derived rows alone, rebuilt from that partition's source (scriob's world-graph index, one story's rows),
declared in `NoWholeReadsConfig.partition_bounds` with its partition and reason, its every read let through printed
on each run. #1653's two gate fixes (a Python module's DDL replayed in source order, a column's inline `REFERENCES`
a foreign key) ride along in the same release at the owner's ask for fixes in this release. Landed in
`threetears.enforcement.no_whole_reads.partitioned` (applied per relation through `sql.Reader.partitioned`) and
`threetears.enforcement.no_whole_reads.schema`, tests in `packages/enforcement/tests/no_whole_reads/`
(`test_partition_bound.py`, `test_inline_references.py`, `test_migration_order.py`); PR #1657, change
`.prawduct/changes/no-whole-reads-partition-bound.md`.

**2026-12-23 (a no-thinking call on the Claude CLI route goes at low effort).** Asked whether metallm's cheap stages
should run at `low` effort on the Claude CLI subscription route when they ask for no thinking (a call that passes
`thinking={"type": "disabled"}` and names no effort), where the API route sends `high`: "yes". On a model that refuses
disabled thinking (Sonnet 5.6), the CLI drops the parameter and the model would otherwise think at `high`; the
cheapest effort stands in. Every other call keeps the API route's default. Lands in
`packages/models/src/threetears/models/providers/claude_cli.py` (`_default_effort`, `_EXPLICIT_NO_THINKING_EFFORT`).

**2026-12-22 (one red test on `evals/main` until the shared certification).** The wave 0 review (rev-20261222T224009Z-b371facc)
blocked on `test_stats_certificate.py::test_the_certificate_is_current`, red because wave 0 changes files that decide
certified claims. Asked whether `evals/main` may carry that one failing test until Discodon's certified report branch
merges, instead of certifying wave 0 alone and then again after that merge, the owner: "Yes 1 is fine". It covers this
test only and ends when that certificate lands; any other red still stops a merge. The Critic's verify-resolutions pass
on this work may run past this one red for the same reason (*this session's reading*, as on 2026-12-18).

**2026-12-22 (#1235: a model reviewer's rating older builds cannot read).** Told that the fix for #1235 (a model
reviewer's blind-read rating names its read and served model, and no later read replaces an earlier one's) stores ratings
an older build refuses on their id and `source`, so a query that loads one fails there, and that a host must therefore
upgrade everywhere before running another model review and cannot roll back past it, the owner was asked whether it may
ship, with the upgrade order in the release notes and a direct warning to Discodon: "yes to all". A recorded exception to
the additive-minor rule, as #1587's was on 2026-12-18. Existing ratings and people's ratings are untouched.

**2026-12-22 (the eval backlog burn-down, all six waves planned).** Shown the program (`program-evals-burndown.md`) and the
plan for waves 0 and 1 (`build-plan-evals-burndown-w1.md`), and asked three things, the owner: "Yes accepted now".
(1) Start waves 0 and 1: merge them into `evals/main` once reviewed and once Discodon has answered, and close the 12
issues with nothing to build (#1618 only after #1447 merges, #1134 only after Discodon's report branch does). (2) Two
quick-path behaviours stay: the function under test does not receive a case's id, stratum or world (#1224), and the
"your runner returns nothing" refusal keeps reading the function's source, the one exception to "declaration read,
never source" (#1216). (3) The recommendations for waves 2 and 3 in the program's decision table are accepted now. Four
were put to the owner in full: a paid report goes on after one read action breaks, logged and named on the report, and a
second failure of the same action ends it (#1635); a cell may reserve less than its web step's worst case where the host
states an expected size, its last claims going unchecked if it outgrows that (#1588); an out-of-run spend row may store
its search count, an optional core field (#1616), which the 2026-12-21 "no stored units for written-over attempts"
ruling does not cover; and the late-question gap is fixed with one optional stored field (#926), replacing the
2026-10-23 choice to disclose it only. *Not asked, so not granted:* wave 5 (the structure work paused 2026-11-24 and the
re-root), any paid run, and moving a claim fingerprint before Discodon says so.

**2026-12-22 (a report says how likely luck is).** On a specimen of page one for Discodon's round B report, the Discodon session asked whether a
written report should show how often luck alone would give a gap ("6% of the time"), in three bands (under 1% clear, 1-10% likely, over 10% could
easily be chance) explained once, with a short page one and folded caveats, and whether the report's verdicts may use that figure, the strict
test staying for automatic decisions. The owner: "Fantastic, please also be sure this kind of thinking and logic is in the instructions used for
the report, so we don't just do a one time fix of this particular report", then "Yes this is a huge improvement / Yes to using luck figure".
Built under `build-plan-evals-report-luck.md`. Not granted: merging into `evals/main`, `develop` or `main`, or a tag.

**2026-12-22 (a tenant's own name in its create and rename audit details; relayed).** Relayed by the scriob session,
not heard directly in the session that recorded it: a tenant's own name, an admin-chosen organization name, may appear
beside its tenant id in `tenant.create` and `tenant.rename` audit details. No other tenant event takes it:
`tenant.member.*`, where a name may be a person's, still refuses a `name`. Landed in commit d3304a6b6, in
`packages/agent/audit/src/threetears/agent/audit/anonymize.py` (`_BUILT_IN_FAMILY_IDENTIFYING_ALLOWED`), with the
change record `audit-tenant-name-and-ledger-store-pin`.

**2026-12-22 (support models, don't track them: request settings come from the provider).** On the Claude Sonnet 5.5
and 5.6 tool turns that failed every time (a thinking block bound to another conversation, a forced `tool_choice`,
thinking disabled, and LangChain's 4,096 output cap), the owner: "we don't want to track every model in 3tears, we want
to support them, so we shouldn't be putting in special sonnet stuff we should be putting in stuff that handles models
like those properly". He then asked that temperature and `top_p`/`top_k` be covered the same way. Landed on
`feature/model-settings-negotiation`: the negotiation moved to `threetears.interfaces.negotiation` and every chat model
`threetears.models` builds over HTTP applies it to each request body, learning a refusal per (provider, endpoint,
model). Temperature is the `accepts_temperature` and `temperature_beside_reasoning` facts; `top_p`, `top_k` and every
other sampling parameter are one `parameter` refusal read by the name the provider gives, plus the router catalogue's
unlisted parameters and Anthropic's "cannot both be specified". No static capability row states a request setting any
more (Anthropic, OpenAI and OpenRouter rows alike), and the evals per-model regex table is gone. *Cost, as the review
recorded it:* a fact no provider publishes (temperature on the Claude 5.5 and gpt-6 rows, verified against the live API
on 2026-11-20 and once written into those rows) is now learned again from a 400 and one resend, once per process (each
worker, after each restart). *Logging (this session's decision under the ruling):* a fact learned where nothing declared
it is routine and logs at INFO; a refusal that contradicts a declared or published fact stays at WARNING, so an
operator still sees a provider changing what it takes.

**2026-12-22 (a merged pull request's CI is cancelled).** Two YugabyteDB CI runs of merged pull requests (#1558, #1629)
had held the testament pool for up to 100 minutes. Asked whether to cancel both, and whether CI should cancel such runs
when a pull request merges, as a small pull request of its own: "1 yes", then "2 yes". Lands in
`.github/workflows/cancel-closed.yml`.

**2026-12-22 (monad-1 is ours to look after).** Asked to tell monad-1's owner about the YugabyteDB suite's stalls
there, the owner: "We have to solve this ourselves, those slots were gifted in the condition he not have to manage it.
What can we fix our side, or in testament?" So a fault that shows on a lent runner is fixed in this repo or in
testament, and its owner is not asked to act.

**2026-12-22 (the unit suite's retry goes back).** Asked whether to restore the retry in #1558 and #1447: "Yes retry
back in both, after confirming it does not in fact hide flaky tests. I think the opposite is true: without the retry,
nothing logs the fact failed once and passed the second time, because models or scripts will just retry themselves or
make some trivial adjustment and find it works, while with the retry flag it's stored in testament history". This
withdraws the 2026-12-21 "no retry of failed tests" ruling, except its `packages/iam` fix. *Confirmed the same day from
testament's history (this session's finding):* `test_real_size_reads_and_writes_name_the_same_rows` failed and passed on
its retry on 2026-12-15, and both attempts are stored, the first with its text, and counted as a flip, which is what the
flaky ranking reads. `test_an_answer_crosses_as_arrow_never_python_objects_a_row` failed on 2026-12-17 in a run with no
retry after it: the failure is stored, no flip is counted, and its next run was of another tree. So a pool failure is
always stored, but without a rerun of the same tree nothing calls it flaky; a rerun off the pool stores nothing.

**2026-12-22 (a pass on a second try does not block; #1379 was correct).** Asked whether a test that only passes on a
second try should block the work (`flaky_policy: block`), the owner: "No, I spoke to the maintainer and he agreed the
previous flake PR was correct. We must never allow models to ship by declaring a red test to be a flake, but that isn't
what the pr did. Blocking on flakes doesn't help, a flake that fails 1/10 of the time will just pass the first try the
second time". So `flaky_policy` stays `warn`, and no agent may clear a red test by calling it a flake: only a recorded
rerun that passes says so. *Reading (this session's, not the owner's words):* the PR meant is #1379 (`--retry-failed`),
so the reason for the 2026-12-21 "no retry of failed tests" ruling no longer holds. Whether the retry goes back
into #1558 and `evals/main` was put to the owner the same day; until answered, nothing is restored.

**2026-12-21 (.32 tagged past #1555).** The whole suite on the `.32` integration tree (1929a68a0, certificate d1bb5f0fe)
had one red outside the 12-18 version-check ruling: #1555 (`test_rebuild_streams_speed_at_real_size`, 1.72x then 1.70x
against its 2.0x margin, both on markpace-mbp). The `.31` to `.32` diff touches only evals, which that test does not run.
#1549 failed once and passed when retaken. Asked whether `discodon-search-extract.32` may be tagged past #1555 on this
tag only, the owner: "Yes please do". It covers that one red on this tag only.

**2026-12-21 (#1618 reaches evals/main).** Asked whether #1618, which the 2026-12-21 ruling "#1618 upstream, tagged as `.34`" kept to the Discodon
tag, should
go into `evals/main` so the two lines don't drift apart, the owner: "yes to all". Its own commits only; the rest of
that tag's line (#1597's work) lands through #1597.

**2026-12-21 (#1618 upstream, tagged as `.34`).** The owner to the Discodon session, asked whether to fix the
estimate's spend mode and the search ceiling upstream (#1618, then a pin move) or in the host only: "Yes upstream fix"
(recorded in Discodon's `.prawduct/owner-rulings.md`, 2026-12-21, "Chunk 03 of the search budget"). Relayed by the
Discodon session, whose reading this is, not the owner's words: it covers #1618's two additive changes and a Discodon
tag on `integrate/discodon-search-extract` that is `.33` plus them, under the same bounds as the `.33` ruling. It does
not cover other commits riding along, a move onto `evals/main`, or #1615 (a resumed run's mode), which goes back to the
owner first if it must share the mechanism. Building it also passes the sweep's own mode to its per-arm quote: a sweep
quotes its arms through the same `quote_launch`, so that call is part of the change, not a separate one.

**2026-12-21 (#1555 leaves the evals line).** Applied, not asked again: develop's v0.100.0 sizes a rebuild's parts by
rows (2.37x one stream on PostgreSQL, 2.95x on YugabyteDB, against the 2.0x bar), and the 2026-12-18 ruling held
#1555's own fix back until it passed that bar (it read 1.79x). Merging develop v0.100.1 into evals/main takes develop's
rebuild and its tests, and drops #1555's.

**2026-12-21 (no retry of failed tests).** The maintainer refused #1379 on 2026-12-17: a retry that records green hides
a flaky test instead of fixing it. Told that #1558 and #1447 carry the same retry (`[suites.default.retry]
failed = 1`, chunk 03) and asked whether to drop it from both, close #1379 and fix the 25 µs `packages/iam` test, the
owner: "yes to all". This withdraws part (2) of the 2026-12-15 test-speed ruling (the retry; fixing the worst flakes
stands). The same answer covers bringing #1558, #1601 and `evals/main` up to date with develop and pushing them, and
taking #1618 (tagged in discodon-search-extract.34) into `evals/main`. Not granted: merging into `develop` or `main`.

**2026-12-21 (the search-billing verify pass runs past the version checks, under the 2026-12-18 ruling).** Applied,
not asked again: the whole run of the base tree (evals/search-billing-base with the Critic's fixes, a70ca5345 + the
change) passes the default suite, and the release suite fails only
`test_the_workspace_declares_an_honest_version` and `test_the_check_reads_the_ledger_the_caller_gate_reads`, the two
the 2026-12-18 ruling covers. The recorder refuses that run as evidence, so verify-resolutions of
rev-20261221T153902Z-130e42a7 runs with `--force` under the ruling; any other red still stops the merge.

**2026-12-21 (no stored units for written-over attempts, for now).** Relayed by Discodon: asked whether to keep the
units of an attempt a row is written over (a core schema minor on `EvalResult`), the owner said no for now. Discodon
reads `SpendByMode.attempts_units_unknown` and discloses it in its allowance's refusal; a Discodon backlog item tracks
revisiting it.

**2026-12-21 (a search a port answered without searching bills no query unit).** Relayed by Discodon (owner's choice,
verbatim: "Fix in 3tears (Recommended)"): the engine bills a claims search that made no live search as 0 `query`
units, so the stored judge rows' units equal the live searches made (Discodon's monthly allowance of 1,000
development searches). The ruling covers this billing change only; Discodon asks the owner separately before it
moves its pin past d1bb5f0fe. The `spend_by_mode` units read rode along at Discodon's request, as the user's
"@discodon may need help with search feature" allowed.

**2026-12-21 (the burn-down's review runs past the version checks, under the 2026-12-18 ruling).** Applied, not asked
again: the owner's 2026-12-18 ruling ("Yes those fails are normal... please continue", recorded on
evals/claims-nominate-1587) covers `test_the_workspace_declares_an_honest_version` and
`test_the_check_reads_the_ledger_the_caller_gate_reads` until the evals line takes v0.98.0. Both fail on merge-base
a70ca5345 too; in the whole run of 38e590f17 (2026-12-21T14:45Z) those two alone failed. The
verify-resolutions review runs with `--force` under it; any other red still stops the merge.

**2026-12-21 (#1485 part 1 stays in the burn-down).** Asked whether #1485 part 1 (`campaign_disposition` replies with
the disposition the call recorded, not the last one the campaign holds), which rode chunk 04 with #1501 outside the
approved waves, stays in the merge into evals/main, the owner: "Yep keep". Part 2 (conditional writes across
processes) stays open.

**2026-12-21 (an arm that answered nothing exits 1).** Asked whether a comparison in which one arm answered nothing
(its runner raised on every case) should exit 1 rather than 0, which an earlier contract test
(`test_the_file_door_exits_1_only_where_no_arm_had_an_answer_graded`) pinned and #1239 left open (0 or 1), since #1209
item 5 names exit 0 there a CI trap, the owner: "Yes 1". Exit 1 now means a run did not complete or an arm had no
answer graded; that test changes with the rule.

**2026-12-21 (eval backlog burn-down).** Offered a plan for the eval backlog, verified against evals/main a70ca5345:
Wave 0 closes the issues already done there and comments what is left on the partly done ones; Wave 1 fixes what hurts
Discodon production (#1343, #1501, #1608, #1257, #1328; #1604 waits for #1597); Wave 2 fixes the quick path's wrong
numbers and exit codes (#1214, #1239, #1240, #1210, #1213, #1499, #1258, #1221, #1253); then flakes and the medium truth
fixes. Asked (1) to close the six done issues and comment on the rest, (2) to build Waves 1 and 2 on branches off
evals/main with parallel builders on a cheaper model, merged into evals/main by us, and (3) whether #1446 promotes
`ClaimRecutRequest` and `ClaimRecutter` from provisional to host-contract, the owner: "Yes to all please".

**2026-12-20 (#1603: Chunk 04 goes to a tag under the 12-18 version-check ruling).** The owner to the Discodon
session, relayed: "Great please work with @3tears to get it done", replying to the plan to build and tag #1603 so
Discodon moves its pin; and to this session: "please help them". The 12-18 ruling on #1587 Chunk 03 covers
`test_the_workspace_declares_an_honest_version` and `test_the_check_reads_the_ledger_the_caller_gate_reads` "until the
evals line takes v0.98.0", and the line is still on 0.97.0. Chunk 04's verify-resolutions review
(rev-20261218T223952Z-9404a1dd's fixes) therefore runs with `--force` past those two failures, and the Discodon tag `.32`
follows. This is the session's reading of the two statements, not new owner words. Any other red still stops the commit
and the tag.

**2026-12-18 (#1587: a new nominated_by value ships as a minor).** `GradedClaim.nominated_by` is a closed vocabulary, and
the versioning rule makes a new member a major; a core major is a baseline reset that refuses and deletes every stored core
document, Discodon's included. Asked whether `nominated_by="criterion"` (a claim a criterion opted in with
`WebBudget.nominate = "uncited"` sent to the web check) ships as core minor 15.39, a bounded exception under which a 15.38
build refuses, by name, only a trace graded under the opt-in, or as a core major, the owner: "Minor 15.39". The exception
covers this value only; MIGRATIONS, the versioning ledger and the CHANGELOG say which read it is false for.

**2026-12-18 (#1587: ask 1 before item 3).** Asked whether item 3 (an uncited claim the judge did not doubt is re-asked
against its entity's key facts before the web decides it) is built before ask 1 (the undetermined share split by cause),
the owner: "Yes" to keeping the order, ask 1 first. Item 3 bites only a keyed arm that opts in to `"uncited"`; Discodon's
no-key arm is unblocked by ask 2, and its keyed arm stays on `"doubted"` until item 3 lands.

**2026-12-18 (#1587's verify-resolutions review runs past the version checks).** Asked whether the verify-resolutions
review of the final review's fixes (rev-20261218T130639Z-0fb6afd4) may run with `--force` while
`test_the_workspace_declares_an_honest_version` and `test_the_check_reads_the_ledger_the_caller_gate_reads` fail, both
failing on merge-base a70ca5345 too because the evals line has not taken develop's v0.98.0, the owner: "1 yes". It
covers those two failures only (whole run 14:05Z, 74,741 passed); any other red still stops the commit, and the whole
suite runs again at the PR.

**2026-12-18 (#1587 Chunk 03 runs past the version checks).** Asked whether Chunk 03's review (final
rev-20261218T150019Z-d080a328, blocking R-1 on the saved test evidence) and the Discodon tag `.31` after it may go ahead
while `test_the_workspace_declares_an_honest_version` and `test_the_check_reads_the_ledger_the_caller_gate_reads` fail,
both failing on the merge-base because the evals line has not taken develop's v0.98.0, the owner: "Yes those fails are
normal... please continue". It covers those two failures only, until the evals line takes v0.98.0; any other red still
stops the commit and the tag.

**2026-12-18 (the report writer's paid check is a judgment call, not a file list).** Discodon asked 3tears-evals to
declare the report writer's file set, so its Stage 5 would buy the paid analysis-gen check only when those files change
between pins. The writer's static import closure is 493 of the 509 `.py` files in evals, and it also reads the analyst
skill's `.md` files, so no narrower list is a fact. Asked whether the trigger should instead be a runbook step (the
release agent reads the evals diff between pins and judges whether it changes what the writer sees or how it writes,
records the call and a one-line reason in the release notes, and the check also runs on a fixed backstop schedule),
the owner: "Yeah, I think that's right. Let's try it. The cost of being wrong is low." 3tears-evals declares no
writer file set; the step and its backstop live in Discodon's runbook.

**2026-12-18 (the report writer's paid check has no backstop).** Amends the 2026-12-18 ruling that the report writer's paid check is a judgment call. Told by Discodon that the
check's ~20-30 recorded runs caught no writer regression (five failures: infrastructure, a flake, a harness API break),
the owner confirmed to the Discodon session, which relayed it, that the paid analysis-gen check is a release-time
judgment step with no scheduled backstop: "too much complexity for little benefit".

**2026-12-18 (release velocity: four answers).** An audit of recent releases (develop-to-tag latency up from under half
a day to 13-17 days; 8 of 11 release runs since 11-30 failed the pool unit gate on a tree byte-identical to a develop
commit CI had passed; 9 of 30 sampled red CI runs were the API-growth gate between releases) put four questions. The
owner:
(1) At tag time, reuse a passing pool verdict for a commit with the identical tree (pool verdicts only, never the
GitHub-shard fallback), and run only the checks a tag changes: "Yes". This amends the 11-30 release-gate design.
(2) `test_the_workspace_declares_an_honest_version` stops failing PRs into develop between releases; it stays a hard
gate in the version-bump PR and in `release.yml`, where a version is chosen, so API growth still cannot ship without a
minor: "Yes". The 2026-10-19 ruling (the maintainer sets versions at release) stands.
(3) Delegating merges of mechanical release PRs, or a fixed release cadence: "Leave these alone".
(4) Landing the evals line (#1447) into develop in slices: "Slicing makes sense if there are parts we're confident are
stable, and other parts still in flux". Slice only what is shown to be stable; what is still moving stays on evals/main.

**2026-12-18 (#1522: the 22 engine claims re-certify when their code changes).** Since 12-01, 201 of the 223
certificate claims gave identical counts on every run and 22 (the engine drain and cut claims) changed on every run,
so #1522's exact-output fingerprint cannot cover those 22. Asked whether they (a) re-certify only when a file on the
engine/drain path they exercise changes, or (b) certify once per family release, the owner: "a makes sense".

**2026-12-18 (the back-merge PR without a release token).** A PR opened by a workflow with `GITHUB_TOKEN` runs no CI,
and the Actions setting that lets a workflow open PRs could not be read. Asked whether the owner would create a scoped
`RELEASE_PR_TOKEN` secret, the owner: "I can't do that, we need to work around for now". So `release.yml` checks that
the tag and the GitHub Release exist and prints the next step; the releaser opens the `main` -> `develop` PR from
their own checkout with `scripts/release-followup.sh <tag>`, so the PR is theirs and its CI runs.

**2026-12-18 (slice 2 of the evals line lands without #1555).** The core and search fixes that exist only on evals/main
go to develop the way #1558 does (one branch, a PR into develop, the same branch merged into evals/main). Asked whether
#1555's fix (1.79x on its one run against a 2.0x bound) rides in it, the owner accepted the recommendation: land #1559,
the #1509 keyset test and the #1463 held-cap tests now, and #1555 once it passes its bound.

**2026-12-18 (#1603 rides #1597).** The owner: "build 1603 as part of the 1597 PR". The confirmed-share-of-checked
claims ask (#1603) is Chunk 04 of `build-plan-evals-claims-nominate-1587.md`, on `evals/claims-nominate-1587`, with no
PR of its own.

**2026-12-17 (the v0.96.7 ledger tests, the date-and-float-column-types branch).** Shown that the review of the
branch stacked on the filtered-store-contracts one blocks on the same three tests, run again that day and failing
for the same cause on develop, and offered two ways out (1: an override for this branch, which changes no code;
2: the maintainer adds the two missing 0.96.7 sections on develop), the owner said: "1." So that branch's review
runs with `--force` for those three alone; any other failing test still blocks.

**2026-12-17 (#1447's last review runs past the version check).** Asked whether #1447's verify-resolutions review may run
with `--force` while `test_api_growth_requires_a_minor_bump` is red, and the branch then be pushed, the owner: "yes to 1".
It covers that one failure, the only one in the recorded run of the fixes; any other red still stops the
push, and a blocking finding is fixed first. The 0.98.0 bump stays the maintainer's (2026-10-19), and the owner tells them
that #1447's required check waits on it.

**2026-12-17 (develop merged back into #1447, then #1558).** Told that develop moved overnight (#1507, v0.97.0 and two
hotfixes) and that #1447 and #1558 now conflict with it, the owner: "Yes to all. We cannot merge into develop, but we can
merge develop back to our work". (1) develop is merged into `evals/main` (#1447) first, then into
`chore/test-speed-develop` (#1558), each gated and pushed. (2) The owner asks for a reviewer on #1447. (3) The owner drops
brooks-nuc's `exclusive` label on that host. Not granted: merging anything into develop.

**2026-12-16 (testament's caching advice folds into the test-speed PR).** The owner: "there should be a new gh issue from
testament with advice on test caching that we can fold in to the existing test PR". The issue is #1567 (lazy package
roots for `threetears.evals.schema` and `threetears.evals.kernel.host`); the PR is #1558. The wider test-caching sweep
still follows #1558's landing (owner, the same day).

**2026-12-16 (.28 past the two timing reds; #1447 brought up to evals/main).** Told that Discodon confirmed
`integrate/discodon-search-extract` at 0daa55f05 and that everything on it is green but two `integration_timing` tests,
both run on brooks-nuc: #1555 (1.05x there of the 2.0x asked; 1.79x on markpace-mbp with the fix, one run) and #1549
(2.6x over its 2.0x bound, in code `.28` does not change). The owner: "yes tag the next release, and bring 1447 up to
date with evals/main". (1) `discodon-search-extract.28` is tagged at that commit past those two reds, on this tag only;
both issues stay open. The tag's message lost the line with these figures (git drops a message line that starts with
`#`), so they are kept here; the tag is not moved. (2) `evals/main`'s tip, with `.28`'s work merged, is pushed to
#1447's branch. Not granted: merging #1447.

**2026-12-16 (four asks, "yes" to each).** (1) Git's automatic cleanup is turned off in this clone, since on the Docker
share it leaves worktrees unable to resolve their branch; cleanup is then run by hand. (2) brooks-nuc comes off the timing
suites (its `exclusive` label, set on that host). (3) The next Discodon tag leaves out the second-judge lens on unit
dimensions and re-judging a unit whose call failed. (4) The test-caching sweep is done after #1558 lands, measured before
and after.

**2026-12-16 (#1566 is in the next Discodon tag, done once and completely).** The owner, relayed by the Discodon
session, on whether the unit judge's host material goes into the next tag: "Yes, but again once, and correctly"; and on
Discodon's side, "no interim release. let's just get it right hte first time". Discodon holds its next release for it.
Read by this session, not said by the owner: the tag waits until #1566 is whole (the unit call, a re-judge, a second
judge and an authored case all send one joined text, and the join is documented) and takes #1563 item 8 with it (the run
summary, the label queue and blind reads read unit verdicts), since without that no person can check the judge. No date
was set. Discodon runs the candidate commit against its own tests before the tag.

**2026-12-16 (the 0.96.x backport PR opens; the memo declaration rides #1558).** The owner, "Yes to all recs":
(1) push fix/rebuild-part-size-0.96 and open its PR into release/0.96.x once its integration run is in, the PR
naming what is still owed (a 2.0x on brooks-nas or markpace-mbp, and the review of the redesigned fix); (2) the
enforcement-scan memo declaration (64c0ad50e) reaches develop through #1558, the test-speed PR, not on its own;
(3) brooks-nuc's runner drops its `exclusive` label, taking it off the timing suites (done by the owner on that host).

**2026-12-16 (#1555's backport is a pull request).** Refining item (3) of the 2026-12-16 ruling ".27 past the same two timing reds", the
owner: "Just a pr open
for the backport, will get maintainer review". The fix goes to release/0.96.x as an open pull request, not merged by
this session; the maintainers' review decides it. The PR states what is proven and what is still owed.

**2026-12-16 (.27 past the same two timing reds; brooks-nuc off ratio tests; #1555's fix backported).** Asked three
things, the owner: "Yes to all". (1) `.27` (`integrate/discodon-search-extract` at 85238b6b0: the seeded judge case on
a unit dimension is written) is tagged past the same two filed `integration_timing` reds, #1555 and #1549, both on
brooks-nuc, with everything else green (lint, typecheck, unit 71,367, release 19, integration 2,487, certificate
current). Covers these two reds on this tag only. (2) Speed-ratio tests stop running on brooks-nuc: a 4-CPU runner
cannot show 2.0x at six streams (1.12-1.54x even before cfa862b4b), and #1549's walked change there is the slow cores'
cost of two concurrent round trips, so its reds there say nothing about the code. Done by routing (`.testament.toml`
or #1498), never by a looser bound. (3) #1555's fix (`fix/rebuild-part-size`: a rebuild cuts a small table into as
few parts as its rows warrant) is backported to release/0.96.x, where cfa862b4b shipped in v0.96.6, once a brooks-nas
or markpace-mbp run shows the 2.0x and the Critic has cleared it.

**2026-12-16 (.26 tagged past the same two integration-timing reds; both investigated and fixed).** The whole suite on
the .26 integration tree (`integrate/discodon-search-extract` at e563f1f28) is green except `integration_timing`: the
same two filed reds as .25, #1555 (`test_rebuild_streams_speed_at_real_size`, measured 0.73x: six streams slower than
one) and #1549 (`test_a_walked_change_applies_as_fast_as_a_bare_keyed_read`, measured 2.6x over its 2.0x bound), in code
.26 does not change. Lint, typecheck, unit, release, the pinned-version suites, integration and the statistics certificate (223 of 223) are green. Asked whether to tag `.26` past them and whether to
investigate and fix them, the owner: "Yes to tag, and yes to investigate and fix". Covers these two filed reds on this
tag only; the next tag needs them fixed or a new ruling.

**2026-12-16 (merged remote branches deleted).** Asked whether the merged branches on origin that `prawduct-hook
git-tidy` lists (38 when asked, each reachable from `origin/evals/main`) are deleted too, the owner: "Yes tidy". Covers
merged branches only; a branch tidy cannot prove merged stays.

**2026-12-16 (housekeeping after .25).** Asked four things, the owner: "Yes to all recommendations".
(1) The unintegrated test-speed delegate branches `chore/test-speed-02-ci` and `chore/test-speed-03-flake` are compared
against PR #1558 (`chore/test-speed-develop`): one whose work #1558 already carries is abandoned, with that recorded as
the reason; one holding work #1558 lacks goes back to the owner. (2) The merged local branches that `prawduct-hook
git-tidy` lists are deleted now. (3) The testament-cache causes are worked as one sweep, with a before-and-after
measurement, after #1558 lands, starting with trafilatura's clock read in `set_date_params`. (4) The flaky
`test_tools_for.py::TestEachCallerIsServedItsOwnTools::test_two_callers_are_listed_their_own_tools[stateless-2025-11-25]`
gets its own backlog item. Separately, Discodon's pin move to .25 is the owner's go in Discodon's own session.

**2026-12-16 (.25 tagged past two filed integration-timing reds).** The whole suite on the .25 integration tree
(`integrate/discodon-search-extract` at 67fbac904) came back green except `integration_timing`: two failures,
`test_rebuild_streams_speed_at_real_size` (#1555, core delta-fold) and
`test_multi_pod_rbac.py::test_a_walked_change_applies_as_fast_as_a_bare_keyed_read` (#1549, MCP RBAC). Both are filed,
sit in code .25 does not change, and failed on `evals/main` before any .25 branch merged in. Lint, typecheck, unit,
release, the pinned-version suites, integration and the statistics certificate
(223 of 223) are green. Asked whether to tag `.25` with the two recorded in the tag message and pin notes, or to hold
the tag until #1555 and #1549 are fixed, the owner: "Yes to all". This covers these two filed reds on this tag only.
#1555, which has failed every run on 2026-12-15, is to be looked at as a real failure under load, not retried as a flake.

**2026-12-15 (.25 branches: the Critic's verify pass on scoped evidence).** The Critic's verify-resolutions refuses to
start without recorded whole-suite evidence. The 2026-12-15 (test scope for evals/main) ruling verifies an
evals-only branch on the evals package's tests plus `tests/enforcement/`, and the gate cannot express that. Asked
whether verify-resolutions runs with `--force` on each .25 branch (#1550-#1554, #1559) whose own package's tests plus
`tests/enforcement/` are green, the whole suite running once on the .25 integration branch before the tag, or
whether each branch runs the whole suite, the owner: "1 yes". Not granted: forcing past a red in the branch's own scope,
or tagging without the whole suite green on the integration branch.

**2026-12-15 (.25 for Discodon's #1550-#1554).** Discodon filed #1550-#1554 (A/A on the page, primary readings,
rubric dims judged per unit, the web budget spread across units, and an offline re-check of unverifiable claims).
Each is built on its own branch from evals/main. The owner: "when the evals work is ready for discodon to pick up,
please work with @discodon to land a new pin and enable their testing". Taken as: each branch merges into evals/main
with a true merge once its Critic passes and its tests pass (the evals package plus `tests/enforcement/`, or the whole
suite for a branch touching files outside `packages/evals`). Then evals/main merges into
`integrate/discodon-search-extract`, the whole suite runs (a consumer pin), the statistics certificate is made current
for every file, and `discodon-search-extract.25` is tagged and pushed. The tag and SHA go to the Discodon session,
along with what each issue added and how to exercise it. A branch not ready in time waits for the next tag.
Not granted: a paid run on Discodon's behalf, merging into develop or main.

**2026-12-15 (test-speed review past develop's release-record reds).** The Critic's verify-resolutions round on
`chore/test-speed-develop` refused to start: the recorded test evidence carries 3 failures (test_api_surface x2,
test_changelog_names_consumer_changes), red on develop itself until main's v0.96.7 records reach it with #1447, and
the gate cannot mark a failure as outside the branch (the unit suite passed whole). Asked whether to run the
round with `--force`, the 3 reds recorded as develop's, or hold the PR until #1447 or a records-only PR, the owner:
"1 yes force". Not granted: forcing any later round past reds this branch causes.

**2026-12-15 (test-speed PR review).** The owner: when the test-speed PR to develop is ready, do not merge it; give
the owner its URL, and the owner gets it reviewed.

**2026-12-15 (#1461's two parts).** Most of #1461 changes code that exists only on the evals line. Asked (1) whether its
develop part (the private-binding and public-API scan speed-ups and the worker-process testament declines, moved onto
develop as perf/test-long-poles-develop) folds into the test-speed PR or stays a follow-up PR, the owner: "yes A is
cleaner" (fold it in). Asked (2) whether its evals-line part (copy-follower keys off the loop, the held-cap and
100,000-key tests at scale) is carried into evals/main with the evals branch, #1461 closing once both parts land, the
owner: "yes carry into evals/main".

**2026-12-15 (test speed: fold the cacheability PRs; unstack #1461).** Develop has other open test-speed PRs. Asked
(1) whether the test-speed PR lands first on its own (A), folds in #1410 and #1492 (test cacheability phases 0 and 1)
and closes them (B), or waits for them (C), the owner: "path B is better". Asked (2) whether #1461 (core and
enforcement long poles, stacked on the evals mega-PR #1447) moves onto develop as a follow-up so it is not blocked on
evals, the owner: "agreed".

**2026-12-15 (test speed: one lineage).** Replaces the earlier ruling to merge chore/test-speed into evals/main. The
owner approved ("yes that's much improved"): chore/test-speed-develop, cut from develop, is the only test-speed
branch. It gets the remaining fixes, its own boundary gate and Critic, and one PR into develop, merged by the owner
whenever. After its gate it merges into evals/main too, so evals/main and develop carry the same commits. The
evals-only pieces (the evals.providers and evals.testing lazy inits, the evals part of the retry-cap test, their
CHANGELOG wording) go in a small chore/test-speed-evals branch into evals/main. chore/test-speed is retired, not
merged. Changes the develop PR needs are made on the develop branch and merged into evals/main again.

**2026-12-15 (test speed: PR and merge goals).** The owner set four goals for landing the test-speed work: (1) improve
3tears test performance for all users, starting with develop; (2) evals/main gets the benefits while the evals
mega-PR to develop continues; (3) the develop improvements are not blocked waiting on evals; (4) one PR to develop per
area: one PR for test improvements, and evals/main carries evals-specific test changes but not unrelated ones.

**2026-12-15 (first imports and the loop-stall guard).** The boundary's YugabyteDB run failed two intention tests on
loop stalls from importing `threetears.langgraph.middleware` (and `langchain.agents`, ~1.3 s cold) inside a test's loop
turn: with Chunk 08's resolvers gone, the first test to read a lazy name pays its import, so which test stalls depends
on its batch. Asked to choose between (A) the loop-stall guard counting no time spent running a module's first import,
(B) fixing each test as it surfaces, and (C) restoring the resolver, the owner: "1 A". A second import of a module is a
dict lookup, so excluding first-import time hides no recurring stall.

**2026-12-15 (test speed to evals/main).** Asked whether `chore/test-speed` should also merge into evals/main, or reach
it only when develop next merges in, the owner: "yes, it should merge into evals/main so that work benefits". It merges
into evals/main once the boundary gate (YugabyteDB included) and the cumulative Critic pass, beside the separate
develop pull request of the replayed commits.

**2026-12-15 (test speed to develop).** Asked whether to merge `chore/test-speed` into evals/main and push once the
boundary gate and cumulative review pass, the owner asked whether the branch is specific to evals: "If it's against
develop in general we should open it and propose it for merge independently of evals/main". It is not evals-specific
(CI, the gate scripts, `.testament.toml`, the root conftest, the lazy packages). Its own commits are replayed onto
`chore/test-speed-develop`, cut from develop, and proposed to develop as a pull request, which the owner merges. Where
the evals line differs, develop keeps its own: the held-cap test fix does not apply (develop has no held-cap tests),
and evals' `providers` and `testing` roots are not lazy there. This amends the 2026-12-15 (test speed) ruling's
"not granted: merging into develop" to "proposed to develop for the owner to merge".

**2026-12-15 (lazy __dir__).** testament's session read its own code: import edges are kept per (project, importer
blob, target) for 14 days and followed from every closure, so any pass resolving every lazy name (the session-wide
one, or a per-test one) puts every lazy submodule in every closure that reaches the package's `__init__`; charging an
edge to one test is unsound. Asked whether to drop `__dir__` from the 15 lazily served package `__init__`s and remove
every lazy-name resolver, at the cost of `dir()` and tab completion no longer listing lazy names, 7 contract probes
deriving the lazy surface from `__all__`/`TYPE_CHECKING` instead of `dir()`, and a lazy name first read under a
running freeze failing in that test rather than being guarded. The owner: "1 yes". Chunk 08 of
`build-plan-test-speed.md`.

**2026-12-15 (tier-2 footprints).** testament's session traced the footprints' breadth (brookstalley/testament#1603)
to the root conftest's `pytest_collection_finish`, which resolves every loaded package's lazy names outside any test,
so each lazily served submodule joins every test's tier-2 closure. Asked whether to add a chunk narrowing that step,
keeping the guarantee that no import runs under a frozen clock, starting with a measurement of the reruns the breadth
costs. The owner: "1 yes". Chunk 08 of `build-plan-test-speed.md`.

**2026-12-15 (testament areas).** After an investigation of testament areas (integration_yugabyte's cost is 78.8%
agent and 0% evals, tier 2 serves no integration suite, and recorded footprints are too broad to select by), asked
(1) whether to add a chunk declaring area inputs from the package dependency graph for the integration suites, the
per-merge gate running them with `--changed-since` against the nearest long-lived branch, the unit suite left to tier
2; (2) whether to file on testament's tracker the coordinator timeouts on `areas check` and `cacheability` and the
unexplained breadth of the footprints. The owner: "1 yes", "2 yes and then send @testament a link". Chunk 07 of
`build-plan-test-speed.md`.

**2026-12-15 (test speed).** After an investigation of slow gates (CI 6 -> 31 min median, pass rate 3-9%; the
`integration_yugabyte` suite ~47-51k test-s a full run against the unit suite's ~16.7k), the owner said "yes to all
recs": (1) the YugabyteDB suites (`integration_yugabyte`, `integration_yugabyte_timing`) leave the per-merge gate
(`check-all.sh`) and run at the develop/main boundary, nightly, and on branches touching SQL or the database
backends; their per-test cost is then profiled and fixed. (2) The unit suite retries a failure once on another runner
(`[suites.default.retry] failed = 1`), reported as flaky, and the worst flakes are fixed or quarantined, starting with
`test_the_held_cap_counts_only_keys_heard_after_a_wait_began_never_the_backlog_before_it` (21%). (3) Production-size
and Chromium render-check tests move to a suite run at the develop/main boundary, not on every merge into
`evals/main`; done after (1) and (2). Also granted as direction: the gate's pool suites run concurrently rather than
in series, CI's lint/typecheck run as their own job and loop_timing beside the unit suite, main is merged back into
develop promptly after a release tag, and the two always-red CI integration tests are fixed or removed. Not granted:
merging into `develop` or `main`, a release.

**2026-12-15 (trafilatura's clock).** The lazy trafilatura import the testament session asked for is dropped: it breaks
the 2026-10-24 ruling against function-level imports in serving code, and testament does not list the import-time read
it would remove. Instead, trafilatura never reads the clock: the search leaf's caller takes today's date where it
already reads the time and passes it into trafilatura's date settings (and htmldate's, if it reads the clock too), so
testament's `set_date_params` cause goes wherever it happens. Built on a branch off develop and opened as a PR into
develop, not merged by us. Owner: "1 yes".

**2026-12-15 (.24 for #842).** Cut `discodon-search-extract.24`: merge `evals/main` (#842's A/A replicate, the
evals/main merge of develop and main, the testament memo) into `integrate/discodon-search-extract`, run the whole
suite (a consumer pin), keep the statistics certificate current for every file, tag, push, and send Discodon the tag
and SHA, so the Kairo campaign can declare its A/A arm. Owner: "1 yes".

**2026-12-15 (test scope for evals/main).** A branch whose diff stays inside `packages/evals` (plus the root CHANGELOG
and `.prawduct/`) merges into `evals/main` on the evals package's tests plus `tests/enforcement/`, not the whole unit
suite: nothing outside `packages/evals` imports `threetears.evals`, so such a change can break only those. The whole
suite stays for a merge of `develop` or `main` into `evals/main`, for cutting a Discodon tag or pin (Discodon pins
evals-line SHAs before develop sees them), and for any branch touching a file outside `packages/evals`. #842's
in-flight whole-suite evidence run finishes as started. Owner: "1 yes".

**2026-12-15 (the statistics certificate's trigger).** Told that 54 certification runs since 2026-11-17 (about 20 hours
of pool time) never found a failing claim, because a byte change in any deciding file makes the certificate stale even
when no reading's numbers move, the owner said yes to replacing that trigger with a behaviour fingerprint: each
certified reading run on fixed seeded inputs, its outputs hashed, checked in seconds; a full certification runs only
when the fingerprint moves, at tags and consumer pins too. This amends the 2026-12-10 (late) ruling's items (1) and
(2). Filed as a backlog item, built after #842. #842 itself is certified once under the current rule. Owner: "Also yes
to the certifica fix and certify 842".

**2026-12-15 (#842: no A/A to read).** Asked what the long-term answer is for all future consumers, the owner accepted
the proposal: an arm set up again whose first set-up exists only under another rig reads `insufficient` with the
shared reason `split` on coordinate `rig` (the reading-state vocabulary every consumer already reads, whose remedy is
to rerun on one cell); an arm set up again with no first set-up at all reads `insufficient` with `not_recorded`. Both
rows are added to design-judges.md §4.2's table. #842 is certified once under the current staleness rule before it
merges. Owner: "Yes to the 842 proposal".

**2026-12-15 (#842's A/A family; the testament memo).** (1) #842's A/A check reads its readings as one Holm family
across every aspect, as design-judges.md C-8 states, not Holm per aspect with a Bonferroni split across aspects. (2)
`chore/testament-memo` (`[cache] memo = [".cache/enforcement-scans/**"]`) merges into `evals/main` now and #1447
follows, so memo-keyed results accrue toward the memo class's gate; from then on a testament client older than 0.113.0
refuses the manifest on evals/main. (3) The memo class keeps the suite's 400,000-result target; it is not lowered.
Owner: "1 yes ... 3. Yes 4. Yes".

**2026-12-15 (one evals PR into develop).** Amends the 2026-12-15 ruling "evals/main is the core branch": #1509 is merged into
`evals/main`, and #1447 is
updated to carry the whole evals line so there is one single evals PR into `develop` (opened and kept current, not
merged by us). Done by retargeting #1509 at `evals/main` before evals/main takes the prep branch (GitHub then records
#1509 merged), and by pushing evals/main's tip to #1447's branch `merge/main-0966-into-develop` (a fast-forward: its
head is already in the prep branch), with #1447 retitled and described as the evals line. Owner: "Can we merge 1509 to
evals/main and update 1447 so we have one single evals pr to develop?"

**2026-12-15 (evals/main is the core branch).** We do not merge into `develop` or `main`; `evals/main` is the core evals
branch, and main or develop is merged back into it instead. This supersedes the 2026-12-15 #1509/#1447 merge ruling and
the prep ruling's "PR into develop": the prep branch `merge/develop-into-evals-main` (which carries evals/main, develop,
main, #1447 and #1509) is merged into `evals/main` with a merge commit, and no PR into develop is opened. Owner: "For
1447 we can merge main or develop back into evals/main, but we can't merge to develop or main. We're working on
evals/main as our core evals branch."

**2026-12-15 (#1447's reload red; evals/main prep).** (1) Fix #1447's new unit red
`test_volume_full_reload_pieces` (its async test builds the fulls on the loop and trips the stall guard, ~1 run in 3)
on #1447's branch, not file it and merge past. (2) Resolve evals/main's conflicts with develop now, against #1447's
tip, on a separate prep branch, leaving `evals/main` untouched until #1447 lands; the PR into develop is opened, not
merged. Owner: "Yes to all".

**2026-12-15 (merges and memo grant).** (1) Merge #1509 (#1502's keyset fix) and #1447 (main 0.96.6 into develop) into
`develop`; #1447's remaining reds (#1511, #1508, #1514) stay filed apart. (2) When the pool runs the testament
release carrying #1586, add `[cache] memo = [".cache/enforcement-scans/**"]` to `.testament.toml`, run a census and
grant the memo class (`testament cache serve2 --project 3tears --suite default --memo`). Owner: "Yes to both please".

**2026-12-14 (stranded local branches).** The 9 `wip/*-20261214` branches, `chore/suite-report` and
`worktree-agent-a092d22137dd44bf1` are pushed to origin as they are, then deleted locally. Owner: "yes push then delete".

**2026-12-14 (cache follow-ups).** (1) File on testament's own repo a proposal for a "memo" path class: reads under a
declared path (3tears' `.cache/**`) don't key a result, for stores that revalidate their tracked inputs on every
lookup. Owner: "yes great idea". (2) File per-package parametrization of the per-file enforcement gates, built after
tier 2 is confirmed. Owner: "yes file".

**2026-12-14 (testament tier 2).** Asked whether to serve the `default` suite from testament's tier 2 (same inputs)
now, by lowering its gate target to about its current count (407,505 could-have-come-from-cache results since
2026-12-08, 0 contradicted) and turning `serve2` on, leaving the integration suites gated. The owner: "yes".

**2026-12-14 (later, #1478 merge).** The owner: "when done please go ahead and merge and get the updated pin to
@discodon". Taken as: once #1478's review and checks pass, merge `evals/extraction-drops-1478` into `evals/main`,
merge `evals/main` into `integrate/discodon-search-extract`, re-certify there if stale, tag
`discodon-search-extract.22`, push, and send Discodon the tag and SHA. Not taken as merging #1509 or #1447 into
`develop`, which the 2026-12-14 ruling left ungranted.

**2026-12-14 (worktrees and branches).** The owner: "this is the only 3tears session on this machine -- any local
branch or worktree you're not using is either done, or abandoned (and we should try to avoid losing work)". Applied:
48 clean worktrees whose HEAD a remote branch or tag holds were removed; 8 with uncommitted work were saved whole
(untracked files included) as local `wip/<worktree>-20261214` branches, then removed; 2 clean ones with local-only
commits were removed and their branches kept. Merged local branches are deleted with `git branch -d`; a branch
whose commits no remote holds is kept. Remote branches are not deleted under this ruling.

**2026-12-14 (#1478 for Discodon, #1502, tidy).** Asked four things; the owner said "yes approved on all -- do what you
think is best. And develop is 0.97.0 or higher now I think". (1) #1478 (an unrepairable extracted claim is dropped and
counted, not the criterion lost; a criterion loss records its step) is built on the evals line as
`.prawduct/artifacts/build-plan-evals-extraction-drops-1478.md` lays it out (the design Discodon confirmed, with the
upper bound it asked for), merged into `integrate/discodon-search-extract`, and tagged `discodon-search-extract.22`.
This reverses the extractor's "a failing item is never dropped" rule; the bounds and the drop count carry the bias it
guarded against. (2) #1478 goes ahead of the #1502 keyset fix. (3) The #1502 fix's verify pass is forced past develop's
three inherited v0.96.7 reds (as 2026-12-13 allowed for the timing guard), then committed, opened as a PR into
`develop` (0.97.0), and merged into #1447's branch. (4) The git-hygiene tidy runs. Not granted: merging a PR into
`develop` or `main`, a release, a yank.

**2026-12-13 (#1475 guard; tidy; test-cache sweep).** The owner said "yes to all recs" on three asks. (1) #1475: two
appliers of a claims re-grade on one result are kept apart by a per-result guard held in the store, on the job-lease
machinery, taken by every applying path (the `result_regrade_claims` job, `regrade(apply=True)`, `rejudge_result`): a
second applier anywhere is refused by name before anything is spent, and a crashed holder's guard lapses with its
lease. A new stored record kind (a core schema minor) is accepted for it. Not an in-process lock, which leaves two
processes racing. (2) Remove the five merged local branches the git-tidy advisory lists. (3) Run the janitor's test
check sweep over testament's uncacheable-test causes, with its before-and-after measurement.

*Reading (this session's, not the owner's words), for item (3):* the ask put to the owner was "Should I start the
test-caching cleanup now, or leave it? 20 causes stop testament caching tests, the biggest being the clock read in
`core/ddl/row_epoch.py`. I'd measure before and after." "Yes to all recs" therefore approves phase 1 of test
cacheability now, measured before and after, under the 2026-12-03 and 2026-12-10 rulings: testament's per-test
pin turned on in `.testament.toml`, the tests made to pass pinned and on the real clock, and no package or product
structure added for the test tool. It lands in `build-plan-test-cacheability-p1.md` on `chore/test-cacheability-p1`
(stacked on #1410), with the `packages/evals` part on `chore/test-cacheability-p1-evals` for the evals line. Items (1)
and (2) are the evals line's, recorded on `evals/main` (ea4371512), and this branch does nothing for them.

**2026-12-13 (the nearest-vector read).** Shown that the nearest-vector reader this repo already has
(`read_nearest`) refuses a read that pins no column, and asked whether the new store contract should (1) allow an
unpinned read through a statement of the store's own or (2) require a pin and reuse `read_nearest`: "2". Shown then
that the no-whole-reads gate names the Postgres store's `fetch_nearest`, because it passes a `read_nearest` call only
where the table and the pinned columns are written at the call and a store method is handed them at run time, and
asked whether to (1) teach the gate that one shape, the store method refusing at run time a filter that pins no
column and a column whose table declares no vector index, or (2) drop the store contract and leave vector search to
Postgres alone: "1". Landed in `threetears.enforcement.no_whole_reads.walker` (`_store_nearest`, its tests in
`packages/enforcement/tests/no_whole_reads/test_walker_store_nearest.py`) and
`threetears.core.backends.row_filter.nearest_checked`. Plan: `build-plan-filtered-store-contracts.md`.

**2026-12-13 (later).** Replaces the part of the 2026-12-13 entry on BigQuery as a durable store that says the
keyed helpers run on BigQuery. Shown that
every keyed helper sends Postgres-only SQL, that none runs on the SQLite store either, and asked whether to (A) port
the keyed helpers to BigQuery and SQLite now or (B) add only the shared optional contracts and leave the keyed helpers
on Postgres, as they are for SQLite: "B". Asked after that for an issue saying the keyed helpers need support on the
other L3s where it applies ("it might not be possible on git l3"): issue 1506. Plan:
`build-plan-filtered-store-contracts.md`.

**2026-12-13 (the v0.96.7 ledger tests).** Shown that three tests of the whole suite fail on this branch and on a
clean checkout of develop alike, because the tag v0.96.7 has no section in `CHANGELOG.md` or
`packages/evals/MIGRATIONS.toml` (`packages/evals/tests/test_api_surface.py`, two tests;
`tests/enforcement/test_changelog_names_consumer_changes.py`, one), and asked whether this branch should add that
section, the owner said: "0.97.0 is sitting on develop, that is what we'll be working with, so I don't know, we
shouldn't be trying to do anything to 0.96.7". Asked then whether to hold the BigQuery store's review on those three
or override the gate for them, the owner said: "override". So the BigQuery branch leaves the three as develop has
them, and its review runs with `--force` for those three alone; any other failing test still blocks.

**2026-12-13 (the v0.96.7 ledger tests, the filtered-store-contracts branch).** Shown that the review of the
branch stacked on the BigQuery one is refused for the same three tests, failing for the same cause, and asked
whether the same override holds for it, the owner said: "yes to the override." So that branch's review runs with
`--force` for those three alone; any other failing test still blocks.

**2026-12-13.** On BigQuery as a durable store, shown a store kept outside this repo that held the four basic
operations and about fifteen methods no contract here names: "we have sqlite l3, postgres l3, git l3, this needs to
add in like those, no half way done. SO do this all the way this time." Asked before that whether an application
converted to 3tears keeps BigQuery as a full peer of Postgres (A) or drops it (B): "A". So BigQuery is built here as a
supported L3 beside Postgres and SQLite: it passes the shared contract's schema tier and the collection tier unchanged,
it carries no method outside this repo's contracts, and the keyed helpers run on it. Earlier the same day, on the
operations that store has and this repo's contracts lack, becoming optional contracts every SQL store implements:
"yes". Plan: `build-plan-bigquery-l3.md` (the store), then the keyed helpers and the added contracts on their own
branches.

**2026-12-13 (#1502: Postgres keyset pages).** The owner said "yes file and fix" and, on a 0.96.8, "Not yet, open
PR against develop": the fix to the versioned keyset read's Postgres plan (`test_reads_by_key_at_night_size`, red
since 0.96.6) lands by its own PR into develop and is merged into #1447's branch; no release-line patch for now.
Plan: `.prawduct/artifacts/build-plan-keyset-postgres-page-plan.md`.

**2026-12-13 (timing PR gates).** The owner said "yes to all recs": the timing-guard branch
(`test/timing-budgets-quiet-host`) has its review gates forced past the same three tests that fail on develop itself
(the two `test_api_surface.py` release-section tests and `test_changelog_names_consumer_changes`' ledger test: v0.96.7
is tagged and develop has no 0.96.7 section until #1447 lands), as the 2026-12-13 ruling allowed for test-cacheability
phase 1. The branch touches none of the files those tests read.

**2026-12-13 (#1482 bound; #1487).** The owner said "yes to all recs" on three asks. (1) #1482: the claim verify
steps' evidence bound is tightened for every verify call, batches included, to each document's actual character
widths and only the sentences the page budget can show, and stays a true upper bound (tested against wide characters
and very short sentences). Repairs already send the full evidence, so pricing them "at the evidence sent" was not a
separate change. (2) "Output at the reply schema's maximum" is dropped: no claim schema bounds its reply, and the
judge's reasoning bills as output, so the output cap stays the bound. (3) #1487: `SweepSettings` gains `spend_mode`,
passed to every arm's launch and refusing `monitoring` as `run_launch` does, built on the evals line for `.21`.

**2026-12-13 (timed tests: quiet host for budgets and ratios).** After a scan of unmarked tests that assert on a real
clock (64 found: 12 speed budgets or ratios, ~42 hang caps, ~10 safe by logic), the owner said "yes to both recs".
(1) The speed-budget and ratio tests move to `loop_timing` (rewritten to count work where they can), and
`tests/enforcement/test_timing_suite_guard.py` is widened to that shape only: an unmarked test fails when it asserts a
measured time under a multiple of another or under a sub-second budget; seconds-scale hang caps stay allowed. One PR
into develop, the evals test on the evals line. (2) The three hang-cap tests with flips in testament's history (two
copy-follower, one delta-fold) are filed as flake issues, each fixed on its own.

**2026-12-13 (six asks: cacheability gates, testament guide, CPU override, .20, #1482, tidy).** The owner said "yes to
all recommendations, but the testament block should at least go in testing.md". (1) Test-cacheability phase 1's
verify-resolutions and cumulative gates are forced past the three `release_tags` tests that fail on #1410's own base
(a degraded record of that base shows the same three), so the PR into develop opens stacked on #1410. (2) testament's
agent-instructions block goes into `docs/testing.md`, the repo's own additions kept (tests run through the scripts,
which hand off to testament; the no-verdict rule), not into `CLAUDE.md`. (3) `effective_cpu_count()` reads a
`THREETEARS_CPUS` override before the cgroup quota, and `.testament.toml`'s `env` sets it, so the cgroup read stops
blocking test caching. (4) Cut `discodon-search-extract.20` (`.19` plus `evals/main`: #1475's guard, #1480,
#1360/#1361), statistics claims checked on the merged tree, and send the SHA to Discodon. (5) #1482 (a claim
criterion's spend ceiling sits ~50x above its spend, so a $5 run cap holds back claim grades): disclose the hold now;
then tighten the ceiling, repairs counted at the evidence actually sent and output at the reply schema's maximum; a
tokenizer comes last. (6) Remove the two merged local branches the git-tidy advisory lists.

**2026-12-12 (#1479: a lost cell is not a redefinition).** The owner said "yes": a re-grade report lists a criterion
the result lost under today's definition apart from `claims_redefined`, naming its loss and that it carries no
reading, since the next re-grade takes it again under the same definition; ships in `.19`.

**2026-12-12 (claims re-grade: two fixes, then .18).** The owner said "yes to all recs" on two defects in the claims
re-grade found by review (in since `.14`): fix both on their own evals branch, merge into `evals/main` and cut `.18`
before Discodon re-grades the prod cells. (1) A re-grade's cap check counts the replaced grades as
`apply_claim_regrade` keeps them, so a grade a lost result write left on the trace is not counted twice. (2) A cell
that lost a criterion holds no web readings, so its definition is not a second one beside siblings that differ from it
only by the stored-web mark: a run re-graded whole over stored searches pools under the marked definition.

**2026-12-12 (text map: host contract, #1477).** The owner said "yes to all recs": promote `TextMap`, `TextMapPiece`,
`TEXT_MAP_PIECES` and `TEXT_DECODERS` to `host-contract` (a host is the only builder of a map, and the CHANGELOG
already teaches hosts its shape), merge that into `evals/main`, and cut the next integration tag with it as soon as it
is merged.

**2026-12-12 (fetch record: .16).** The owner said "yes, let's do now, discodon will need it soon": cut `.16`, the
Discodon integration line plus `feat/search-fetch-record` (#1473, open into `develop`, which the maintainer still
merges), ahead of the maintainer's review.

**2026-12-12 (text reference: .15 and tidy).** The owner said "yes to both": cut `.15` (the integration line plus
`evals/main`, statistics claims re-certified, tagged, the SHA sent to Discodon), and remove the merged branches and
worktrees (the git-tidy list plus the text-reference branches and their worktrees, all contained in `evals/main`).

**2026-12-12 (text reference: merge).** After the boundary review's fixes (verify-resolutions clean at `31e0495be`,
the whole suite passed, statistics claims re-certified 223 of 223 over the text map), the owner said "yes" to merging
`evals/text-reference` into `evals/main`.

**2026-12-11 (claims: .14 boundary).** After the cumulative review and its fixes (verify-resolutions clean, suite 68799
passed), the owner said "yes" to merging `evals/claims-unresolved` into `evals/main` and cutting `.14`, and "yes to all
three" on the fix round's design calls: (1) a re-graded cell's web readings, resting on stored searches, pool apart
from live-searched cells (`web_stored`, fingerprint marked `+stored-web`); (2) a criterion lost during a re-grade under
today's definition keeps today's fingerprint and is taken by the next re-grade, its ground or web step included, except
`evidence_over_cap`, a pending trace, `documents_undeclared` and `unresolved_over_ceiling`; (3) replaced grades count
against `CLAIM_TRACE_BYTES`, refused before any spend when they would not fit, never trimmed.

**2026-12-11 (typecheck: #1472 and #1283).** Relayed by the Discodon session. On the read-only investigation of the
15-minute local typecheck (84 s cold on CI; the bind-mount cache explains about 22%, roughly 9x unexplained), the owner
said "yes to both": (1) the findings go on #1472, retitled around the local gap and the cache placement, with the cheap
fixes (`MYPY_CACHE_DIR` on container disk per worktree, a new worktree's cache seeded by copy, worktree `.venv` on
ext4) and the correction that mypy 2.4's cache is sqlite; #1283 is "later, if wanted", only paired with a persistent
incremental cache on the runners; (2) after `.14` ships, this line measures the same probe in the main checkout, in a
worktree and on files copied to container disk, and the measurement decides #1283.

**2026-12-11 (text references across the stack).** On the decision record `.prawduct/artifacts/decision-text-reference.md`
(Discodon's and Hearsay's critiques folded in), the owner said "Yes to all": (1) documents are named by the SHA-256 of
their exact UTF-8 text, positions are code points, a shown text is a verifiable text map onto its source (spans read
through a named decoder, plus joiners from a versioned rule), and transforms belong to whoever applies them; (2) for a
JSON source the raw body is canonical and a render maps onto it; (3) Discodon's host work comes first, 3tears accepts
the map after `.14`, and the eval join waits on #3727.

**2026-12-11 (claims: Hearsay north star alignment).** After walking through a north star in which every fetched page
is a Hearsay document and the candidate's output a Hearsay utterance, the owner approved: (1) asking Discodon to check
that the text it hands 3tears as evidence is byte-for-byte what it tells Hearsay, and to settle one canonical text for
JSON records with Hearsay, and also whether Hearsay returns a reference that is more convenient to pass than the full
text; (2) the human claim read records each verdict against the claim, the document's hash and the span ("yes yes
yes"), so the same human judgements can later score Hearsay's matches as well as the grader. Not built now: a matcher
hook in the engine.

**2026-12-11 (claims: output coordinates).** Asked whether `.14` also stores each candidate output segment's SHA-256
(UTF-8 of the exact text, code-point spans as the claims' start and end already are), so a future Hearsay utterance
join on the candidate's own claims is a lookup by code, the owner said: "Yes".

**2026-12-11 (claims provenance coordinates; calibration).** After Hearsay's facts (claim shape, async reading with a
daily cap, music-scoped vocabulary, wording as its largest error class, and its 2026-12-09 claims-flow plan: "Exact
matches here, the rest to 3tears' engine"), asked (1) to keep sentence ids, not replace them with Hearsay statement
ids, and record each evidence document's SHA-256 of its exact text and each sentence id's character span, so a Hearsay
statement (exact spans in `doc_<sha256>`) joins a 3tears citation by code; and (2) to calibrate the claim grader after
`.14` with a human claim read on the ten prod cells beside a synthetic known-answer set, each priced before spend, the
Bad arm reading below C being a screen, not a calibration, the owner said: "Yes to both".

**2026-12-11 (claims pooling).** Asked whether run pooling (pass^k cells, comparisons) keys on claim-criterion
fingerprints, so runs graded under different claim definitions never combine and an older run compares with nothing
until it is graded again under today's definition or attested comparable, the owner said: "yes". Discodon agreed.

**2026-12-11 (claims citations: provenance only).** After working through subjects named by pronoun or description,
nicknames and middle initials, dates in other formats and locales ("2026-02-01", "February 1 2026", "2/1/2026"), and
values stated relatively ("that same year", "ten years later"), the owner agreed ("Yeah that's better") that no check on
words has a sound basis: words present may be the wrong referent, and words absent may be a reference. **Code checks
provenance only:** a citation names sentence ids, which must exist, have been shown for that claim, and belong to a
document of a provenance the criterion allows (for the ground step, one the candidate was given). A citation may name
any number of shown ids. **Whether the cited sentences support the claim is the grader's judgement**, stored for audit
(its ids and the words it says it relied on, never checked) and measured by calibration with known answers (nicknames,
initials, homonyms, references, relative values, date and number formats and locales, other languages), with the Bad
arm reading below C as acceptance. This supersedes, in the 2026-12-11 entries "claims citation format", "claims
citations: code parses no language" and "claims citations: word edges": the subject and value word checks, the
adjacency limit, the subject id and linking words, and word-boundary matching for citations. It keeps: citing by id,
the unresolved backstop (now for malformed replies), stored replies, and the extractor's excerpt match, which locates a
claim in the candidate's own output.

**2026-12-11 (claims citations: word edges).** Asked whether `3tears-evals` takes `regex` as a direct dependency so
the words a grader names (value, subject, linking, an extractor's excerpt) must start and end on Unicode word
boundaries (UAX #29), tailored so an apostrophe between letters is an edge ("Ann Lee" in "Ann Lee's", "d'Ann Lee")
and a separator inside a number is not ("3" not in "13", "5 million" not in "$1.5 million"), the owner said: "Yes".

**2026-12-11 (claims citations: code parses no language).** Asked whether checking subjects by pronoun lists and values
by number words turns code into a language parser that breaks on a French document, the owner answered "Yes to both.
We really need to get this right in a principled way" to: (1) a subject a value sentence names only by reference is
cited by the id of the sentence that names it, earlier in the same passage (or the passage's title), with the grader
quoting the linking words it relies on; code checks only that those words are present. (2) Before anything heavier (a
model rewriting references, or Hearsay's disambiguated claims, kept for later behind an optional host-supplied
evidence step), Discodon sorts its stored failure texts by kind and exports the ten prod cells for a local replay,
priced before any spend. **The principle:** code checks only language-neutral structure: that cited ids exist and
were shown for the claim, how they relate (adjacent, same passage, earlier), and that the exact words the grader names
stand in the cited text under Unicode-level normalization (NFKC, casefold, Unicode whitespace, quote and dash
categories). Every linguistic judgement (that words state the claim's value, that a reference means its subject) is
the grader's, stated in its reply and stored. No pronoun list, number-word table or other language rule lives in code.

**2026-12-11 (claims citation format, relayed by Discodon).** On fixing the cause behind unresolved ground citations,
the owner approved ("Yes that's a much better approach"): (1) cite by id, not by quote: evidence is rendered with each
passage's sentences or table rows numbered, a citation names ids, and code extracts the text, so a quote that is not in
the passage cannot occur; (2) the check that a value stands in the cited text is normalized deterministically in code
(casefold, whitespace, quote and dash characters, numbers against number words); (3) a citation may span a short run of
adjacent ids, so a subject named in one sentence and its value in the next can be cited together. No classifier or
second model judges whether a claim is present: code checks the structure of LLM output, never its prose (ruling
2026-09-22). The unresolved path of the 2026-12-11 ruling "claims ground step" stays as the
backstop, and the stored failure texts and replies
are how the fix is confirmed.

**2026-12-11 (claims ground step).** Discodon reported that one claim whose citation cannot be repaired loses the ground
step, and so `<c>_grounded_share`, for the whole cell (prod career-arc run 01a26527: every graded cell lost it, 1 to 3
of ~50 claims unresolved). Asked, the owner said "Yes to all": (1) a claim that exhausts its ground repairs no longer
loses the step; it is carried as unresolved, and its failure text and the grader's last reply are stored on the grade.
(2) The headline `<c>_grounded_share` counts unresolved claims as not grounded (in the denominator, not the numerator),
the lower bound; a second share with unresolved claims left out is the upper bound, shown as detail beside the headline.
(3) `<c>_unresolved_share` (unresolved over asserted specific claims) is its own ranked reading per arm, so grader noise
is read apart from grounding. (4) The step is still lost, under a loss of its own, when a cell's unresolved claims exceed
the larger of 10% of its asserted specific claims or 2 claims, so a broken grader stays visible. (5) Built on its own
evals branch after `.13`, shipped to Discodon as `.14`.

**2026-12-11.** Asked (1) to merge `evals/report-takeaway` into `evals/main` as a true merge, then cut the `.13`
integration tag (`.12` plus `evals/main`), re-certify the statistics claims and send Discodon the SHA; and (2) to delete
the merged local branch `worktree-agent-a7ccd82e3ccc129bd` and reap the two delegate worktrees whose commits
`evals/report-takeaway` already carries, the owner said: "Yes to both".

**2026-12-10.** On how tests stop reading the live clock and randomness, the owner turned from `threetears.ambient`:
"I have become deeply skeptical of ambient, mainly for the new package it requires. I don't think the maintainer will
accept, and I think he'd be right to not structure packages to satisfy a test tool", then "let's pivot to the new
approach to cacheability". The new approach: testament pins the wall clock and entropy per test
(brookstalley/testament#1470). As testament's owner settled it the same day: off by default, on per suite with
`[suites.<s>.pin]`, applied only when testament runs the suite (never on plain pytest, so laptop and GitHub runs stay on
the real clock and no test may assert the anchor's date); the clock starts at the anchor and keeps running; a test that
needs exact stamps, or must compare with an outside clock, takes a marker the project registers, which freezes the clock
or turns the pin off for that test; no fixture and no published plugin. 3tears' product code and package graph do not change for it. This replaces the
2026-12-03 rulings that created `3tears-ambient` and made `ambient.real_now()` the exception route. Then: "just kill
ambient, it will only confuse people": `feat/ambient` and its working branches were deleted unpushed, and the
uncommitted `uuid-utils` removal with them.

**2026-12-10 (night, close).** Two asks, "yes to both". (1) Force the verify pass on `evals/report-takeaway` over the 3
inherited v0.96.7 failures (`test_api_surface` x2, `test_changelog_names_consumer_changes`), which fail identically on
`evals/main` and `develop`, as on #1465. (2) Give the page-layout flake (`test_presentation_host_fit`, headless Chromium
crashing or hanging on loaded Mac runners) a timeout on the render step and capture the browser's own logs on failure,
on `fix/pool-load-flakes`. Not granted: merging any PR.

**2026-12-10 (late evening).** Rung 5's documented writer-eval replay stopped matching once the promoted editor renamed
rubric item 1, because the scoring and pairwise judges read the shipped rubric. Asked (A) add a writer-eval option to
pin the judges to an older rubric, or (B) re-record that example's judge calls (about 28 Gemini Flash calls on
OpenRouter, under $1) and update the docs to the new output: "yeah B is better". So the judges' rubric stays the
shipped skill's, as designed; the example's judge recordings are re-recorded and the ladder doc shows what they now
print. Not granted: spend past $1 on this, merging any PR.

**2026-12-10 (evening, after the live run).** The live run ($13.69) stopped most reports early on Opus's worst-case
turn ceiling against a $2.50 budget; the drafted headlines of all six cases were shown side by side. Asked (1) to promote
the most-important-takeaway candidate to the shipped skill now, on those headlines, rather than rerun at a $60 cap:
"yes new defaults"; (2) to tell Discodon to check its analyst budget on Opus (and of the page's new moved-evidence
line): "yes please do". Chunk 04 of `build-plan-evals-report-takeaway.md`. Not granted: merging any PR, further spend.

**2026-12-10 (night, last).** On the before-and-after run's writer and size, (a) Opus on 6 campaigns, (b) Opus on 8 at
$60, (c) Sonnet on 8: "yep a". So Chunk 03 runs Opus 5.5 as writer and editor on 6 held-out campaigns, hard cap $40,
the writer on the promo-credit Anthropic keys with failover and the judge on OpenRouter (disclosed: the harness needs a
judge of another family; under $1 expected). Not granted: spend past $40.

**2026-12-10 (night, last).** Two asks, both "yes". (1) Drop the second half of the (night, later) ruling (1): code's
sentence is not put on the analyst's page. The analyst's page already replaces the code page wherever a readable report
exists (`analysis/service.py` `campaign_report`), so a campaign shows one headline; the half that would have set code's
line under the analyst's headline is withdrawn, and `information-architecture.md` §3.4 is amended to match. (2) Fix,
on `evals/report-takeaway`, an analyst page served over evidence that has since moved: the page itself says so in one
line at its top (e.g. "Written before 3 more runs finished; regenerate to include them"), reusing the check the
listing already makes; Discodon is told. Not granted: merging any PR.

**2026-12-10 (night, later).** On the governing section's three follow-ups, the owner said "yes to all recs". (1) Where
an analyst report exists, its headline is also the code-written page's headline, with code's sentence below it as the
plain facts; `report/verdict.py` adds no further ranking rules and changes only to keep its sentences true. (2) The
editor's first rubric item, "First screen", becomes "Most important takeaway" (does the page lead with what matters most
to this reader, and is it true?); the 11-of-14 pass bar stays for now, revisited after the before-and-after pages. (3)
Live spend approved: about 8 campaigns, each written under the old and the new analyst skill, on the promo-credit
Anthropic keys, hard cap $40. Lands in `information-architecture.md` §3.4 and `build-plan-evals-report-takeaway.md`
on `evals/report-takeaway`. Not granted: merging any PR, spend past $40.

**2026-12-10 (night).** On a governing section for report wording, four asks. (1) One section binds both the code's
headline and the analyst model's: "Yes". (2) A fixed importance ranking for the headline (setup gate, guardrail shown
worse, the declared question's answer, another listed measure, plain "no difference"): "This needs to be upleveled and
to leverage LLM judgment, not be a recipe and checklist. We run this on larger models. It really needs to be framed as
'most important takeaway'. This is harder to frame but much more useful. The entire eval system (at least where we run
expensive judges like opus) really needs to focus on helping the model present the most useful report to the user, not
a report that checks some static list of boxes." (3) Whether a cost difference may lead: "It can be the lead if it's
important! 'Model X is 20% better but costs 5x as much' is a fine headline. Or 'Switching to model Y doubles cost for
no benefit'. Judgment, again." This replaces `report/verdict.py`'s "a cost is never the lead" wherever a model writes
the headline. (4) The no-difference wording ("the evidence cannot tell v2 and v1 apart" without "on any reading"):
"this seems reasonable, but again judgment. Let the model decide the most clear and accurate and contextually
meaningful way to express". So the headline is the most important takeaway for the reader, chosen and worded by the
model's judgment; the governing section states that purpose and what judgment must not break (accuracy), not a
ranking or a phrasebook. It amends the 12-10 (later) ruling (3) from a rule code applies to the frame the model works
in. Lands in a new governing section (`information-architecture.md` §3.4) and the analyst skill. Not granted: merging
any PR.

**2026-12-10 (late).** On the statistics certificate's cost, the owner said "yes to all recommendations": (1) between
tags, `test_stats_certificate.py` gates whether to re-certify (only a file in `DECIDES` makes it stale); (2) a tag,
including a consumer pin, stays held to every file the certification imports (no narrowing for now; revisit if pin
cuts become frequent); (3) fast-forward #1163's branch (`evals/trust-numbers`) to `evals/main`. Not granted: merging
#1163.

**2026-12-10 (late).** The bounded history pricer (`fix/evals-pricer-bounded`, 98151623f) lived only on Discodon's
integration branch, so a pin cut from `evals/main` would drop it. Asked to carry it: "let's get it into evals/main so we
don't lose it". Done as a true merge into `evals/main`; the certificate stays current (no file it decides changed). Not granted: moving `evals/trust-numbers`, merging
any PR.

**2026-12-10 (evening).** Asked whether to fast-forward #1163's branch (`evals/trust-numbers`, 16 commits behind) to
`evals/main` after #1465 landed there (17f6b9dea): "Yes". Done as a plain fast-forward push. Not granted: merging #1163.

**2026-12-10 (later).** On #1465, four asks. (1) Force the verify pass over the 3 inherited v0.96.7 failures (they fail
the same way on the merge-base) instead of waiting for #1447, as on #1397 12-09: "yes". (2) Keep the tie sentence ("the
pass rule could not separate the arms: ...") on every comparison where all arms tie, e.g. 24 of 24: "No, remove. It is
true but obvious. It has no more value than saying 'no arm met the quality bar' if they're all below the quality bar."
This replaces the "the page says the pass rule could not separate the arms" half of the 2026-12-09 (night) ruling (3);
its other half stands: a tied pass rate never leads. (3) Whether a grader-listed check every arm ties on should stop
leading too: "Agreed, but let's frame headline generation as being the most important conclusion of the campaign.
'There's no difference' can be an important conclusion, but 'there's no difference in X, Y, or Z' is needless detail
in a headline." So the headline states the campaign's single most important conclusion: a measure, rate or check every
arm ties on never leads and is not named there; where nothing separates the arms, the headline says so plainly without
listing what was compared. (4) The testament cache sweep waits for testament#1470: "Agree wait". Built on
`evals/headline-signal` (build plan `build-plan-evals-headline-signal.md`, Chunk 02). Not granted: merging any PR.

**2026-12-10.** Asked (1) to delete the 3 merged remote branches git-tidy listed, and (2) to build #1465 item 2 (a pass rate the same in every arm never leads the headline) on the evals line while #1447 waits, the owner said "Yes to all". (1) found nothing left to delete when run. (2) is `evals/headline-signal` (build plan `build-plan-evals-headline-signal.md`), which also takes #1465 item 1, the issue's other half, which has no open question. Not granted: merging any PR.

**2026-12-09 (test long poles).** Asked whether to `--force` the verify pass on review rev-20261209T082953Z-635adec1
for perf/evals-test-long-poles, whose saved suite evidence holds 3 failures (the v0.96.7-sections tests, red on clean
`evals/main` too, request 6ef36ece; they clear when the evals line takes develop after #1447), or wait for #1447. The
owner said "Yes to recommendations": force the verify pass, then commit and push the review fixes. Not granted:
merging any PR.

**2026-12-09.** Asked whether to decline caching for the `loop_timing` suite, whose verdict measures the host rather
than the code, the owner said "yes to all". Landed in `.testament.toml` as `uncacheable` on the three exclusive timing
suites (`loop_timing`, and `integration_timing` / `integration_yugabyte_timing`, which run the same `loop_timing`-marked
tests over the integration services), held by `tests/enforcement/test_exclusive_suites_are_loop_timing.py`. The same
answer approved filing testament's per-test clock and entropy pin as a testament issue, in place of a 3tears package.

**2026-12-09 (night, #1163).** Asked whether to move #1163's branch (`evals/trust-numbers`, the whole evals line's PR)
from e71cb845e to the evals line's head 66621e30a (#1399 landed), as granted for #1397, the owner said "yes, and tell
discodon". Fast-forwarded and pushed. Not granted: merging #1163, a release.
(Recovered 2026-12-14 from an uncommitted edit in the evals-1399 worktree; it had landed nowhere.)

**2026-12-09 (night).** Asked (1) whether to leave `cpu_quota._v2_quota`'s read of `/sys/fs/cgroup/cpu.max` (the last cause keeping the held-cap tests uncacheable; shared with DuckDB and the copy queries) for the janitor's cache sweep instead of declaring it, (2) to build #1464 (a mid-stream OpenRouter 403 reaching callers as a bare ValueError) right after #1461 lands, as its own small branch, and (3) whether a declared campaign's headline should still lead on the pass rule when every arm has the same pass rate (#1465 item 2), recommending no, the owner said "yes to all". So: (1) `cpu_quota` is not declined; it is fixed in the cache sweep (read through one owner the suite pins), which starts only on its own yes. (2) #1464 waits for #1461 to merge. (3) For declared and exploratory campaigns alike, a pass^k that is the same in every arm never leads the headline: the page says the pass rule could not separate the arms and leads on what does. Not granted: starting the sweep, merging #1461.

**2026-12-09 (evening).** On #1463: testament confirmed that a forkserver `ProcessPoolExecutor` cannot be made cacheable (its children are forked by a server over a unix socket), and the supported route is an in-process mode for tests whose subject is not the worker. Owner: "that's fine -- we should just mark tests uncacheable to avoid the noise." So tests that reach the copy's worker process are declared uncacheable, with a why, in place of building an in-process mode for them. One `site` entry in `.testament.toml` naming the worker start function covers every such test (testament's `site` route), so they read `declared` and stop being reported as a cause. CLAUDE.md's "never edit `.testament.toml`" is about getting past a pool that gave no verdict; this declaration is the owner's ask, not a workaround.

**2026-12-09 (05:50Z).** Asked (1) to file the host-dependent unit failures (copy-follower loop stall on markpace-mbp, evals render check, and #1447's CI failures on brooks-14th-mbp) as one issue, and (2) to record #1447's suite evidence as degraded, naming that issue, since both failing tests are main's 0.96.6 code unchanged by the merge, the owner said yes to both.

**2026-12-09 (later still).** Item 2 of the 2026-12-09 (later) entry (ship 0.96.8 with `>=0.96.7` floors) came back as a fresh question: since a patch-level sibling floor breaks the lockstep rule, is relying on the exact family pins consumers already use, with 0.97.0 as the clean line, enough for the 0.96.x mixed-install risk (#1451)? Recommendation: yes, and no new cross-package API in 0.96.x patches from here on. The owner said "yes to all". So no 0.96.8 for floors, the sibling bounds stay `>=X.Y.0,<X.Y+1.0`, and a 0.96.x patch adds no API another family package imports. Same answer: file the paired review's findings on v0.96.7's nats reply-route aging (two that can drop a reply across a handover, four nits) as ONE issue. Not granted: merging any PR, a tag, a yank.

**2026-12-09 (later).** Asked (1) to refresh #1447 with `main`'s 0.96.7 and push, (2) to ship 0.96.8 from `release/0.96.x` with sibling floors raised to `>=0.96.7` and yank 0.96.6, (3) to file one issue each for the released-code bugs the #1447 review found (NATS size check ignoring the expects-answer header, urgent; `ProcessWorkers` and `functools.partial`; stale `NatsChangeLog.declare(anchor=...)`; cross-module private imports; hand-rolled cancels in `parked_writes.py`) plus the `test_keep_record_live` read-bound failure, and (4) to hold the evals cumulative review until #1447 merges, so one review covers both develop merges, the owner said "yes to all". Item 2 is held: a `>=0.96.7` floor breaks CLAUDE.md's lockstep rule, which `test_intra_family_version_bounds` enforces as `>=X.Y.0,<X.Y+1.0`, so it went back to the owner as a fresh question. Not granted: merging any PR, a tag, a yank.

**2026-12-09.** Asked whether to merge `main` back into `develop` as its own PR (after #1434), so `develop` carries v0.96.6 and its `MIGRATIONS.toml` section and the two evals release-labelling tests go green, the owner said "Yes". So a branch off `develop` merges `origin/main` (true merge commit) and is PR'd into `develop`, following #1384 (main v0.96.2 back into develop). Not granted: merging that PR, merging #1434, a tag.

**2026-12-09.** Asked whether #1163 is a weird thing to merge on its own, and whether to merge it into `evals/main` and make it the full evals PR: `evals/trust-numbers` is already wholly inside `evals/main` (0 commits outside it), so nothing is merged. #1163 becomes the whole evals line's PR: retitled as such (the #862 precedent, "the whole evals line in one PR"), its body led by that, and its branch moved to the evals line's head after the develop merge. It is kept rather than replaced because it already carries 3 comments and a review.

**2026-12-09 (night, #1399 landing).** Asked (1) to merge `evals/decided-false-rate` into `evals/main` with a true
merge and tell Discodon the ref, and (2) to confirm or veto the two inferred decisions in
`.prawduct/artifacts/build-plan-evals-decided-false-rate.md` (the three counts are over asserted claims, so they add
up; `<c>_undetermined` sits beside `<c>_unverifiable`), the owner said "1 yes. 2. confirmed". Not granted: a release.

**2026-12-09 (night, #1399 verify).** Asked whether to force the verify pass over the review fixes for #1399, as
granted for #1397 the same day, since the only failures are the three inherited v0.96.7 release-section tests that
fail the same way on the merge-base e71cb845e. The recommendation (yes; then land the fixes in one commit, push the
branch, and ask before merging into `evals/main`) drew the owner's "yes to recs". Not granted: merging into
`evals/main`, a release.

**2026-12-09 (night, #1468).** Relayed by the Discodon session (recorded in Discodon's owner-rulings.md too). Asked
whether 3tears should build #1468: claim evidence per criterion, additive, where a criterion naming no cut reads today's
single evidence, with Discodon moving its pin once it lands. Owner: "Yep go". No cross-criterion claim reader is in
scope (Discodon, same day: D4's cross-criterion matching is not in this plan). Not granted: merging into `evals/main`,
a release.

**2026-12-09 (night, #1399).** Relayed by the Discodon session (recorded in Discodon's owner-rulings.md too). Asked whether the 2026-12-03 truth objective still stands under the 2026-12-09 truth source (truth decided only on shared evidence): the aggregate is false ÷ (true + false), with the true, false and undetermined counts shown beside it. Owner: "yes, thanks for the explanation". So #1399 is built as rewritten, not closed: a `<c>_true` count and `<c>_false_decided_share`. Earlier the same day, the owner also ruled that the decided false rate is displayed only, never ranked, for now. That settles #1399's one open question: `false_decided_share` stays a diagnostic beside R1, and neither ranks beside R1 nor replaces it. Not granted: a release.

**2026-12-09** (relayed by the Discodon session; recorded in Discodon's owner-rulings.md as "truth is the system's
best understanding"). "truth should be our best understanding as a system, above and outside evals and the run". This
replaces the 2026-12-02 ruling behind #1399 ("if in research, true/false, but if not in research, undetermined"). So a
claim's truth is decided only on evidence every arm shares: the case key, case documents, the web check, and later a
Heresay snapshot pinned per campaign and given as `case` documents. A run's own research only grounds a claim. That is
the split already built (design-claims-boundary Decision 5: `run` never decides truth), so no engine change follows.
#1399 is rewritten: its truth-from-research ask is dropped. Its source-independent asks stay (a true count, and a
false rate over decided claims, from the 2026-12-03 truth-objective ruling). The 2026-12-03 grounding ruling (plain and
flagged ungrounded as two counts) moves to #1466.

**2026-12-09 (later).** On #1397, asked (1) to merge `evals/blind-read-sittings` into `evals/main` with a true merge,
push it and move #1163's branch (`evals/trust-numbers`) to that head, and (2) to tell Discodon about the new
`blind_read_sitting_answer` PersonOperation, `read_aspect` and the sitting actions, the owner said "Yes to all recs".
Not granted: merging any PR, a tag.

**2026-12-09.** On #1397, asked (1) whether to force the verify pass over the inherited v0.96.7 release-section
failures (R-1 of the evals line), which fail the same way on the branch's merge-base, instead of adding those sections
on this branch, and (2) whether a sitting should read each candidate on its own random share of the cases (about 1/k
of them), so no control output is shown twice, the owner said "Yes to both". See the Decisions in
`.prawduct/artifacts/build-plan-evals-blind-read-sittings.md`. Not granted: merging any PR, a tag.

**2026-12-03.** On the five items left after phase 0 and phase 1 were built: "Yes to all". (1) Open the phase-0 PR
(`chore/test-cacheability`) now. (2) Confirmed: every package that reads through `threetears.ambient` declares
`3tears-ambient` in its dependency floor, and `ambient.real_now()` is the standard's one exception route, for an instant
an outside party compares with its own clock (`build-plan-ambient.md`, `architecture.md` § Direction). (3) The 14
Hypothesis `@given` tests stay declared uncacheable rather than converted to fixed draws (`build-plan-test-cacheability.md`).
(4) iam's timing-equalisation hash keeps its fixed salt (`packages/iam/src/threetears/iam/passwords.py`). (5) Acknowledged:
the maintainer registers `3tears-ambient`'s PyPI trusted publisher before the release that first ships it
(`docs/releasing.md`).

**2026-12-03.** On where the ambient-source owners live: "Yes to ambient". A new zero-dependency family package,
`3tears-ambient` (`threetears.ambient`), owns the wall clock, ids, non-secret randomness and host facts. It is released
in lockstep like every family member; the maintainer registers the new name on PyPI. Lands in the build plan on
`feat/ambient` and that package's README.

**2026-12-03.** On test cacheability, after the testament and prawduct sessions answered: "Yes phase 0 and 1 now, but also
consider how large and sprawling 3tears is ... no hacks, aim for plumbing testability, standards for low level
clock/random/other access through in order to enable caching and simplicity." Scope: phase 0 (process-wide and
import-time reads, a suite of its own for the tests that read release tags, hypothesis) and phase 1 (owners for the clock
and randomness in production code, pinned per test). The bar is a family-wide standard for how code reaches the clock,
randomness and other ambient sources, not per-site patches. Phases 2 and 3 (the tests' own reads; turning on the
`Test caching` switch) wait for a measured rerun. Phase 0 lands in `build-plan-test-cacheability.md` on
`chore/test-cacheability`; phase 1, the family-wide standard, in `build-plan-ambient.md` on `feat/ambient`.

**2026-12-03** (derived, not newly given). Whether 0.97.0 keeps a copy's read of the old whole-table record
(`legacy_whole_record`), which #1395 left open when it kept develop's contract step. Derived from the owner's
rolling-upgrade ruling of 2026-11-12 (`rolling_upgrade`: a release reads what the release before it writes, during a
roll): a hub older than 0.96.4 still announces a migration as the whole-table record naming no reach, so a 0.97.0 copy
must read it as 0.96.x does. The read stays until 0.98.0: the copy follower's re-read and its rolling_upgrade
declarations (`until="0.98.0"`) in `copy_follower.py`, `copy_checkpoint.py`, `copy_stages.py` and `cache/duckdb.py`, and
the registry's `whole_record` drop. Lands on `merge/main-0.96.5-into-develop`.

**2026-12-02.** On the flaky timing and speed tests (#1374), asked whether to keep waiving them case by case: "No fix
them i am tired of this bleeding. We have to stop the flaky timing tests. So fix the ones causing you issues". So no
more waivers for these: each test keeps the property it proves and measures it in a way a host's load cannot move. On
the off-loop tests' 5 ms loop-hold bound, where the measurement showed the loop really was held: "Fix the code". The
refill and keyed-read bound stays at 5 ms and production is fixed instead of the bound loosened (a long reply decoded in
turns, a returning delete's records let go of off the loop); the settle's own bound, max(20 ms, a record build's half),
is unchanged, its records now made taking turns. Lands on `fix/flaky-timing-tests` (PR #1386).

**2026-12-01.** Merging the open-PR batch (#1284, #1170, #1305, #1345, #1347, #1354, #1342, #1323) while develop
awaits the v0.97.0 bump: a PR in that batch may merge with `gh pr merge --merge --admin` when its only failures are
`test_api_growth_requires_a_minor_bump` (the pending version bump) and the same known runner flakes already seen that
day (TransactionTooOldError in test_append_only_writes, test_bytecode_check on GitHub runners, and the loop-timing /
off-loop / stage-speed / claim-cost / publish-cost tests), in code the PR does not change, each failure listed on the
PR before it merges. Any other failure goes back to the owner. The owner was explicit that this is temporary, until
the timing tests are improved (#1374), and that an agent never decides on its own that a timing test can be skipped:
outside this batch, ask every time.

**2026-11-29.** On the four test seams Hearsay reported (sign-in values, the evals engine's clock and ids, the log
formatter's stamp, the breaker registry's fingerprint key), asked whether to file them as issues, the owner said:
"Don't file just fix, using subagents". Plan: `build-plan-test-seams.md`; the evals seams ride the evals line on
`fix/evals-clock-seams`.

**2026-11-29.** On iam's verify side still reading the wall clock (PyJWT takes no clock; the only route past it is a
hand-written expiry check the alg-pinning tests forbid), the owner said: "Yeah leave as is. Optimize but not to the
point of pain or risk". Applies to the test-seams work generally: seam what is cheap and safe, and stop where a seam
would weaken a security check or cost more than it frees. Recorded in `build-plan-test-seams.md` Decisions.

**2026-11-29 (temporary).** The owner: "We're in a bit of a reset and discodon working on evals; for now we can relax
our release criteria and make major breaking changes with less process. No other client is using us right now. So
optimize for velocity over stability (we will need to get stable and restore controls once this work is done)".
Read as, until the owner restores them: breaking changes need no deprecation, shim, MIGRATIONS ceremony beyond what a
generator refuses without, or tier caution; one boundary Critic per branch, warnings fixed only when cheap. Unchanged:
CLAUDE.md's hard rules (no attribution, merge commits only, no force-push, lockstep versions), tests as contracts, and
only the maintainer merges into develop/main. Restoring controls is owed when this work ends.

**2026-11-28.** Asked (1) to approve building discodon-search-extract.3 (evals/main 96bb4db5b merged into
integrate/discodon-search-extract, pool-gated) and Discodon pinning it, (2) to approve the paid pass at the new pin
(about $0.70, plant_lie and hedge_lie under option B), (3) to run or waive Discodon's Stage 5 paid writer check (up to
$3), (4) to fast-forward evals/trust-numbers (#1163) to evals/main once .3 is gated, and (5) to dismiss the
branch-landing and git-tidy advisories, the owner said: "yes all approved". The writer check runs; the order is .3,
pin, paid pass, the owner's human review.

**2026-11-28 (later).** After paid pass 4 (story-set-pass-4-73e56cd86: comparable lie misses 3 to 0, restate 8/12),
asked (1) to close #1338 with option A dropped as not needed, (2) to file the wrong-relation contradiction (a true
claim read unverifiable through a `contradicts` stance taken from another relation) as a verifier regression case,
and (3) to file the restate drop for its own look, the owner said: "Yes to all recommendations".

**2026-11-26** (relayed by the Discodon session). On Discodon's no-spend diagnosis of discodon #3526: "Agreed on all
recommendations". Two package issues are filed. One redesigns the claim extractor's `restates` pointer so it is
verifiable, resolved by the quoted earlier excerpt rather than a list position, and scores the tag against the
claim corpus's 35 `repeat_of` labels. The other covers a planted lie the truth step graded supported. Ruled in the
same answer, host-side: back-announces ("That was X by Y") are not repetition under R4, which counts world claims
only, while D9 grades them for order under R5; the runner's R2 follows the goals doc's definition; and the 6-claim
per-cell web-check cap stays as it is for now.

**2026-11-26.** On the model key pool's cumulative-review asks: "Yes to all recommendations". That covered:
- R-2/R-3: a per-model forbid skips that key for the one call. It never moves or pulls back the pool's shared active
  key; moves and pull-backs are decided on whole-key states only. This amends KP-D2 in
  `docs/model-key-pool-requirements.md`.
- R-6: the persisted formats are confirmed. Money is a Decimal stored as text, open reservations are a map inside the
  account row, and migration v004 creates the two coordination tables. Hearsay is confirmed as the sole outside
  consumer of `BudgetLedger` and `KeyPoolMetrics` (`tests/enforcement/_public_api_consumers.txt`). The fifth inferred
  decision, the store Protocol in generic ledger terms, was not put to the owner. It stands as inferred because it
  is a code surface, not a persisted format: changing it later takes no migration.
- R-7 follow-up: file one issue to confine the 9 pre-existing third-party private reaches in
  `providers/claude_cli.py` and `providers/openai.py` (underscore shape J) to one module per library.
- The git-hygiene advisory: tidy the 369 merged local and 24 merged remote branches, from the dry run's list.

**2026-11-26** (relayed by the Discodon session). On the four eval issues Discodon's triage found package-side
(discodon #3465, #3470, #2755, #3082): "Yes to all recommendations". So each is filed as its own 3tears issue. For
#3465, a name the reply mentions and declines is handled in the package by an opt-in offered/declined mark that
`SetGrader` reads, with no host-side filter. In the same answer: the 954-claim agreement run (discodon #3526) is held
until a no-spend diagnosis of its invented-detail and repetition controls lands, and story-set work leads.

**2026-11-26.** On the three rate-limit follow-ups:
- A rate limit whose wait exceeds a per-pool threshold (default 120 s) counts as exhaustion and moves to the next
  key, holding the old one until its reset: "yes agreed but I don't think this is a real thing". So it is built as a
  cheap guard against provider daily caps, not as a headline feature.
- Pool-side retries of a rate limit (OpenRouter, whose SDK never retries a 429): "sounds good on 2 retries". That is
  2 retries on the same key, honouring `retry-after` up to the threshold, then the error reaches the caller.
- OpenRouter's `weight_exceeds_budget` 402 skips that key for this call only and marks nothing exhausted: "agreed".

**2026-11-26.** On the model key pool, when asked whether a rate-limited key may get one more attempt after the
pool's wait: "let's separate rate limiting from quota exhaustion. Assume all rates are the same. For now, rate limit
means retry. Quota exhaustion means move to next key. Hopefully we can tell the two apart." So a rate limit never
moves the active key and is never a per-key state. It is retried on the same key, as the provider SDK retries it
today, honouring `retry-after`. After those retries it reaches the caller unchanged. Only quota or credit
exhaustion (and revoked or forbidden keys) moves to the next key. This replaces the Q4 ruling of the 2026-11-26 entry on the model key pool's open
questions (wait for the
earliest `until`, cap default 0), which no longer has a case, and the rate-limit parts of KP-C2, C3, D3, H4 and K1.
Lands in `docs/model-key-pool-requirements.md` and the build plan.

**2026-11-26.** On the seven security-model rules with no enforcement gate: "yes to all", as proposed. Rules
1, 2, 5 and 7 (session token carries identity only; an admin grants only what they hold at every scope; tool-pod
identity from a verified token; secrets by reference) are ratified Critic-only. Rules 4 and 6 are ratified
in-transition: erasure never deletes audit rows (tracked in #1313), and the SSRF check on every request (tracked in
#1314, retitled to the gap the code names: browser-rendered fetches check only their first URL). Rule 3 (an unowned
namespace matches no caller) was proposed in-transition on the premise that the evaluator had no gate; it has one
(`test_a_null_owner_matches_nothing` in `packages/agent/acl/tests/unit/test_evaluation.py`, with
`tests/enforcement/test_namespace_owner_is_always_carried.py` over construction sites), so it was recorded
steady-state and no tracking issue was filed. Landed in `security-model.md` § Direction. The owner confirmed rule 3 as steady-state, test-enforced ("yes confirm", 2026-11-26).

**2026-11-26.** On the governance advisories report: "Yes to all recommendations." That covered:
- Ratify the strategy artifacts' test-backed candidate norms in bulk, once duplicates are removed. Security-model
  rules with no gate are not ratified; each goes to the owner for its own ruling.
- Ratify the test-fakes rule, with the why "a fake that names no protocol can drift from production and pass
  against an API production lacks".
- Keep the force-push why as ratified on 2026-11-26.
- From `CLAUDE.md` § Conventions, ratify only "uv only, no poetry"; the rest stays descriptive, held by config.
- Do not ratify "consumers pin the whole family to one exact version" here: it binds downstream repos.
- Record and ratify two earlier rulings that lived only in a session's notes (at their own dates, 2026-10-28 and 2026-10-19).
- Migrate the markdown backlog to GitHub Issues in `pacepace/3tears` with the approved batch (MOD-7R2K, MOD-4QW9),
  the cutover landing on #1305's branch.
Landed in the `## Direction` sections of the strategy artifacts, the `project-preferences.md` Enforcement table,
`.prawduct/artifacts/migration-scrub-decisions.md` and `project-state.yaml` `backlog_service_repo`.

**2026-11-26.** On the model key pool's open questions (`docs/model-key-pool-requirements.md` §6), the owner chose:
- Q1, where the durable spend and state store lives: "Core primitive (Recommended)", a budget ledger in
  `threetears.core.coordination`.
- Q2, whether the tracker's `cost_usd` also prices cache reads and writes: "Yes, same release (Recommended)", with a
  release note.
- Q4, whether a call waits for the earliest retry-after when every key is only rate-limited: "Per-pool cap, default 0
  (Recommended)".
- Q3 ("spread" policy) was not asked; v1 follows the doc's recommendation and ships no "spread".
On how to build it without governance loaded: "1305 has the prawduct onboarding. Should we switch to that branch,
reload plugins, and build on top of that?" The key pool branch `feat/model-key-pool` stacks on #1305's branch. Landed in
the requirements doc §6.

**2026-11-26 (late evening).** Asked (1) whether Discodon runs the fresh paid story pass that measures the
claim grader fixes (restate baseline 3/12, plant_lie 4/6) and (2) which filed evals issues go next, with the
recommendation #1326, #1331, #1330 and #1332 built in parallel, the owner said: "yes to all. Of those next steps".
The paid pass is Discodon's to run at evals/main 8a92fd132; the four issues build as one batch on evals/next.

**2026-11-26 (night).** Asked (1) whether to push the ruling record, (2) whether to tidy merged branches or file the
advisory-vs-dry-run disagreement on prawduct, and (3) whether to triage the backlog or build #1334 and #1336, the owner
said: "1 yes / 2 yes file on prawduct / 3 yes the follow-ups". The tidy is not run: the dry run finds nothing, so the
disagreement goes upstream as a prawduct bug. #1334 and #1336 build as one batch on evals/next
(evals-main/.prawduct/artifacts/build-plan-evals-two-1126.md).

**2026-11-26 (night, relayed by the Discodon session).** On #1338 (a planted lie reads supported through a case
conflict or a compound claim), the owner said: "Yes to all of your recommendations". As proposed: a case conflict
takes the #1326 re-ask; a conflict that still stands reads unverifiable with evidence_conflict; the web never decides a
case conflict; compound claims go to design first. Item 3 (a lost cell keeps its call ledger) is built with item 1,
because item 1 adds to the budget that item 3 makes visible. Not covered: the next Discodon pin and any paid pass.
Plan: evals-main/.prawduct/artifacts/build-plan-evals-conflict-1338.md.

**2026-11-26 (night).** Asked to approve the prawduct bug report's exact bytes, and to choose between (A) extraction
splits coordinated values and (B) a support must cover every value the claim states, for #1338 item 2 (recommendation:
B, folded into the conflict chunk's verifier identity move; A only if compounds still slip), the owner said: "Yes
approved on prawduct and B". Filed as brookstalley/prawduct#1266. B lands in chunk 02 of
evals-main/.prawduct/artifacts/build-plan-evals-conflict-1338.md; design note design-claims-compound.md.

**2026-11-24.** On the seven unintegrated evals delegate branches (all pushed; worktrees removed,
branches kept):
- Re-root (`evals/bp-x0`, `bp-x1`, `bp-x2`, #1199): "Still wanted, later." Keep the branches as the
  starting point: `bp-x1`'s rewrite script as is, `bp-x0`'s name map regenerated at the cut-over
  base (its 541-name map predates the removal of the unreached exports), `bp-x2` redone.
- S5a-3 (`evals/bp-s5a3`): "Drop S5a-3." Structure work is paused and main has moved past it. If
  S5b returns, it is rebuilt from current main; the pushed branch is reference only.
- B1 (`evals/bp-b1`): "Park it as source." Not merged. When a report needs the people-corrected
  difference, a fresh branch from evals/main takes only the estimator, without the 20/80 floors
  (the 2026-11-16 ruling).
- R1 (`evals/bp-r1`) and M0 (`evals/bp-m0`) were not asked; they follow from earlier rulings and
  are recorded in the evals program plan (`program-big-picture.md`, 2026-11-24).

**2026-11-24.** The extract fix's Critic verify pass may run with `--force`: the worktree had no
session marker, and the suite had run on that exact tree.

**2026-11-24.** On Discodon moving its 3tears pins to tag `discodon-search-extract.1` (1830f1c06: evals/main
cf1fb6585 plus the search extract fix, #1306) now, before a release carries #1306, the owner said: "Yes agreed". That
moves search, interfaces, observe and models from PyPI 0.77.0 to that one git commit and replaces `media-contracts`
with `interfaces`. In the same answer the owner agreed to push the 2026-11-24 rulings onto #1305's branch.

**2026-11-22.** On the untracked notes in the `evals/main` worktree's `.prawduct/artifacts/`: "yes to
your recommendations, and move those discodon-*.md files to the discodon repo's docs for its own
agent to sort out", then "yes commit" for the four dated analyses. The design notes and analyses
are committed on `evals/main`; the second opinions and upgrade notes are deleted; the two discodon
notes went to Discodon, whose session deleted them and filed pacepace/discodon#3593. Raw eval data
stays local under `.prawduct/artifacts/blind-read-*/` (`.gitignore`).

**2026-11-22.** "yes push, but we cannot merge PR's." Sessions push work branches and
never merge a PR; the maintainer merges. Landed in `project-preferences.md` § Workflow (PR merge).

**2026-11-22.** "For test execution, everything that can run on testament should run on testament."
Landed in `project-preferences.md` § Workflow (Inner-loop verification, Delegate verification).

**2026-11-22.** "For delegation, yes light testing for delegates, and if several delegates are
running a dedicated integrator subagent should be used to maintain and merge into an integration
branch. Main model can use judgment for when that becomes more efficient than doing integration
itself." Landed in `project-preferences.md` § Workflow (Delegation, Delegate verification).

**2026-11-22.** Write the seven missing strategy-class artifacts properly (not stubs), with
subagents "when efficient and when sequencing makes sense", then push.

**2026-11-22.** On the prawduct health check's repair plan: "yes approved on all." That covered
narrowing `.gitignore` so prawduct's governance state is tracked, scaffolding the core state
(`init-product`), moving the governance anchor into `AGENTS.md`, adding the unloaded-plugin
tripwire hook, filling `project-state.yaml` and `project-preferences.md` from the repo, declaring
testament as the test-evidence command, and configuring the review-notes transport. Landed in
`.gitignore`, `.prawduct/`, `AGENTS.md`, `CLAUDE.md` and `.claude/settings.json`.

**2026-11-22.** On the build plans whose branches were gone: "I believe all shipped, and it's
harmless to be wrong." Every live plan was archived as completed under
`.prawduct/artifacts/archive/`, with the release that carried it where a tag holds it.

**2026-11-22.** On recording the API versioning decision: "Yes to the API versioning policy."
Landed in `project-state.yaml` `design_decisions.api_versioning_approach`: the lockstep family
version, minor-line bounds, and API additions in a minor bump, as `docs/releasing.md` and the two
enforcement tests already hold. No deprecation rule beyond the alpha notice was given; that is
recorded as such, not invented.

**2026-11-22.** "Please also make sure change logs are the modern fragment style." The change
record is `.prawduct/changes/`, one fragment per scope; there is no `.prawduct/change-log.md`.

**2026-11-15** (recorded 2026-12-17). A `3tears-evals` host-contract name moves in a single cut-over: no shim is exported
beside the new name, and its record in `packages/evals/MIGRATIONS.toml` names what replaces it. Landed in that file's
header and in `api-contract.md`, "Deprecation & Compatibility".

**2026-10-28** (recorded 2026-11-26). Pricing is the host's: the engine reports tokens and models, the host injects
prices, and 3tears ships only a swappable dev default. The owner rejected a rate table inside the engine as too
monolithic: "for all we know the consumer has a special deal with OpenAI". Landed in `architecture.md` § Direction.

**2026-10-19** (recorded 2026-11-26). The maintainer sets versions at release; a work PR never pre-picks one. Given
after v0.71.0 shipped without the evals stack that had pre-claimed 0.71.0, forcing a re-version of three stacked PRs.
Landed in `operational-spec.md` § Direction.
