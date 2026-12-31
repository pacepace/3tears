# Open problems

**For** anyone planning work on the engine, or wondering whether a weakness in a report is known. **Answers:**
what is missing today and why it matters. Each entry is a gap in today's code, or a limit chosen on purpose and marked as such: what is missing, why it
matters, and the fix where one is known. Each has a tracking issue; the change that closes it deletes its entry,
except a limit decided on purpose, which stays, marked "Decided in" its issue with the decision, so the record
survives. The figures behind several entries are in [measuring soundly](measuring-soundly.md), and the outside
sources in [prior art](design.md#prior-art).

## Measurement

### Equivalence needs a declared range (accepted limit)

Decided in [#695](https://github.com/pacepace/3tears/issues/695): a measure that declares a margin and no
`value_range` is never tested for equivalence, so it never reads `equivalent`.

With no declared range no test of a mean holds its error rate at a few cases (an unbounded value can hide a rare
large move). The paired t-test the engine used there claimed `equivalent` 11-13% of the time against 5% on skewed
coarse values. Every engine measure with a margin declares its range, so this binds host measures. Such a
comparison still reads `improved`, `regressed` or `not_separated`; its equivalence is untested, with the reason
"declare value_range on this measure to test equivalence", and a report says so once per measure. Fix, on the
host's side: declare the measure's range.

### On a few cases a rate floor reads unclear (accepted limit)

Decided with the fix that made a rate clause read the bounded interval (`.30`; no issue filed yet), and kept when
decision rules became floors (the campaign rewrite, durable v16).

A rate floor reads `held` and `broken` only on the bounded interval, for the overall pass rate and each check's
alike, at the nominal 95%, and that interval holds its error rate at every n
([why](measuring-soundly.md#a-floor-is-held-only-on-the-bounded-interval)). On a handful of cases it is wide. Even
when both arms pass every trial, it allows a drop of 46 points at 7 cases and 13 at 30 cases: no valid interval shows
a rare large drop is absent from a few agreeing cases. So at 7 cases a 10-point floor reads `held` only on a sweep
(the candidate passes every trial the control fails), and `broken` only on a drop far past its margin; otherwise it
reads `unclear`, saying how far the interval reaches, and its `To show the floors hold` row says how many cases
would settle it. Discodon's G2 re-ask at 7 cases should expect `unclear` on its rate floor unless the candidate
collapses. A floor never blocks, and only a broken one caps a standing, so an unclear one changes nothing; it is
the reader who is left without the warning's answer. Fix, on the host's side: more cases, or a wider margin the
decision can live with. The t interval would settle sooner, but at the margin it read `held` up to 14% of the time
against the 2.5% it states.

### A guardrail is held only on a declared range (accepted limit)

Decided with the fix that made `held` a bounded test's claim (no issue filed yet; tracked with
[#697](https://github.com/pacepace/3tears/issues/697)'s guardrail pillar): a guardrail with an allowance, on a reading that
declares no `value_range`, is never read `held`. One declared at 0 is a count and makes no such claim, so it can be.

`held` is a claim of safety. With no declared range no test of a mean holds its error rate at a few cases, and the
t interval the engine read it off claimed `held` up to 9.5% of the time against 2.5% at the margin on skewed coarse
values. Such a guardrail now reads `undecided`, with the reason "declare value_range on this measure (on an eval,
grader(..., range=) beside the guard)". Fix, on the host's side: declare the reading's range. A pass/fail scorer and a judged
scale declare theirs already.

**The breach on such a reading is still the t interval's, and its rate is not guaranteed.** Simulated at 30 cases
with no margin, on 1-5 differences that are -1 on most cases and +4 on one in five (an arm no worse than the
control that looks worse in most samples), it read `breached` 4.1% of the time against 2.5%. A false breach blocks
a good arm, which is the lesser harm, and refusing every breach without a range would let a blatant regression on an
unbounded measure be adopted, so the t breach is kept and the gap recorded as a strict xfail in
`tests/test_simulated_guardrails.py`. On a declared range the breach is the bounded test's, and holds its rate.

### An interval on a mean cost is wide, and holds only up to the skew tested (accepted limit)

No issue filed yet. The interval on the mean of a spend or a time is the
union of the clipped t interval and a log-scale interval
([measuring soundly](measuring-soundly.md#variance-k-and-how-many-cases)). Three limits come with it.

- **No interval on a mean holds its level when the cost is dominated by rare large cases the sample may not
  contain.** An agent that occasionally loops is that shape. The interval holds on lognormal-like values (tested:
  lognormal to log-SD 1.5, gamma, exponential, normal). With one case in ten 30 times the rest it is the t interval
  and covers as it does: 40%, 66%, 89% and 94% at 5, 10, 30 and 100 cases against the 95% it states
  (`tests/test_simulated_floored_mean.py` pins it as a strict xfail). Nothing on the page says which shape the cases
  have; a cost's maximum and p95 beside its mean are the reader's only sign.
- **Cases all equal above zero state an interval of no width.** Ten identical cheap calls say nothing of a dear
  one: where one case in ten is 30 times the rest, 59% of 5-case samples and 35% of 10-case samples hold only the
  cheap kind. Every case at zero states no interval; this one was left as every equal sample reads.
- **Off the lognormal with values near zero it stays wide.** On uniform or exponential values it is about three
  times the t interval's width at 100 cases, and does not narrow to it.
- **A case far below the rest widens the upper end.** The log scale reads spread in either direction as skew, so
  one near-free case (a refusal, a cache hit) among ordinary ones gives an upper end well past what the mean could
  reach. It errs wide, never narrow. A fix would read the spread from the upper tail alone; none is built.
- **Under five cases above zero there is no interval**, where a t interval used to be stated. Bounds that
  hold their level there span orders of magnitude. A readings cell, an evidence row and a bar proposal say so, and
  that five cases above zero give one.

**Two intervals beside it are still t intervals, and neither is checked on skewed values.** A difference between
two arms on a spend or a time, and the launch estimate's fallback band for a history holding a zero cost, which says
on the band that it assumes symmetric costs.

### "Costs less" cannot rule out a rare, very dear reply (accepted limit)

A cost floor reads `held` (the candidate costs less) on the paired t interval over the cases' costs. Pairing cancels
the skew two arms share. It cancels nothing where the tail is one arm's own: a candidate 10% cheaper on every reply
but one in a hundred, which costs eleven times the rest, has the control's mean cost, and over 20 cases of 6 tries the
floor read held 20% of the time where the interval states 2.5%. All of the excess is in the samples that hold no dear
reply (31% of them, of which 64% read held; with one in the sample, 1%). Nothing in such a sample says a dear reply
exists, so no interval on it can know. A bounded test over a declared cap on a reply's cost would hold its level, and
at a cap twenty times the mean reply it read nothing held at 20 cases, a candidate three times cheaper on every case
included. So the claim stands and a page says once what it rests on: `v2 costs less per reply, from 20 cases; a rare,
very dear reply could be missed`. A floor read broken says nothing of the kind: a rare dear reply of the candidate's
would only strengthen it. Open: a declared cap as an opt-in for hosts that run with one, and each arm's dearest reply
printed beside the claim.

### An interval on a score holds its level on the spread it sees (accepted limit)

A mean on a declared range that is no yes/no rate (a 1-to-5 score, a share of a reply) takes Wilson's interval on its
place in the range, at the sample size its own standard error implies, united with the t interval
([measuring soundly](measuring-soundly.md#variance-k-and-how-many-cases)). Four limits come with it.

- **It does not cover a kind of case the sample lacks.** A two-humped score with a fifth of its cases low, each run
  six times, was covered 89% at 10 cases and 94% at 20: a tenth of 10-case samples hold no low case
  (`tests/test_simulated_ranged_mean.py` pins it). It holds there from 50 cases.
- **Near an end it runs wide on few cases.** The size is capped at the observations near an end of the range, so
  five cases near the ceiling read several times the t interval's width, and 20 cases of one try up to 2.5 times.
  The t interval's narrowness there was the error (it covered 34% to 93%), but a score of fours among fives is
  covered 97% to 100% where 95% is stated.
  The cap loosens toward the middle of the range and is gone only there, so tight values part of the way up read wide
  too: field accuracies close together around 78% read 68 to 85%, where the t interval read 75.5 to 80.5%. It errs
  toward saying less than the cases show.
- **Cases that all scored alike read as a rate over the cases.** Twenty cases at 5 of 5 read `[4.3, 5]`: at most
  that share of cases could differ, and one that did is taken to fall anywhere in the range. Twenty cases all at 4
  read `[3.1, 4.6]` by the same rule, wider than nineteen at 4 and one at 5.
- **The difference between two arms is still the paired t interval.** Arms alike near the ceiling are called apart
  at most 5.7% of the time, and a true gain is overstated (the truth below the lower end) at most 1.3% of the time.
  Its far end is short: the true gain lay past the upper end often enough that it covered 87% to 94%. No verdict
  reads that end on a t interval (a claim that a change is small reads the bounded test), so it is left.

### An interval on a mean count holds its level on count-like spreads only (accepted limit)

[#1183](https://github.com/pacepace/3tears/issues/1183). A count (tokens, turns, calls, findings) keeps the t
interval's lower end and takes a further upper one: the score bound for a variance that grows in proportion to the
mean, on the sample's own spread ([measuring soundly](measuring-soundly.md#variance-k-and-how-many-cases)). Five
limits come with it.

- **It is held on Poisson-like and moderately dispersed counts.** From 5 to 50 cases it covered at least 95%, less
  the simulation's error, on Poisson counts at mean 0.1 to 10, negative-binomial counts of size 2, counts zero in
  seven cases of ten, turns that are never zero, and cases repeated three times
  (`tests/test_simulated_count_mean.py`).
- **Counts whose variance is far above their mean are covered 88% to 96%.** Negative binomial at size 1 or 0.5, and
  token counts as skewed as a spend (lognormal at log-SD 1.0), where the t interval covered 82% to 94%. A token
  count is what a spend is priced from and is as skewed; reading it as a spend is read (the union with the
  log-scale interval) would hold its level and state no interval under five cases. Not done: it is one line in
  `bundle/measures.py`, and it removes intervals a page states today.
- **Rare large cases are not covered,** as for a spend: where one case in ten holds thirty times the events of the
  rest it covered about 55%, 65% and 88% at 5, 10 and 20 cases.
- **Every case at zero states no interval.** A run of zeros bounds how often a case is above zero, never how far. A
  Poisson upper end (about 3.7 events over the cases) would be right for a measure that counts whole events one at a
  time, and a measure does not declare that it is one. A bar on such a count is then not decided; a host that needs
  "no more than one case in ten has any" can read the share of cases above zero, a rate, which keeps its interval.
- **Equal counts above zero state an interval of no width,** as any equal values do: three cases of three turns each
  read `[3, 3]`.

The difference between two arms on a count is the paired t interval. With no true difference it excludes zero at
most 5% of the time on every shape above, the dispersed ones included, and it states no interval where every case
moved by one amount. With a true difference on a heavily dispersed count (a shared level of size 0.5, the arms
differing by a ratio) it covers 88% to 93%.

## Reporting

### A version that loses its own failing trials can look better

No issue filed yet. **A grader that raises on an answer it cannot read loses every trial that answer failed.** A trial the
setup lost counts for neither version, so the version that answered badly looks better than it is. Read after every case,
two versions that both pass 90% are then called apart in up to 43% of quick comparisons, where the page promises 5%.

A gap waits where the lost trials could close it, and where one version lost clearly more of them than the other. A few
trials do neither, and a quick comparison is read while they are still few: once more of them are lost the call is
withdrawn, and by then it may have been acted on. Two versions that behave alike were simulated at 20 cases of 6 runs, 40
of 3, 50 of 6 and 100 of 1, one of them losing part of the trials it fails, 4,000 quick comparisons and 1,500 campaigns a
design. The share called apart, lowest and highest design:

| Both pass | One loses, of the trials it fails | Quick, called at any read | Quick, at its last read | Campaign, read once |
|---|---|---|---|---|
| 40% | all | 0% to 6% | 0% | 0% |
| 70% | all | 0% to 27% | 0% | 0% |
| 80% | all | 3% to 35% | 0% | 0% |
| 90% | all | 12% to 43% | 0% to 5% | 0% to 6% |
| 95% | all | 8% to 27% | 0% to 22% | 0% to 23% |
| 98% | all | 0% to 12% | 0% to 9% | 1% to 24% |
| 80% | three quarters | 4% to 21% | 0% | 0% |
| 90% | three quarters | 9% to 21% | 0% to 7% | 0% to 10% |
| 95% | three quarters | 4% to 13% | 1% to 12% | 2% to 15% |
| 70% | half | 2% to 9% | 0% | 0% |
| 90% | half | 5% to 9% | 0% to 6% | 0% to 10% |
| 40% to 90% | 30% | 0% to 6% | 0% to 4% | 0% to 7% |
| 40% to 95% | 10%, or none | 1% to 4% | 0% to 3% | 0% to 5% |

**Another size can be worse.** Where one version loses every trial it fails and each case ran once, a campaign read once
calls the two apart in 19% at 30 cases where both pass 80%, and in 22% at 60 cases where both pass 90%.

The fix is on the host's side: have a grader return a fail for an answer it cannot read, never raise, and read the Lost
column of the scoreboard before leaning on a gap of a few points.

### What more cases cannot rule out (accepted limit)

"Shown better" says the gap is more than luck on the cases tested. Three things can still make it wrong, and more cases
cure none of them:

- **A kind of case too rare to be in the set.** Where one version collapses on such a kind, "better" can be false, and
  more runs of each case make that likelier, not less. Take 20 cases, two versions that pass 95% over all, and a kind that
  one case in 20 is of, which one version always fails. It is shown better in 16% of comparisons read alone and 2% in a
  campaign decided on nine where each case ran six times, and in 31% of comparisons read alone and 15% in a campaign
  decided on nine where each ran ten. Twenty cases may hold none of a kind rarer than about 1 in 7. Add the rare kinds you
  fear by hand, as a stratum.
- **Something else that changed between the runs.** If a version scores 3 points apart from one run to the next, two copies
  of it are called apart in 8% to 13% of comparisons at 20 cases, and 26% to 44% at 100. Run the control twice: the
  [A/A check](concepts.md#aa-check) shows what the setup alone moves.
- **On a quick comparison, small gains on many cases and a few cases broken.** Such a version can be shown better though it
  is no better on average. Take one that lifts five cases in six from 60% to 80% and drops the rest from 100% to 0, each
  case run five times. Read after every case, it is shown better in 7.1% of comparisons by 40 cases and in 7.8% by 100
  (20,000 simulated each), where the page promises at most 5%. Read the cases that got worse.

### Three choices a count of looks does not pay for

A look is a decision to collect more evidence after a comparison could be read. Runs launched together are one look, and
nothing is called better or worse until each has finished, so reading them part-way decides nothing. Three choices still
cost more than is counted, and the page says so for the first two:

- **Versions or aspects added one at a time, with no plan of looks.** Each joins the comparisons the campaign is decided
  on, but those called before it came were called among fewer. Nine added so, and the campaign read after each, call
  something in 4.3% of campaigns whose versions behave alike at twenty cases run six times, and in 5.5% [5.3, 5.7] at
  sixty (40,000 campaigns each). The page states the most it can be instead of 5%: 7.1% after nine added one at a time and
  read once each, 9.0% after twenty, and more with every further one. Under a plan, one nobody named before the first
  result is called nothing.
- **An aspect that runs later and is read on more than was counted for it.** A question on cost counts a pass rate and a
  cost on each aspect with no results yet, and one may then be read on two costs. What was called before it ran was called
  among fewer, under a plan too. The page states the most it can be: 6% where two were counted on each of two aspects and
  the second brought three, 8.4% where it brought ten. Launch every aspect together and it stays at 5%.
- **A size chosen from the control's results.** Launching the candidate on a number of cases picked after reading the
  control alone is counted as one look. In simulation that called two identical versions apart 7.7% of the time, where
  5% was stated.

Two comparisons are counted too few, and the page does not know it. A version nobody named is missed once every run of it is
deleted: its look still counts and its comparison does not. A sweep names none of its versions, and neither does a run put
in by hand under no arm. Archive a run rather than delete it, and its version still counts. And an aspect already read may
gain a reading at a later look, as a cost its first trials did not record. When it did is not stored, so where another
aspect was read again before that, the rate can be over what the page says.

Name every version and aspect and decide the number of cases before the first run, with the looks declared
(`planned_looks`), and launch the aspects together: none of these arises.

### A floor does not pay for a look nobody planned (accepted limit)

With no plan of looks, a declared floor is read at 95% at every look. A call of better or worse, and a drop shown inside
the margin its aspect accepts, are read more strictly the more often they are read. So a floor can come to be held by luck:
a version that truly loses exactly the floor's points was held at some look in 1.5% of campaigns read once, 7.3% of
campaigns read five times and 10.5% of campaigns read eight times (20 cases a look, each run once, a 20-point floor). On
the same points the margin's row can still read unclear beside a floor that reads held.

A guardrail is read the same way. A floor warns and never decides, and a broken one warns at every look. A written report names a held floor in its caveat on
looks, with the rate measured for it. The page code writes says a floor is read on its own interval, uncorrected. It does
not say that the interval is at 95% at every look. Declare `planned_looks` and the floor is read at the plan's level too.

### Latency read under concurrency is withheld rather than reported with a flag

No issue filed yet. A result whose latency was read while other cells or runs executed beside it
(`execution_mode: concurrent`) is left out of every latency comparison, bar and ranking, and the page says so once
in the methods' disclosures; a campaign whose runs were all concurrent reports no latency at all, so a question
asking "at lower cost per turn, and no slower?" gets no reading on speed and nothing on the first screen says why.
Open: whether withholding is right, or whether a contended latency should be reported with a flag that says what it
was read under (the way an unpriced cost is a floor the page names), and what a reader should see instead of
silence, on the first screen, when the one reading a question asks about was withheld. Discodon's G2 (2026-10) hit
this: 19 of 24 results were concurrent, and the only trace was a memo finding citing no reading.

### A reader cannot yet question a report's analyst (designed, not built)

Designed in [#1002](https://github.com/pacepace/3tears/issues/1002). A report's analyst had the whole context it
wrote from, and today that context is only an audit record. Chat would keep it available: a reader asks a stored
report's analyst a question, and the analyst answers from its own stored session, resumed, with read-only tools on
the same snapshot. A revision asked for in chat takes a draft's path (the invariants, then the editor) and stores a
new version, never an edit; and what readers teach it reaches the skill only as an owner-approved proposal in the
gap loop, never applied automatically. It would ship as an optional extra built on the agent framework, so the core
install stays as it is, and the host supplies the chat UI: a page or panel beside the report, never inside the
report's sandboxed frame. Open: how a reader conversation maps onto the framework's sessions, the turn contract
hosts build against, and whether a reader sees a question's cost before asking.

## Judging

### An operator's new judge case joins the live revision

Since `.30` the boot seed never adds a case to a judge template that already holds cases: the case waits for
`reset_definitions`, which writes a new revision, and runs of two revisions never pool. An operator's own
`judge_case_author` or `judge_cases_freeze` into such a template still adds to the revision in place, so runs of that
judge template before and after the write share a revision id while their cases differ. Fix: an operator's write into
a judge template that holds cases writes the next revision, as the reset does.

### Two results of one case count as two

Not decided; found by simulation with the blind read (2026-11-14), which is the first door that rates two results
of one case as a matter of course: a pair item gives one from each arm.

A judge's tier is decided on an interval that treats each rated result as its own cluster. Where a case's two
results draw judge errors that coincide (a hard case is hard for both arms), the interval is too narrow. At the
worst case, errors coinciding outright, a judge exactly at the bar (kappa 0.6) is awarded `calibrated` more often
than the 5% the bound claims, and the gap grows with the number of cases:

| Cases, two results each | Pass/fail | 1-5 | The same, errors independent |
|---|---|---|---|
| 10 | 2.7% | 1.9% | 1.1%, 0.6% |
| 20 | 5.3% | 3.8% | 2.8%, 1.9% |
| 30 | 5.9% | 4.4% | 3.2%, 2.6% |
| 60 | 6.7% | 5.2% | 3.9%, 3.4% |
| 120 | 7.0% | 5.7% | 4.2%, 3.7% |

Measured over 20,000 reads a cell; `tests/test_simulated_agreement.py` holds the cells that hold, pins the 60-case
pass/fail cell between 5.9% and 8%, and carries a strict xfail at the 5% bar. A read of one arm gives one result a
case and is unaffected. A model that answers a blind read always rates both outputs of every case, so it sits in
this scenario by construction; a person's read of pairs does too.

Fix, known: take the interval over cases, summing a case's results. Measured the same way it awards the tier 1.2%
to 1.8% of the time at the worst case and 0.4% to 0.7% with independent errors, so it holds the bound and costs
power. Until then every agreement line states its cases beside its results.

### A tier's bounds are conservative on a 1-5 scale

A tier is decided on score bounds for kappa
([evidence tiers](reading-reports.md#how-far-a-judged-score-can-be-leaned-on-evidence-tiers)). On pass/fail and
for separation at its floor, a judge at the bar earns the tier 2.5-4.5% of the time, close to the 5% allowed. On a
1-5 scale at the 20-result calibration floor it earns it 0.2-1.9% of the time. That spends power: a true-0.9
judge calibrates only 14-45% of the time at 20 results. An exact test under a stated
disagreement model would earn tiers on fewer results. It would be valid only for that model, though, and a judge
that occasionally reverses the scale breaks it. Not built. The floors are set where the power is reasonable:
separation needs 120 results.

*Evidence:* seeded simulation, 20 to 140 results, six marginals, 2026-10, `tests/test_simulated_agreement.py`.

### Pairwise judging (adopted for the report writer only, 2026-11-03)

Decided in [#599](https://github.com/pacepace/3tears/issues/599): declined engine-wide, and that stands. Every judged
score the engine stores is a single-trial score.

Reversed for the report writer alone on 2026-11-03. Its promotion read takes a pairwise preference as its primary
reading, built in `ops/report_writer/` with no engine change
([pairwise preference for the report writer](judges-and-calibration.md#pairwise-preference-for-the-report-writer)).
The writer is the exception because absolute scores cannot separate its arms:

- its loop revises every page toward the rubric the absolute judge scores, so absolute scores bunch at the top;
- a judge reading one page cannot see what the page leaves out, and beside another arm's page of the same case an
  omission shows.

**Why engine-wide pairwise stays declined.** A pair has no per-result value, so every layer that reads one would grow
a second shape:

- a pair score model, and a core schema bump;
- a pairwise prompt with its built-in identity;
- a post-run pass, since a cell never sees the other arm;
- a pair label key, pair ratings and their agreement;
- a preference summary, and a fourth comparison reading with its family, words and verdict;
- a bundle-shape bump, and pair cases in the judge kind.

That is about 2,700 source lines and 1,500 test lines: a program, not a fix. It is not planned. For subjective
comparisons elsewhere (tone, style), practitioners still find pairwise judging with position swap more reliable, and
"is arm B better than arm A" is still the pairwise case.

## Host contract

### A shared third-party quota can still be exhausted (accepted limit)

Decided in [#600](https://github.com/pacepace/3tears/issues/600): an accepted limit. The ceiling stays in memory
and per run, and a cross-run, host-declared per-provider quota is not planned.

The per-run metered-call ceiling (`run/metering.py`) refuses calls past a run's limit. It is in memory
and per run, so concurrent runs, out-of-run calls and the host's live traffic can exhaust one provider
quota together. Rejected when the ceiling shipped: a credit cap (provider-specific), folding credits into
the dollar cap (fails open with no rate card), a separate eval provider key. A fix needs a per-provider
quota the host declares, shared across runs.

### A price bound on rates the host does not guarantee is an estimate (accepted limit)

Decided by the owner, 2026-10-28; no issue filed. A cap is checked against each call's bound, computed from the rates the host's pricer answers. Where the host
cannot guarantee them (a router that may serve the call from another provider, the host's own key on a router), the
bound is an estimate, and a call it admits may cost more. Refusing such calls would refuse every routed call, so the
call is admitted and the estimate disclosed: a report says its cap was checked against estimates.

### Only the report writer has a token and turn budget (accepted limit)

Decided by the owner, 2026-10-28; no issue filed. A host with no price for a model can write reports on it under a budget in tokens and turns, and the page says the
report is unpriced. A run launch keeps its dollar rule: an arm nobody can price is refused under an enforced cap. No
host has yet needed an unmetered candidate.

### An aggregate over a scope past its read budget is refused (accepted limit)

Decided by the owner, 2026-10-27, and set per reader from measurement on 2026-10-30. The aggregating reads (a pivot,
a frontier, a history, a comparison grouping) and a campaign's bundle work in Python over every result they read, so
past their measured budget (`threetears.evals.analysis`: about 66,000 results for a history, a frontier or a
grouping; about 27,000 for a pivot and 28,000 for a bundle; about 105,000 for the spend lenses) they refuse, naming
the filters that narrow the call. Answering such a scope in one
call needs the aggregation pushed down into the store's SQL
([#996](https://github.com/pacepace/3tears/issues/996)). No run has a size limit: its reads are paged, though a few
readers still read a run whole (the CHANGELOG lists them).

## Worlds

### A world with state has no recorded lookups

Not built (no issue filed yet). A `World` with state refuses `recording=`, since its tools move the state it
is graded on, and one world cannot also hold stateless lookups whose answers are recorded, while `as_host` refuses
evals on two worlds, so no host can pair the two. Rung 4a (`examples/4-booking/agent.py`) therefore has no recorded tool
lookup beside its calendar: every tool it calls runs live in each cell.
