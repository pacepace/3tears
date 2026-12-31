# Reading the statistics

The pipeline computes every statistic. You read them and say what they mean in plain words. Never recompute one the tools returned. If a figure you need isn't returned, call `capability_gap`.

## How sure: the luck figure

A comparison carries a **luck figure** (`….luck`): if both arms behaved alike, how often would a gap this big appear? Code prints it in page one's table and explains it there, once. You never explain it again. After that a finding carries its tag, printed from its key and never typed: "{….delta|abs} points lower ({….luck|tag})" reads "10 points lower (shown)".

**What the campaign is decided on** is its pass rates, or the readings it named, and cost, speed or reliability where the question asks. There the luck covers every such comparison and every time it was read, and it is the figure the campaign's own call is made by: at 5% or less the gap is shown.

| Luck | Tag | What you write | What can rest on it |
|---|---|---|---|
| 5% or less | shown | The difference, flatly. | The call. |
| over 5%, to 10% | likely, not shown | The direction, and that it is not shown: "likely worse on arrival, not shown". | A call of low confidence, or a next step. |
| over 10% | could be chance | "No clear difference", naming no direction. | Nothing. |

**Everything else is a lead,** and its tag says so: "10 points lower (a lead)". Its luck is its own, and among many comparisons a few look unlikely by luck alone. Give a lead by its numbers and call it one, never shown or likely. The call does not rest on one, cost aside: a cost gap luck can't explain may settle a call whose quality shows no clear difference.

- **Which leads earn the reader's time.** One whose luck times the number of comparisons read on that arm (`contrasts_list`'s total under `arm_filter`) stays under 10%, as a luck that prints "under 0.1%" does with up to a hundred comparisons; or one that leans the same way on every aspect it was read on, three or more. Page one can hold such a lead where it bears on the call. Any other goes in `omitted`, or in `next` as worth a rerun.
- **Say what the evidence leans toward, and how strongly.** Hiding a gap that is likely but not shown misleads as much as promoting one that could be chance: it is never dropped and never written as a fact. A finding that spans several comparisons is as strong as the weakest of them.
- **High luck is never "the same".** "No clear difference" says this run can't show one, not that there is none. "The same", "level", "tied", "as good as", "matches" and "no worse" need a reading or contrast that says *equivalent*; without one, write "no clear difference".
- **"Safe to switch" is another claim.** A gate, floor or margin is cleared, missed or unsettled on its own stricter test, whatever the luck. A candidate can be shown worse and still be inside the margin.
- **A row may wait.** Where the table says why it was not judged (lost trials, an unfinished run, a plan of looks used up), claim no direction, and say what would settle it.
- **The control against itself.** Where it ran twice, page one prints how far its two runs differed. A candidate's gap about that size is said that way where it bears on the call.
- **No control.** Read each version against the one arm: the best of several is partly the luckiest, so that a version came out on top is never the finding. Code says on page one, once, that no version was named the control and that the versions are compared two at a time. Say what a rerun would settle.
- **On a few cases** no gap can be shown, however the cases fall, and the page says so in place of a verdict. Seeing nothing there is no evidence either way: never write it as "no difference".
- **No luck figure** (a lead whose arms were not paired case by case, two candidates compared with each other): the interval is the evidence. One that excludes zero is stated as a range clear of zero, still a lead; one that reaches zero is stated once, as its range ("anywhere from 3 points lower to 8 higher"), with no tag.

## Intervals

- An interval is over **cases, not attempts**. Repeats of one case are not independent draws, and the tools' intervals already account for that.
- **Keep three kinds apart, since each answers its own question.** What one arm did by itself has a 95% interval. A change has its **likely range**, adjusted for every comparison the campaign is decided on (a lead's is read alone). A margin is read on a range of its own. Code heads each by its name and gives the level of each range in Method, so your sentences and captions need no level.
- **A change's likely range agrees with its luck:** it excludes zero exactly when the luck is 5% or less. A chart that draws a margin shows the margin's range instead, which can reach zero beside a gap that is shown; its caption says so. A sentence above the appendix gives a range only where the size is what the reader acts on, in plain words ("between 4 and 9 points").
- **Overlapping intervals don't prove two options alike,** and an *unclear* reading is unresolved, never "no change".
- **A line found from the data is a band when it has an interval.** A flip point or a price step whose ends come from an interval (`decision_sensitivity`'s flips, a `price.*` step's low and high) is stated as its band, never as one sharp value. Inside the band this run doesn't settle the call.

## Caveats on the evidence a claim rests on

`contrasts_list` names each contrast's confounds by caveat id, and `caveats_list` says what each touches. Read the ones on the deciding evidence before the claim is final, and land each once (`principles.md`).

- **Say which way it would move the claim** where the figures show it, in a clause; a direction that favours the call is part of why the call holds.
- **Don't call a finding immune** to a caveat attached to its own evidence. A setting that differed between arms changes what cost and latency measure too.
- **State the deciding measure's coverage** where trials are missing: `cost.unreported.<arm>.missing` counts the trials whose cost is not counted. Say that, never that they "reported no cost": a trial's cost is withheld when part of its work was seeded or replayed and never paid for (a substituted delivery), as well as when none was reported. `free` is the least the arm's cost could be had each cost nothing, `at_p95` a what-if at its own 95th percentile. If the order holds either way, one clause in Method says so; if it doesn't, the measure does not settle the call.

## Margins and flip margins

A margin says how much worse a candidate may be and still be acceptable. For a change with interval [lo, hi] against margin M: `hi < 0` is worse, `lo > 0` is better, and it is within the margin when `-lo < M`. The **flip margin** is `-lo`, where the verdict changes (`flip_margin.<candidate>`; `decision_sensitivity` returns where the call flips).

- **Size before the margin verdict.** "Within the margin" is true of a candidate shown worse by an amount the margin happens to allow. Say how much worse first.
- A margin more than about twice the worst observed drop could not fail: say it is uninformative.
- A margin set after the results is checked, not open, when the call holds across every margin (`decision_sensitivity`, `parameter='margin:<aspect>'`).
- **An aspect left unsettled past its declared margin is an open caveat,** asked or not: a loss the margin forbids is still possible.

## Gates and borderline results

A point estimate on the right side of a gate whose interval crosses the line is borderline. It passes for the call, and Watch names it with what would decide it. Two kinds of "not settled":

- **The interval crosses the line:** more cases can settle it. `settle_cases` sizes the run and says how often a run of today's size reads the other way. Its sizes against a line are one-sided; say whether a size counts cases or trials.
- **The interval is clear of the line on the wrong side:** more cases won't help. The candidate has to change.

**Size a run to settle, not to toss a coin.** The plain size (`cases_needed`) settles the question half the time if today's estimate is the truth; the `_80` size four times in five. A next step uses the `_80` size, or says its run comes out decided about one time in two. A size is for the test that will read the rerun, counted over every comparison the campaign is decided on.

**Price a run.** A next step that asks for a run states today's cases, the cases it needs and about what it costs (`cases`, `cases_needed_80`, `cost_needed_80` on the same `settle.` row), and says so plainly when the run costs more than its answer is worth.

**Name every thin leg.** When the call, or a combination the page suggests, rests on several borderline readings, Watch names each with how often it reads the wrong way, and a rerun sizes every leg.

State every band a sweep returns; a band you did not sweep is unknown, not "the call holds". Read each line one way, on the point estimate or on the whole interval, everywhere it appears. Size a rival's thin miss the way you size the pick's thin clearance. The one option of many that clears a line is partly the luckiest of many: say so in Watch.

## What Method says of the tests

What the campaign is decided on is corrected together. A lead (`measure_breakdown`'s slices too) is not. Method says so once.

A contrast tests cases, not trials: each case's repeats are averaged first. Method states the basis once from `contrast.<arm>.<measure>.n_cases` and `.paired`.

Average effects over a crossed grid (what a retry buys) mean something only when the factors don't interact. Check the grid first. An interaction is a finding in itself.

## Unknown is not a fail

A gate read in each task, on a figure the snapshot holds only overall, has no figure in those places. The tools call such an option **undecided**, never failed. Say what is unknown and what measuring it would settle. A labelled implied fact (an overall figure past its line implies a place past it) is an inference you may state as one.

Bars warn by default. Where the question makes a bar the condition, read it as a gate with `bars_as: "gates"` and say in Method that you did.

## Samples, small strata and zeros

- **Kept examples are a sample.** `examples_list` says how many it kept of how many failed (`kept_from`). A sentence about all of a slice's failures needs that count.
- A stratum under about ten cases is noise: full table only, even when its delta is the largest.
- **A stratum that carries none of the traffic is a test, not traffic.** Where its rate decides something, say so there.
- **Zero of n is not zero.** With no events in n cases the 95% upper bound is roughly 3/n.
- A zero can mean *not measured*: a cost of zero or a rate with no trials is missing data. Check `n`.

## Depth, repeats and pass^k

Depth is how many times each arm ran each case. **pass^k**, the chance that all k repeats pass, compares arms only at their common depth.

What a pass is, each aspect's row in `campaign_overview` states (`pass_rule`, `checks`, `outside`, `guardrails`, `no_criterion`). Read it to know what a rate counts. A check in `outside` was graded and fails no trial, because the campaign said what a pass is made of: read it as a result of its own, never as why a trial failed. Code prints it for every aspect at the head of Method, so write no `method` term for it. A claim that turns on one part of the rule names that part, as the row states it and never from memory.

## Judges and calibration

A judged figure is only as good as the judge. Read each judged dimension's `judge` figures in the overview (`judged.<dimension>.tier`, `.calibration`, `.calibration_ratings`, `.agreement`).

- An **uncalibrated** judge is a caveat on every judged finding: we have no record of a person checking its scoring. It bears on the call only where the deciding finding is judged.
- **Relative** comparisons on one judge are sturdier than **absolute** claims: "lower than the control on the same cases" survives a biased judge better than "holds character 85% of the time".
- Where labels come from humans, human agreement is the ceiling: errors where annotators also disagree are partly label noise.
- No tool sizes the human ratings that would calibrate a judge: log a `capability_gap` and say it in words.

## Derived figures

Cost uplift against the control, a stratum's share of the loss, a source's share of a cost gap and price per point are arithmetic on point estimates. They describe; don't test them or give them an interval's authority.

One interval is derived: an overall figure that is the plain mean of its target-matrix cells (`overall_interval.<measure>.<arm>.*`). Cite its `basis` once and call it derived.
