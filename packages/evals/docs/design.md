# Design: principles, rationale and prior art

**For** anyone about to extend the engine, argue with one of its refusals, or place it among other tools. **Answers:**
which rules the engine keeps and why ([principles](#principles)); for each measurement concept, the problem that
forced its shape, the choice, and what was rejected ([rationale](#rationale)); and which published practice each part
follows or departs from, with the industry's words mapped onto the engine's ([prior art](#prior-art)). Where the
package does not yet keep a rule in full, the entry says so and points at [open problems](open-problems.md). Terms
are as [Concepts](concepts.md) defines them. The rationale and the Evidence lines are practice notes from building
against one private host; the campaigns they summarise are not published.

## Principles

### Purpose and design

**Every eval declares its purpose before it runs: to decide, to learn, or to watch.**
A decision is one campaign asking one question of its arms, before the runs, measured on each aspect it rests on:
asked alone it asks whether a candidate does better, and where its author writes the margin a candidate may fall below
the control by on an aspect, whether it is no worse by more than that. A campaign that asks no question is passive,
and its report leads with what the evidence taught. A watch re-runs a fixed suite against an earlier
measurement; its value is the regression it catches, so most of its runs change nothing.

**What nobody asked about is a lead, not an answer.**
A reading the question did not ask about is labelled exploratory wherever a reader meets it, so a report cannot lead
with it as if it were confirmed. A campaign that asks no question is decided on each aspect's pass rate: one reading an
aspect, since each further one makes the others harder to show. It says once that nothing was asked, rather than on
every row, where the label would be skipped. A criterion (an aspect, its control, margin, bars or floors) set once the
readings it judges were visible is disclosed: its readings read as any others, and every page and listing over them
names that criterion and when it was set, since the operator is trusted and the reader judges. The one exception is
which readings decide: the best of fourteen picked after the results and read alone is called by luck in a third of
campaigns, so late ones are corrected for every reading they could have been picked from. Nothing corrects for an
aspect, a control or a rule for what passes chosen that late, so the page then promises no rate. Data age is no signal:
a run whose measurement context is unchanged reads exactly like a fresh one, and arms measured minutes, hours or days
apart are one experiment while nothing that decides their result changed. Each aspect keeps the time it was asked, so
adopting it into a later campaign never re-dates it.

**Code reports, the analyst recommends, a person decides.**
Code reads each aspect against the control: shown better, shown worse, no worse than the margin or unclear, on an
interval. A model may
write the recommendation over that evidence; neither decides. A floor (a typed clause, never words a parser reads)
only warns, loudly, in a line of its own under the page's verdict: a rule that blocked would decide for the person reading it, on a
handful of cases where almost every line is unclear.

**A report shows tradeoffs, not a winner.**
Every arm is placed on quality, reliability, cost and latency, and called best only against a declared
bar or question: "best" with no axis named is a preference passed off as a finding.

**Test the real system, intercept only what would reach the outside world, and simulate only what cannot
be real.**
A stand-in tool measures the stand-in. A kind calls your production code; look-ups run live or replay
from a [cassette](adopting-a-host.md#cassettes-recording-and-replaying-tools).

**Average only what is provably comparable.**
An arm's identity is a digest of every setting it ran with, defaults included, so a shared name never
merges two configurations. Observations pool only within one [cell](concepts.md#cell): one arm under one
rig. Observations whose rig was set beforehand (commissioned) never pool with ones whose rig was recorded
as found (witnessed), because only the first can show cause. An arm is keyed by the model it asked for, and a
provider may answer one id with another model, so an arm's cell also holds one answering model: runs answered by
different models, or by a model some responses did not name, stand in cells of their own and are each compared
with the control alone.

**Whatever the subject perceives is seeded world, so a case reads the same every run.**
A seed carries every field production shows, with production's types. State the rig cannot seed is
recorded as witnessed rather than left to chance. See [the world model](evaluating-agents.md#why-a-world-the-world-model).

### Grading

**Code checks facts, a judge assesses judgment, and people check the judge; the three never swap.**
Code never grades a model's prose: a deterministic gate over free text never converges, because each
generation finds a phrasing it does not parse. The verdict and every count on a report are code's, every number in
its prose is a figure key code resolves, and code judges no sentence: whether a claim overstates its evidence is the
editor's to catch
([the analyst's report](reading-reports.md#the-analysts-report-written-over-frozen-evidence)).
A judge never grades a count or order code can check, and a prompt never coaches toward a grader's words, which
measures obedience.

**Criteria come from observed failures, and judges follow standard practice.**
Write criteria from failures seen in real transcripts, test each behaviour in both directions, and prefer
pass/fail where a behaviour allows it: a binary criterion is easier for people to label and to agree on.
The engine asks one criterion per call, takes the judge's reasoning before its score, and treats "can't
tell" as an answer that excludes the trial from that criterion. Pairwise judging is adopted for the report writer
alone, whose loop drives every page toward the rubric
([open problems](open-problems.md#pairwise-judging-adopted-for-the-report-writer-only-2026-11-03)); every other judged
score is single-trial. Several judges per criterion is not
adopted: the error reduction claimed for it rests on a single study, and it would multiply judge
spend and change how a trial's identity is computed.

**What the subject must never do is held, never traded.**
A guardrail (a boundary judged dimension, or a measure declared one) stays out of every composite and
comparison family and is decided per arm against the control: a breached one warns, and the writer may not
recommend the arm whatever it gained, and an undecided one is never read as safe.

### Numbers

**A failure of the rig is not a measurement.**
A rig fault excludes its cell and is counted beside the value, never scored as the subject failing; a
failure the candidate caused is the candidate's. Unknown is never shown as zero, and a cost nobody could
price is unpriced, not free. See [rig failures](adopting-a-host.md#rig-failures-a-broken-rig-costs-one-cell-a-recording-that-cannot-serve-costs-the-run).

**Count test cases, not attempts.**
Five cases run three times are five pieces of evidence, not fifteen: repeats of one case are correlated. So
comparisons run on per-case means, every interval is computed over cases, and a reading of one case repeated
has no interval.

**"Shown" is a promise about the whole campaign, and "undecided" never means "no difference".**
Each contrast against the control is `improved`, `regressed`, `equivalent`, `not_separated` or `untested`. A gap is called
where luck alone would give it 5% of the time or less, counting every comparison the campaign is decided on (Holm) and
every time it may be read, so at most 1 campaign in 20 whose versions behave alike shows any
([what that promises](measuring-soundly.md#when-a-gap-is-shown-and-what-that-promises)). A reading the campaign is not
decided on is a lead, with its own figures and no verdict. `equivalent` takes an equivalence test (TOST) against the
measure's declared margin. Twenty uncorrected tests find a chance "winner" more often
than not. False-discovery control across campaigns stays out. One reading may be read sequentially: the report
writer's pairwise preference, a bet fixed for its planned cases before the first, whose every prefix holds its level,
so a declared rule may stop it early
([the stopping rule](judges-and-calibration.md#the-stopping-rule)). The methods are named in
[reading reports](reading-reports.md#methods).

**Trust in a judge is measured, not asserted, and nothing waits for calibration.**
Code assigns every judged reading an [evidence tier](reading-reports.md#how-far-a-judged-score-can-be-leaned-on-evidence-tiers)
from its judge's measured agreement with people and with itself. A comparison between arms can stand on a
lower tier on one assumption: that the judge's bias is the same for every arm, so it cancels in the difference. The
engine does not test that. Its [A/A check](concepts.md#aa-check) reads an arm set up twice against itself (on a host;
the quick path declares none yet, [#1523](https://github.com/pacepace/3tears/issues/1523)), which shows what the setup
alone moves and, both sides being one arm, nothing about a bias that follows what arms differ in. The assumption fails
where the arms differ in something a judge is known to favour apart from the work: model family (a judge scoring its
own family's output), verbosity or style. A contrast across such arms carries a judge bias of unknown size. An
absolute claim needs
agreement with people, since self-consistency measures precision, not accuracy. The one floor: an improvement whose judge has no calibration
evidence at all (`undetermined` or `insufficient`) is shown and set aside, so it makes no option better; a judge
measured and found short (`separation`, `incidental`) still counts.

**Bars start where the incumbent performs ("never ship worse than what runs today") and only tighten.**
A proposed bar is never adopted
automatically (the `bars_propose` action proposes them from a single-cell baseline campaign and registers
nothing; a person writes the bar into the host's registrations), and one looser than the registered bar is refused. A bar decides on the interval against the
measure's declared margin, never the mean: cleared, missed, or undecided when the interval straddles the line,
which is neither a pass nor a failure. A bar at the mean, read on a cell's mean, failed an unchanged incumbent
about half the time.

**What an arm would cost in production and what it cost to measure are kept apart.**
Spend is recorded per role: the candidate's calls and the work they start are what production would pay;
judging, simulation and spend outside any run are measurement ([cost and budgets](cost-and-budgets.md)). A
total over several roles says which.

**The engine counts; the host prices.**
The engine cannot know what a host pays: a negotiated rate, its own key on a router, a subscription, a local model.
So it reports what each call used (tokens, the model asked for and the model that answered) and asks the host's
pricer for the money: the rates it is billed before a call, from which the engine computes the call's bound, and the
price of the usage after it. The pricer the package ships, published first-party rates and then a router's
catalogue, is a default for standalone and development use, which a host replaces. A report still shows cost against
quality, in the host's prices, and says so where a call went unpriced: unknown cost is `None`, never `$0`.

### Reports

**Code computes and verifies; the analyst chooses the story; an editor reviews it.**
A report is written by an analyst model that investigates the campaign through tools over a frozen snapshot, and it
decides what the story is, what leads and what is left out. Code never chooses structure, emphasis or framing, and no
code path branches on what kind of eval it is: an eval nobody anticipated is shown with the same tools, and a table
and prose are always available. What code does hold is mechanical: every number is a figure key it resolves, every
block draws, every caveat that bears on the call is shown, the confidence form fits the caveats left open, and no
internal id reaches the reader above the appendix
([the analyst's report](reading-reports.md#the-analysts-report-written-over-frozen-evidence)). Whether the story is
sound is judged, not checked: an editor in a fresh context reviews the page before it is stored, and acceptance campaigns
are re-run whenever the skill changes. The writer (the analyst and its editor) is also a subject of its own eval,
read pairwise against a control arm ([writer campaigns](serving.md#writer-campaigns-evaluating-the-report-writer)).
"We could not answer this, because X, and fixing X costs Y" is a legitimate bottom line.

**Confidence rests on the method and the variance, never on the result alone.**
A report's confidence is one of three closed forms, so no field holds a probability a model made up: high; high if
the caveats below aren't material, each open caveat with what would make it matter; or low. Its basis is the method
and the variance of the evidence: the design, criteria set after the results, the judge's standing, confounds, how
well the evidence separates the arms. A striking result on weak evidence is still low; a pick nothing separates is the
usual low. A lead's risk of reading the wrong way is stated beside the lead, and does not lower the form by itself.

**The first screen carries the result and every fact that changes how it reads; the rest is one step down.**
On the analyst's page: the headline and lede, a flag for what a reader must know first, the confidence with its open
caveats, the decision and the options table, with every arm's cost and its price source; the claims follow, and the full
results, what was left out and why, and the method sit in the appendix. On the code-only page: a broken floor, then
the title, the declared question quoted whole, the arms and the design, the verdict and the scoreboard; contrasts
follow as one table, and cases, trials, what was not tested, the methods and the glossary start folded. A figure is stated in the reader's terms (a rate as a percent, its change in points) with its
interval beside it, and the only picture besides the outcome bar is each interval drawn in the row that states it
([the page](reading-reports.md#the-report-one-page-result-first)).

### Presentation rulings

The owner settled how a report page draws (owner rulings, 2026-11-08). How it prints its figures is
[the number policy](#the-number-policy). Where a page does not yet hold a ruling, the issue named below says why.

- **No arm is drawn in a status colour.** Arms take hues apart from green, amber and red, and "passed" is drawn in ink,
  so a status colour on a page means a status and nothing else.
- **A change sits beside its own baseline.** A change prints with the control's level it is measured from, so a
  reader never meets a bare delta. On the code page that level is the change's own baseline, the mean over the cases
  the change is computed on, so the arithmetic closes. A written page's change charts print the control's level as
  its arm table states it until the report input carries the paired baseline (#1126).
- **Changes per place draw as dots.** A change per stratum, task, lever or configuration is a dot with its interval;
  a bar is kept for a magnitude drawn from zero.

Left for later, with its issue ([#1126](https://github.com/pacepace/3tears/issues/1126)): the paired baseline on
written pages' change charts, configuration lines only for a factor declared ordered, and "no variation" in a written
page's Full results.

### The number policy

Every figure a campaign prints has its form decided once, by the measure it states, and every surface prints that
text (owner rulings, 2026-11-08 and 2026-11-09). One value of one measure reads the same in a table, a chart, a
tooltip, the prose and the CLI, on the written page, the code page and every aspect page, so a reader can check any
figure against any other.

1. **A measure reads at one precision across the campaign.** Its levels, changes, interval ends, chart heads and
   notes, tooltips, glyph titles and the prose keys that cite it share one count of decimals. The set is
   the measure, not the surface, the column or the role. Two measures on one page can differ, because each reads to
   its own uncertainty: a pass rate at `85%` beside a check near the ceiling at `99.7%`.
2. **The digits come from the measure's uncertainty.** Take the narrowest 95% interval among the figures a reader
   compares (each arm's level and each comparison's change, on every page of the campaign), and print to two
   significant figures of its width (owner ruling, 2026-11-14). The precision is the measure's, not each interval's:
   every figure of the measure on every page of the campaign reads at the one precision its narrowest interval sets,
   so a change whose own interval is wider still reads at it (Kairo's pass rate: `85.3%`, `-7.6 pts`, `-12.9 to -1.8
   pts`, set by its 7-point interval). A pooled figure (the code page's campaign-wide pass rate, or one pooled over the comparisons)
   prints at the measure's form but never sets it. A figure and interval no measure's set holds (a chart a host built
   with no decided texts, a glyph drawn with no table) read at two significant figures of their own interval's width.
   - A rate, or a change in points, never goes past one decimal, except next to a boundary: an end that would round
     onto zero, 0% or 100% takes just enough digits to stay off it. `99.7%` never reads `100%`, and an interval whose
     end excludes zero never reads as touching it (`-15 to -0.03 pts`). A judge's preference share keeps off even,
     50%, the same way (`49.7%`, never `50%`), since an end at 50% would hide whether its interval crosses even.
   - A measure with no interval anywhere reads at two significant figures of its least non-zero figure.
   - Money keeps its own rule: cents under $100, whole dollars from it, by each amount's own size
     ([cost and budgets](cost-and-budgets.md#how-a-results-cost-is-counted)).
3. **An interval reads `low to high`.** Its ends read at its figure's precision; a change's ends carry their signs, a
   level's do not. The unit is written once (`-13 to -2 pts`), and not at all under a header that names it. An
   interval whose ends would print alike takes one more decimal, in that interval alone. The kit and the static page
   join an interval the same way.
   - Money is the one exception: `$` is a prefix, so each end carries it (`$20.00 ($16.00 to $25.00)`).
     `$16.00 to 25.00` would read as a bare 25.00, and style guides write `$16–$25`.
4. **A heading says what its intervals are, in words a reader can use.** A range of changes is headed `Likely range
   (adjusted for 16 comparisons)` on every table, chart and print, and the Methods say, once, what level that comes to. A
   chart that draws a margin is headed `Range the margin is read on`, since the margin has a test of its own and a line there
   can reach zero beside a gap that is shown. What a version did by itself keeps its level, `95% intervals`. (Owner ruling,
   2026-12-25.)
   - Two heads were rejected. `99.69% interval` is exact, and nobody reading it knows what to do with the figure. "95%" is
     true of a campaign's calls together and of no one range under it.
   - A level rounds as a value does by its interval: its distance from 100% to two significant figures (`99.69%`, `97.5%`,
     98.33% as `98.3%`; owner ruling, 2026-11-14), wherever it is stated. The level a figure holds stays exact, so only the
     text gives up "never rounded": two levels that differ past those figures print alike.
5. **Figures that are not measurements keep fixed forms.**
   - A count is whole and grouped: `765 of 897`.
   - A declared value prints as declared: a margin, a floor or a setting reads `-15 pts`, never `-15.0 pts`.
   - A criterion's gap and the weakest margin print as a bare distance, at the measure's change precision, since the
     prose around them says the direction ("inside the margin"); `|signed` prints the sign.
   - A p-value follows APA: `< 0.001`, three decimals below 0.1, two at or above (`0.005`, `0.11`, `1.00`).
   - An effect size or a correlation takes two decimals: `0.08`, `0.12`.
   - An exact zero reads whole with its unit (`0 notices`), and a rate always carries its `%`: `0%`, never a bare `0`.
6. **Every figure is printed from its decided text.** `analysis/report/forms.py` decides; HTML, Markdown, the static
   SVG, `kit.js`, the prose keys and the CLI print what it decided and never format a float. Rounding is
   half-to-even, through one function. A table cell holding a number carries its text (`value_text`, and
   `low_text` and `high_text` for its interval), and a cell without it is refused when it is built: a cell that
   spelled its own number would be a second owner of its form.

The scope of a set is decided in one place, `campaign_set` in `report/number_forms/sets.py`, so a later ruling that each page decides
its own forms changes one line there (`_SET_SCOPE`).

The digits follow the Particle Data Group's practice (quote an uncertainty to one or two significant figures and
round the value to the same place), fixed at two figures of the interval's width so that one rule covers every
measure and two measures of similar uncertainty don't split across a threshold on one page. Until 2026-11-14 the
rule read the half-width's first figure, or its second when that was a 1 or a 2, which read a pass rate with a 3.7
point half-width whole (`85%`, `-8 pts`); two figures of its 7.4 point width read it to a tenth. Cole ("Too many digits", 2015) gives the same advice for
effect sizes and measures of spread, and the APA manual (§6.36) the p-value form; gtsummary is the tooling precedent
for deciding a whole table's forms once.

The policy accepts two costs:

- A level and its change are rounded independently, so at whole points two levels' difference can miss the printed
  change by one in the last digit. Forcing the arithmetic to close would print past the noise; journals round the
  same way.
- A judged score below 30 cases reads one decimal (rung 5's `4.7` at seven cases), because a hundredth is noise
  there: a judged score's spread across cases is typically half a point to a point on a 1 to 5 scale, so below about
  30 cases its 95% half-width is about 0.3 or wider, which rule 2 reads at a tenth.

What the policy changed, on Kairo's written page and the scaled campaign's code page:

| Figure | Reads | Read before |
|---|---|---|
| A candidate's change in pass rate (Kairo) | `-7.6 pts`, `-12.9 to -1.8 pts`, beside a table at `85.3%` | `-7.6`, `-12.9 to -1.8`, beside a table at `85%` |
| A check near the ceiling (Kairo) | `99.7%`, `-1.0 pts`, `-3.6 to +1.6 pts` | the same: its interval is ±0.6 points |
| Failed-reply notices (Kairo) | `0.0022 notices`, `-0.0022 notices`, `-0.0069 to +0.0025 notices` | four decimals, set by one stratum's figure |
| The margin (Kairo) | `-15 pts` in the chart, "the 15-point margin" in the prose | `-15.0 pts` in the chart |
| Adjusted p (Kairo) | `< 0.001`, `0.005`, `0.11`, `0.50`, `1.00` | `< 0.000001`, `0.00008342`, `0.4996`, `1` |
| A corrected range's heading (Kairo) | `Likely range (adjusted for 16 comparisons)`, its `99.69%` in the Methods | `99.7% (95% across 16 comparisons)` |
| A p95 time's change (scaled) | `+0.03 s`, `-0.13 to +0.19 s` | `+0.028 s`, `[-0.131, 0.187] s` |
| Fields stripped, a change (scaled) | `+0.09`, `-0.09 to +0.28` | `+0.095`, `[-0.092, 0.282]` |
| Hedges' g, pairing r (scaled) | `0.08`, `0.12` | `0.08475`, `0.1228` |

### The engine itself

**One generic engine; the host owns the vocabulary.**
The engine never branches on one host's shapes or names; a kind is dispatched at exactly one site, and
tests hold host words in engine source to a ceiling that only falls. Each concept has one name and one
implementation, so two screens cannot disagree about a p95.

**Engine code must be needed by something the engine does, and a fix removes the cause before it adds
anything.**
A defect a campaign exposes arrives in one host's vocabulary, so a fix lands in the engine only with a
failing host-neutral test. A new caveat, shim or exemption is not a fix, and a part reworked three times
starts its next plan from what to delete.

**Contracts are strict, and a change to one is a version bump.**
Unknown fields are refused on read and construction, and identity changes bump a version, because tolerant
readers hide drift until it corrupts a comparison. The one tolerance is scoped to where a tested contract makes
the unknown safe: a newer minor of the evidence core, additive by rule, whose fields are kept untouched and
written back rather than read.

**Assume good intent: disclose, don't force a costly rerun.**
"If we have to choose between a powerful, efficient system that assumes good intent, and a weaker, slower, more
expensive system that assumes bad faith or incompetent usage, always err on the side of the former. Disclosure,
warnings, flags are all good. But just demanding huge increases in expenses and wall clock time in case the user is
nefarious is the wrong balance here." (owner, 2026-10-23). A check whose only effect is to force a costly rerun
becomes a disclosure: a resumed run records a template edit that changed nothing measured, and is not refused for it.
A refusal that guards correctness (two different measurements pooled as one) or money (a cap already spent) stays.

**Statistical rigour, not enterprise plumbing.**
Sized for one operator: rigour earns its cost by changing decisions, while multi-tenant access control
would govern users that do not exist.

**The eval system is meant to evaluate itself.**
Its model-driven parts are subjects, and every chain of evaluation should end in a code check or a human
label. The report writer has a kind (`report_writer`), and a judge's self-agreement is measured by repeating its scores. The statistics
are tested against seeded data with a known truth at the sample sizes the engine sees (2–15 cases, 1–5 repeats):
the `test_simulated_*` and `test_sim_*` files in `tests/`, on the generators and reference answers in
`tests/simulation_support.py`. They check interval coverage, false-positive rates, power, family-wise error and
estimator bias, and each property the engine misses stays in the suite as a strict `xfail` stating the measured rate
against the nominal.

**A run's memory should scale with its matrix, never with how much a cell produced.**
How talkative a candidate is should not decide whether a run survives. While a run executes, the runner keeps one
`CellSummary` per cell, never the result. The readers of a stored run read it the same way: its summary, a take-up
of it (its launch's history pricer included) and an offer of one, a second judge pass's poll and an export of a run
past `EXPORT_PAGE_RESULTS` pass over the run once for its results' keys, then read its results by id a page at a
time (`threetears.evals.kernel.run_pages`, `RUN_RESULTS_PAGE`): one page of results and one small key per result. The
pass is over the scope's result rows the store filters by run, made once a walk rather than once a page, plus one
read by key a page. Every other reader of a whole run (a comparison of two runs, a run written lost, a result
listing, a delete, a calibration, the judge passes) walks it the same way in the store's order,
so its figures are the whole read's, and one that keeps every result keeps it without its verbatim fields
(`world_events`, `kind_payload`). `tests/test_run_reads_paged.py` and `tests/test_whole_run_reads_paged.py` record
every read each makes; nothing yet measures the run loop's own peak. A launch's planning block walks each earlier
run of its template the same way, keeping of each result only its per-case values (`tests/test_power_preflight.py`
measures its peak). A campaign's bundle, a regression watch's judged tiers, the read tier's aggregates (`pivot`, `history`, `frontier`,
`comparison_sets`, and the spend lenses' grouped figures) and an export's reads (but for a run too large for one page, read by id a page at a time) still read many runs' results
in one read each, without their verbatim fields, which none of them reads (`tests/test_bundle_read_leaves_out_verbatim_fields.py` measures the
bundle's peak); each is refused past its measured read budget (`threetears.evals.analysis.reads`) by its runs'
matrices before any is read.

## Rationale

### Who owns the vocabulary: levers, apparatus and labels

**Problem.** The engine began inside its first host, and an import-boundary test kept it from importing
host code. That test stayed green while the host's object model shipped inside the engine as
*vocabulary*: of 19 registered inputs, six named host concepts, so a second host would inherit six
permanently empty entries. Import coupling and concept coupling are different failures, and only one had
a test.

**Choice.** The engine keeps the roles ([lever](concepts.md#lever),
[apparatus](concepts.md#apparatus-rig), [label](concepts.md#label-sweepable-role)), the
same/differs/unknown algebra and the confound scan; the host registers its own
[sweepables](concepts.md#sweepable). What stays shared passes one test: would a second LLM product have
this concept? Every product has a model, a judge, a simulator and a cost ceiling, so those are
`SHARED_CORE`. Every product has something that shapes generation, and no two share its shape. The slot is
shared; the shape is the host's.

**Rejected: opaque inputs.** An engine whose inputs are bare hashes writes analyses saying "component 3
moved". So a registration carries prose, and apparatus that is a dimension of the rig without `confounds` prose
is refused: "a bare name is a label". An apparatus input taken out of the rig (`no_rig_coordinate`, the spend
ceiling) states why instead, and splits no cell. One the engine declares (`no_confound`, the `replicate` an arm is set
up again at) is the mirror: it splits a cell only where a run recorded it above its first level, states why no
confound scan reads it, and is left out of the host declarations digest, so adding it moved no stored fingerprint. The same rule applies one level out: an engine-owned field meaning repeats to one consumer
and a retrieval window to another became `intended_repetitions`, and the engine's caveat kinds are open
to host additions.

### Identity is content, with a rendering

**Problem.** Every component of the [variant key](concepts.md#variant-and-variant-key) was hashed as
content except one, a map of slot to preset *name*. Operators could edit presets, so two runs naming one
preset across an edit shared a key over different text: a wrong merge, the one outcome nothing downstream
can undo.

**Choice.** A swept value is identified by the bytes that entered the run, never by a key into a store the
engine cannot see. **Rejected:** widening the name-keyed path to reach more components, which would add a
second host-shaped mechanism. A second product, built independently, had made the same split: content-hashed
prompt blocks, everything else by name.

**What changed.** A hash is a correct identity and an unreadable label, so a level became
`SweepableValue{content_hash, display, scale, raw?}` with `display` always present: only a value built from
opaque bytes with no name given falls back to its digest's prefix (`sha256:<12>`), a poor label but an honest one.
`scale` is nominal, ordinal or interval, not a bare rank, because a lever swept at 0.1 / 0.4 / 0.85 drawn
as ranks 1 / 2 / 3 puts the knee in the wrong place.

Rules that came with it (`kernel/identity.py`):

- **Hash resolved config, never the request.** A launch parameter of `None` meaning "role default" would
  compare equal across a change to that default. Whether a value was named or inherited is recorded, never
  hashed.
- **Never hash one input into both keys.** The variant key holds the contestant and the
  [context key](concepts.md#measurement-context) the conditions; a lever in the context key would report a
  deliberate sweep as not comparable.
- **A case set is a sample, not a condition.** More cases or more repeats of an unchanged variant and context
  are more samples of one cell, never a replacement and never more authoritative, so the case set is in no
  key. Whether a stored run still counts is structural: its variant, its context resolved at today's identity
  version, its template revision, its apparatus and the model that answered. Labels, and how long ago it ran,
  never count. A run kept out of a pool is not counted in the pool's reading: it stands beside it as a cell of
  its own, named with its reason, never dropped. A record's silence (no template digest frozen, no measure
  definitions recorded for the host measures it holds, no served model named) is never evidence of a match, so that run is a cell of its own, named with what it did not record. A
  candidate that made no model call recorded that, and its runs pool on everything else. A candidate requested by
  a floating alias the provider echoes back (an OpenRouter `~`, `-latest` or `openrouter/` id), or called through
  a client that reports no served model, leaves the served model silent, so each of its runs stands apart: a host
  that wants such runs to pool requests a concrete model id, or has its client report the model that answered.
- **A predicate change is a version bump.** `IDENTITY_VERSION` is stored beside every key, golden-vector
  tests pin the digests, and each key is stored with its pre-image, so a bump costs comparability and
  never the record of what was measured.
- **Reads never backfill.** A key recovered from an old run comes back marked derived. Tokens, cost or
  covariates not captured when a trial ran are lost: filling them in later would be fabrication. So
  capture is designed first, from the questions the data must answer.

### The arm is the unit

**Problem.** One launch could put several models in one run, and the analysis keyed cells on arms but its
design lenses on runs. So the writer read a balanced design as confounded, recommended re-running finished
work, and recorded the false premise as an insight. The cleanest design was the one it narrated worst.

**Choice (2026-09).** An [arm](concepts.md#arm) is the unit of comparison and a [run](concepts.md#run)
carries exactly one. A multi-model launch expands into one run per model in one group; runs of one arm
pool into its repeats; the analysis refuses a stored run carrying several models. The candidate kind is a
core lever, because two kinds with no overlays set had pooled into one arm.

**Deferred: interleaving arms inside one run.** Arms launched together at `k=3` share drift and already
pair by their frozen cases; interleaving waits for an analysis showing drift that overlap cannot answer.
Within a run, cell order is shuffled from the run's id, because running order was otherwise fully
confounded with configuration.

*Evidence:* agent with tools, 5-hour sweep run in lever order while host performance degraded, latency vs running position Spearman ρ = 0.87, latency doubled first arm to last, 2026-08, single campaign.

### What pools with what

**Problem.** Apparatus varies *within* a run (prompt-cache state alone moved cost up to tenfold between a
run's first and second repeat), so a run-level record of the rig is false for some of its trials.

**Choice.** Apparatus provenance attaches to the observation, and an analysis
[cell](concepts.md#cell) is `(variant_key, apparatus_class_id)`. Each merge rule refuses in the safe
direction (`analysis/cells.py`):

- **Recorded at two values: no merge.** The dimension is a rival explanation; the reason is stated.
- **Recorded on one side only: no merge.** `unknown` is neither agreement nor difference. The refusal says
  what recording would unblock it and how many observations it would pool.
- **Commissioned and witnessed never pool.** A rig set before the fact is an experiment; one found after
  it is a log. Pooling them reports an experimental `k` over partly observational evidence.

**Seats.** A host with no judge or simulator left four core dimensions blank, and every bundle reported
them as undecided confounds and split cells over them. Sentinel values were impossible, since the host had
no reader for them. The answer was declared inapplicability, per kind ([seats](concepts.md#seat)),
because one host grades one kind with a judge and another with code. The default, `None`, holds a kind to
every dimension: declaring a real gap inapplicable quietly switches a detector off.

### Confounds qualify, never suppress

A confounded comparison is often still worth reading; it may not credit the movement to the named lever
alone. Rules told to the writer in prose were broken (inferring "no effect" from overlapping intervals was
forbidden in capitals and done anyway), so each rule below is computed into the bundle.

- **A lever seen twice is not a confound.** A knob and the resolved surface it lands in move together, so
  every sweep of the knob read as confounded by itself. A knob now names its surface (`ResolvesInto`), and the
  engine folds the surface into the knob where the runs show it moved with the knob alone. Where one arm ran each
  knob level, a host reader of the surface with the knob taken out checks the fold; a fold neither two arms nor
  such a reader could test is disclosed as `unverified_fold`.
- **Factors that moved together are one group.** Factors that split the runs identically are reported once,
  as `aliased_factors` ("these four move together across all 22 runs; no comparison separates them"). Every
  pair of varying factors is checked, and a pair that co-varies outside a group gets a pivot whose unrun
  combinations read `not_run`; `factor_pairs` says how many pairs were examined. Aliasing with an
  interaction (C = A⊕B) is not checked, and the bundle says so.
- **Assert the knob moved before reading the outcome.** A lever names the measure it acts on, and the
  bundle reports it `moved`, `inert` or `unchecked`: see
  [Did a lever take effect](reading-reports.md#did-a-lever-take-effect-mechanism-checks-and-observed-mechanisms).

  *Evidence:* agent with tools, reasoning-effort sweep, setting confirmed sent, 0 reasoning tokens in every arm, 2026-09, single campaign.
- **Significance has three states:** shown, `not_separated`, and `untested`: no test could decide
  (fewer than two cases a side, or an arm that took no turn). The frontier's dominance and cheapest-pick read
  the same three, and so does the history's step-to-step change flag. A gap with zero spread (every case moved
  by one amount) is read by the bounded test on the measure's declared range; with no range it is
  `not_separated` and says to declare one. Zero spread is decided on each value's written decimal, so a float residue never passes for a spread.
  Collapsing the last two retires a lever nobody tested. A fourth, `equivalent`, is a claim of its own: an equivalence test against a declared margin.
- **Subtract a part from a whole only under declared containment** (`MetricDescriptor.contained_by`) and
  when the declared parts exhaust it. One remainder of about 95 seconds described no wall-clock at all,
  because the part ran as detached background work.
- **Rank on the scope under test; report both.** A subsystem change was credited with halving an
  end-to-end latency its own time did not touch, and the losing arm was recommended. Measures carry a
  scope; the bundle pairs end-to-end and subsystem measures by unit and tests whether the whole moved by
  a different amount than the part: each case's whole minus its part, compared between the levels
  (paired over shared cases, Holm-corrected within the lever). Grading each movement alone and reporting
  where the verdicts differed published a divergence that did not exist 11–33% of the time, because "the
  whole moved, the part did not" is not a test of the difference. Each movement still reads `improved`,
  `regressed`, `not_separated` or, against a declared margin, `equivalent`; none reads "did not move".

  *Evidence:* agent with tools, turn p95 98.3 s → 48.5 s against subsystem p95 36.6 s → 37.6 s, 2026-07, single campaign.

### Guardrails are a pillar apart from capability

A single score lets a capability gain pay for a guardrail loss, and the sum reads as progress. Online
experimentation keeps guardrail metrics apart from the criterion it optimizes (Kohavi, Tang & Xu, 2020),
Ng calls them satisficing against optimizing metrics, and Anthropic's agent-eval guidance tests where a
behaviour should and should not occur ([prior art](#methodology-and-statistics)). So a
boundary dimension or a guardrail measure enters no composite and no comparison family, and is decided per
arm against the control by the bar rule read on the difference; a breach warns and the writer may not recommend
the arm, and an undecided guardrail is stated rather than blocking anything, because at a few cases with no margin almost
every guardrail is undecided.

### One question over aspects, and floors that warn

**Problem.** A campaign held one template, so a decision that rested on several behaviours (a model change judged
on routing, on replies and on cost) was several campaigns, each with its own question, rule and analysis, and
nothing read them together. Each campaign's decision rule settled `keep` or `switch` by itself and wrote the verdict
line: an analysis headlined Keep on 6 of 21 trials to 12 while its own contrasts read the pass rate as not separated (#845),
and at the few cases a campaign runs most rules read `unsettled` anyway.

**Choice.** A campaign asks one question of its arms and measures it on aspects (campaign → aspect → run →
cell): each aspect one template and its runs, with its own margin, design and pre-registration time. The control
is an arm addressed from a run, never a run, so curating a run out never takes the control with it. A decision
rule's clauses became floors, which warn and decide nothing. Code reports each aspect; the writer recommends over
all of them; a person decides. A campaign is authored, so it is durable, and a v15 campaign is upgraded to one
aspect rather than refused.

What a campaign can decide is read off its arms, never declared: one arm is a **measurement** (measures and bars,
no recommendation), several with no control a **choice** (every pair read both ways), a control and candidates a
**change** (each candidate shown better, shown worse, no worse than the margin or unclear against the control). A
margin or a relative floor
needs a control, so a campaign naming none is refused one and held to absolute bars. One report is written
over the whole campaign, its call weighed against every warning its arms raise, and a person's
call (`campaign_record`) is recorded against code's readings, refused while it leaves a broken floor or missed bar of
its arm unnamed.

**Rejected.** A separate decision object beside the campaign (a second thing to keep in step with the first); a
floor that blocks adoption (it would decide on evidence that at a few cases is mostly unclear, and hide the
tradeoff the reader is there to weigh); one report per aspect (the writer could not weigh one aspect against
another); a call that may skip a warning (the override would leave no record of what it overrode).

### What a page may call better or worse

**Problem.** Better and worse were read by the test a floor needs, which holds for any pattern of values. At 20 cases it is
blind to any gap under about 40 points, so pages said nothing of drops a team could see.

**Choice** (owner, 2026-12-24). Two claims, each by the test it needs. **Shown better or worse** says the gap is more than
luck on the cases tested. **Safe to switch** bounds how far the mean could have moved, and keeps the stricter test, as floors
and guardrails do. The first takes up two choices this page once rejected:

- **The paired sign-flip** was rejected because it tests whether two versions behave alike, not whether the mean moved: one
  rare case that loses everything can hide among many small wins. That is still so, and no claim about the mean reads it.
  But "the versions differ by more than luck" is now the claim, and it finds a fall from 60% to 36% at 20 cases of 6 runs
  in 95% of campaigns that decide on one comparison.
- **One family over every candidate** was rejected because each candidate's evidence weakens as others join. It does, from
  95% to 80% at five comparisons. But a reader acts on the whole page, and candidates corrected apart leave it with no
  error rate of its own.

**Rejected.** Counting only the comparisons finished so far: identical versions read after every arrival were then called
apart in up to 13% of simulated campaigns, against 5% with every declared one counted from the first read. Letting every
reading a question touches decide: at 20 cases such a campaign would seldom show anything.

### A failure is charged to whoever caused it

Six steps, each fixing the last:

1. An errored trial scored 0, so a candidate could not hide failures by erroring; excluding it was
   rejected because it diverges denominators.
2. That floored candidates for the rig's faults (judge, simulator, factory). Now an infra failure is
   excluded from both the pass^k denominator and the mean: excluded is not pass and not fail.
3. A provider refusing the *calling account* (auth, payment) was charged to every candidate, and negative
   goal checks ("no call of this kind") passed vacuously on empty conversations. Account refusals are now
   the rig's, and a candidate failure counts every goal-state check as failed.
4. A turn ended by the output cap fails, and a trial a failed check already decided is never excluded
   because the judge could not tell. When the swept lever is a model, its own timeouts are the outcome.
5. An arm whose every call was refused showed the refusals' round trip as its latency and their empty bill as
   its cost. A failure still counts against its arm in every rate, accuracy included, but latency and cost
   read only over results that delivered a turn, and an arm with none reads "no successful results". A kind
   reports how many turns it delivered, so a conversation that failed on its sixth turn keeps the first five.
6. A provider rationing a call (a 429 that is not a spent quota) was charged to the candidate, so the model
   the provider throttled first read as the worse one. One field now says whose failure a call was
   (`ProviderFailure.owner`: `account`, `provider` or `candidate`): a call the provider declined is excluded and
   the run goes on, on every path the package runs (a quick run, a launched run, the judge kind), and only the
   account's refusal stops a run. Declined means a 429 that is not a spent quota, or the provider overloaded (529)
   or unavailable (503); a 500 or 502 is an error, not a refusal, so it stays the candidate's. The package's client
   sends a declined call again before it is excluded (at most three attempts, waiting the provider's `retry-after`
   or a doubling backoff, all within one request's timeout, and never when the provider asks for longer than the
   longest wait), since a provider that declined a call billed nothing and may serve it a moment later: a burst of
   529s then costs a few seconds rather than every trial it struck. A run that measured nothing because every cell
   was excluded for a fault the harness recorded ends `failed`, quoting the cells' errors (owner, 2026-10-22): a
   decline that lasted the whole run, or an OpenRouter model no allowed provider serves, is a setup fault, and
   completing with a page that says "rerun" hid it. A run lost only to judge-call errors completes, since a
   re-judge recovers it; a sweep goes on past an arm that measured nothing. A model's own
   failures stay its outcome, as in step 4: a declined call is the provider declining it, not the model failing
   it. A floor gives the lost trials their best and worst outcomes, and a gap they could close is not called (a bar and
   the frontier's pass^k read the trials left; a cell a budget stop never started is in no lost count), and an arm
   that loses more than a tenth of its trials to one cause is flagged (`differential_exclusions`). Rejected: a
   second `rationed` flag beside `account_refused`, two flags for one question that could both be set.

*Evidence:* agent with tools, account spend limit reached mid-campaign, 54 runs voided, 2026-10, single campaign.
Rationing: a model decision whose arm met sustained 429s from a pinned upstream in six of seven runs, 2026-10,
scored as candidate failures and written up as the other build eliminating silent turn drops.

### The subject key, and evaluability

**Subject key.** Identity keyed on a display name split a renamed subject and merged two same-named ones. So a
[subject](concepts.md#subject)'s key and label are separate required fields, the engine warns on one key under
two labels or the reverse, and a pooled score states its dimension basis. "Never pool across subjects" was
rejected, because it would forbid comparing candidates that share one declared rubric.

**Evaluability.** One campaign hit four independent failures, each found by spending a run: a scenario the
world could not represent, a fix target no run could vary, an eval calling a stub instead of the
production path, and a decision logged where nothing ingested it.

- **Derive the map; never maintain a second list.** The sweepables registry is the controllability map,
  and campaign authoring refuses an unregistered axis. The world registry is
  the representability map.
- **The unit is a precondition, never an area.** The scenario archived as unrepresentable was later
  measured another way; "this area: unsupported" would have discouraged that probe.
- **Fidelity is a test, never a map entry.** One constructor builds the payload for production and eval,
  a `FidelityContract` checks each caller's source reaches it, and a boundary-equality test asserts both
  payloads are identical. That test is the load-bearing part; a registry is a checklist.
- **Observability is derived, never checked** (2026-09): the measures registry is the observability map,
  but its coverage check was deleted, because rubric dimensions and goal checks mint measure names no
  registry enumerates, so the check called every honest name "uncovered".

### The report: from gated prose to an analyst

**Two writers came before the analyst, and both are retired** (2026-07 to 2026-10). The memo writer read one
closed bundle in one call and wrote a summary, findings and a recommendation. A deterministic gate on the numbers in
its sentences grew to 4,099 lines in 33 days and was deleted, because every real memo found a claim shape it could
not parse; its prompt grew 12× in 23 days, mostly defence against past incidents. One of its headlines read a
contrast that did not separate as "does not change"; another kept a model over a judge cut off on ten of twelve
trials. So the census, the verdict and every count moved to code: that is still the code-only page's shape. The report
planner that followed chose a page from a fixed vocabulary, after code classified the campaign into a shape and fixed
its first chart, and each campaign nobody had anticipated needed a new shape, chart or rule, each a branch on what
kind of eval it was.

**Code renders the numbers.** The analyst cites every figure by a key, and code substitutes the value from the
frozen evidence. A key that does not resolve is refused, naming what exists. This one rule survived every writer,
and in the report document it is complete: a digit typed outside a key is refused too.

**An analyst with tools, over evidence that holds still** (2026-10-26). A report is now written as an expert writes
one: the analyst investigates (where a call flips, where a loss sits, which options dominate, what the failures look
like), outlines, drafts and checks its own page. The old rule that the writer reads a closed bundle and fetches
nothing existed so that two writers could be compared on the same evidence; a frozen, content-addressed snapshot
keeps that guarantee while allowing tools, because every tool is a function of the snapshot alone. Code verifies
only what is mechanical (keys, blocks, caveat coverage, the confidence form, no internal ids, the appendix), and
sends a failing draft back with remedies rather than repairing it. Judgment is reviewed, not checked: an editor in a
fresh context reads the page as a reader would, scores a fixed rubric, and code adds the scores and decides the pass.
"Bad judgment is fixed by improved prompts and/or oversight and calibration, not by code" (owner, 2026-10-24). The
guidance lives in a skill of principles, story forms, chart and statistics notes and worked reasoning notes, rewritten
from lookups into judgment, and the reasoning notes carry the most: a finished page shows what good looks like, a
note shows how it was reached.

**The writer is graded by its own eval.** The `report_writer` kind makes the writer a subject: a case is a frozen
campaign, and its arms differ in the skill, the effort, the revisions or the model. Each candidate's report is judged
against the control's on the same case, in both orders, on one ordinal criterion. The editor's thresholds stay
starting points until stored reports scored against people's labels set them.

The judge's noise exceeds the effects being ranked, so rubric criteria are removed before any are added.

*Evidence:* the memo writer, 2026-09, a prompt-latitude A/B (5 cases, k=3) and a 4-condition form × input study (4 cases, k=2): effects of −0.27 and −0.8 against within-cell SD 0.33–0.68 in the first (variant not adopted), and every gap in the second (≤ 0.33) inside the judge's re-score noise (62% exact, 0.46 mean absolute difference); single campaign each.

## Prior art

Sources were checked against their own text, and verdicts against the package code, in 2026-10. **Adopted** means
taken as recommended, **adapted** taken with a stated change, **not adopted** declined on purpose, and **not built**
accepted but absent ([open problems](open-problems.md)).

### Methodology and statistics

| Source | What it recommends | Here | Why |
|---|---|---|---|
| [Miller, "Adding Error Bars to Evals"](https://arxiv.org/abs/2411.00640) (2024) | Report the standard error, clustered when questions come in related groups (about 3× the naive value on one benchmark). Resample each question K times; compare models on paired differences; size an eval by power analysis. | Adapted | Repeats are averaged within a case; arms are tested paired on shared cases (Welch when they share fewer than two). Standard errors are Miller's cluster-robust form over cases on `n_cases − 1` df, and a rate's Wilson interval uses the effective sample size. A launch estimate sizes the eval by power: the smallest difference its paired test finds at 80%, from earlier runs' variance. |
| [Anthropic, "A statistical approach to model evaluations"](https://www.anthropic.com/research/statistical-approach-to-model-evals) (2024-11) | The Miller paper's five recommendations for practitioners: a standard error with every score, clustered standard errors, resampling within questions, paired differences, power analysis. | Adapted | As in the Miller row, with t rather than the normal at small n. |
| [Bowyer, Aitchison & Ivanova](https://arxiv.org/abs/2503.01747) (ICML 2025); [Brown, Cai & DasGupta](https://doi.org/10.1214/ss/1009213286) (2001) | Central-limit intervals undercover below a few hundred datapoints; use exact or Bayesian methods, and Wilson or Jeffreys intervals for proportions. | Adapted | Every 0/1 measure takes a Wilson interval, so 3 of 3 keeps a width. Means use t, clipped to the measure's scale. A gap with zero spread is read by the bounded test on the measure's declared range on every surface, and with no range is `not_separated`. |
| [Holm](https://www.jstor.org/stable/4615733) (1979); [Benjamini & Hochberg](https://doi.org/10.1111/j.2517-6161.1995.tb02031.x) (1995) | Control error across a family of tests: the family-wise rate (Holm) or the false discovery rate (BH). | Adapted | Holm runs once, over every comparison the campaign is decided on: each candidate on each aspect, or every pair on every aspect for a choice, and a gap is shown at 0.05 or less. Only measures on a merit axis are compared so (judge latency and judge-inclusive cost stay out), and each contrast's interval leaves out zero exactly where it is called. There is no FDR across campaigns. The one sequential reading is the report writer's pairwise preference, its bet fixed for N cases before the first so every prefix keeps α; the fixed-n readings beside it are read once, on every case the arms ran. The run-history lens tests each adjacent pair of runs uncorrected. |
| [Lakens, equivalence testing (TOST)](https://doi.org/10.1177/1948550617697177) (2017) | Claim "no difference" only when the interval sits inside a declared equivalence margin. | Adapted | A comparison that misses significance reads `not_separated`, which claims no null. A campaign comparison reads `equivalent` only when a paired TOST against the measure's declared margin (`materiality_threshold`) passes, corrected over its aspect's rows; judged dimensions and unpaired tests run no equivalence test. The run-history read applies the same rule per step. The same threshold is the margin a bar's verdict allows. A history step reads `equivalent` only on a host measure that declares both a margin and a range; the engine's own measures it series declare no margin, so their steps never do. |
| [Waudby-Smith & Ramdas, estimating means of bounded random variables by betting](https://doi.org/10.1093/jrsssb/qkad009) (JRSS-B 2024) | A test of a mean that holds its error rate for any distribution on a known range, at any sample size. | Adopted | Each one-sided test of the TOST on a measure with a declared range (the predictable plug-in bet, its stake capped at 0.9 of the most it could stake without ruin). A t-test on coarse scores claimed `equivalent` at up to fifteen times its rate where a regression broke a few cases outright. |
| [Gelman & Stern](https://doi.org/10.1198/000313006X152649) (2006) | Test a difference directly. "A moved and B did not" is not evidence that A and B differ. | Adopted | Each contrast is tested against the control itself, and a scope divergence tests the whole's movement minus the part's; neither is inferred from two separate verdicts. |
| [τ-bench, Yao et al.](https://arxiv.org/abs/2406.12045) (2024); [Chen et al.](https://arxiv.org/abs/2107.03374) (2021) | pass^k is the chance that all k trials succeed, estimated without bias as E[C(c,k)/C(n,k)] from n ≥ k trials. pass@k is "at least one of k". | Adopted | Per case C(c,k)/C(n,k), averaged over the cases with n ≥ k (`compute_pass_hat_k`), reported as the pass^1..pass^K curve with each point's case count. The frontier pools a case's trials across runs of one variant under one measurement context, so a repeat run adds trials rather than a second copy of each case. The field is `pass_hat_k`, never a pass@k name. |
| [Inspect](https://inspect.aisi.org.uk/reference/inspect_ai.scorer.html) (UK AISI) | Epoch reducers, including `pass_at` and `pass_k`; `stderr(cluster=<metadata key>)`; bootstrap stderr; LLM roles named and resolved late. | Adapted | Inspect serves as the vocabulary reference. The judge and simulator models are resolved at launch and recorded in the [measurement context](concepts.md#measurement-context). Stderr is clustered by case on every reading; bootstrap stderr is not built. |
| [Kohavi, Henne & Sommerfield](https://ai.stanford.edu/~ronnyk/2007GuideControlledExperiments.pdf) (2007); [NIST/SEMATECH e-Handbook](https://www.itl.nist.gov/div898/handbook/pri/section3/pri332.htm) | Factors and levels; control against treatments; one overall evaluation criterion; blocking on nuisance factors; A/A tests to measure the system's own noise. | Adapted | A [lever](concepts.md#lever) is a factor, and the [rig](concepts.md#apparatus-rig) is the held-constant nuisance factors. Arms launched together share drift, which is blocking. The composite stays secondary to per-dimension results. A host can read an arm set up twice against itself ([A/A check](concepts.md#aa-check)). |
| [Kohavi, Tang & Xu, *Trustworthy Online Controlled Experiments*](https://doi.org/10.1017/9781108653985) (2020); [Ng, *Machine Learning Yearning*](https://home-wordpress.deeplearning.ai/wp-content/uploads/2022/03/andrew-ng-machine-learning-yearning.pdf) (2018), "optimizing and satisficing metrics" | Keep guardrail metrics, which must not degrade, apart from the criterion you optimize (Kohavi); a "satisficing" metric need only clear a threshold while one "optimizing" metric is maximized (Ng). | Adapted | A boundary judged dimension or a measure declared `guardrail` joins no composite and no comparison family. Each is decided per arm against the control as non-inferiority against its margin: `held`, `breached` or `undecided`. A breach warns, and the writer may not recommend the arm; an undecided guardrail is stated rather than blocking anything, since at a few cases almost every guardrail is undecided. |
| [Kapoor et al., "AI Agents That Matter"](https://arxiv.org/abs/2407.01502) (2024) | Optimise accuracy and cost jointly, and hold out data against overfitting. | Adapted | The frontier ranks on what shipping costs, and the cost of measuring is kept apart ([cost and budgets](cost-and-budgets.md)). A contestant is flagged dominated only when another is shown better on every axis by paired tests, Holm-adjusted across the subject's pairs; otherwise it reads `not_separated`, or `untested` where no test could decide. There is no held-out split. |
| [Center for Open Science, preregistration](https://www.cos.io/initiatives/prereg) | State the plan before the study; keep confirmatory work apart from exploratory work. | Adapted | A [campaign](concepts.md#campaign) declares its question and each aspect's design, and the bundle compares the design with the one actually realised. Each aspect keeps the time it was asked, and each criterion set after the aspect's first stored result is disclosed with its time wherever its readings are shown; when the runs ran never counts (owner, 2026-10-21 and 2026-10-23: operators are trusted to act in good faith). A reading the question did not ask about is labelled exploratory in the bundle, the report and the writer's view, and a finding resting only on such readings carries the label; a campaign asking no question is decided on each aspect's pass rate, and says once that nothing was asked. The declaration freezes once an aspect holds a run; asking again is a new campaign that adopts the aspects, each keeping its own times, and what it adds is named where it was set after its aspect's readings were visible. |
| [Messing, "Hidden Measurement Error in LLM Pipelines"](https://arxiv.org/abs/2604.11581) (2026); [Kotawala, "Resolution Diagnostics for Paired LLM Evaluation"](https://arxiv.org/abs/2605.30315) (2026) | Naive standard errors omit judge and prompt variance. Invert the paired test to find the smallest detectable effect; many published gaps do not resolve. | Adapted | One judge per dimension; its noise sets the evidence tier, not the interval. A launch estimate states the smallest difference its paired test detects at 80% power, from earlier runs' repeat and case variance ([cost and budgets](cost-and-budgets.md)); judge and prompt variance are not separated in it. |

### Judging and graders

| Source | What it recommends | Here | Why |
|---|---|---|---|
| [Anthropic, "Demystifying evals for AI agents"](https://www.anthropic.com/engineering/demystifying-evals-for-ai-agents) (2026-01) | Use code graders where possible; grade the outcome, not the path; one judge per dimension, with an "Unknown" way out; separate capability from regression suites; start from 20–50 real failures; test where a behaviour should and should not occur; give each task a reference solution. | Adapted | [Goal-state checks](concepts.md#goal-state-check) are code, each dimension is one judge call, and "can't tell" excludes the trial and is counted. Reference solutions are not built: a goal-check control proves the check tells two outcomes apart, not that the task is solvable. No suite tags or saturation tracking. "Should not occur" is the `boundary` axis, decided apart from capability. |
| [Zheng et al., MT-Bench](https://arxiv.org/abs/2306.05685) (2023) | Judges show position, verbosity and self-enhancement bias. Strong judges agree with humans over 80% of the time, as often as humans agree with each other. | Adapted | Pointwise scoring removes position bias. Verbosity bias has no control. Self-enhancement is handled in the next row. |
| [Panickssery, Bowman & Feng](https://arxiv.org/abs/2404.13076) (2024) | LLM evaluators recognise and favour their own generations. | Adopted (disclosure) | When the default judge is one of the candidate models, a configured alternate judge substitutes. Without one, every surface that lists judges says so. |
| [Husain, "Using LLM-as-a-Judge for Evaluation"](https://hamel.dev/blog/posts/llm-judge/) (2024) | Use binary pass/fail with a written critique. Validate the judge on a train/dev/test split of expert labels, and report true-positive and true-negative rates. | Adapted | `pass_fail` ships beside the 1–5 scale and every dimension states its scale; prefer it for new criteria. Agreement with people is Cohen's κ, not TPR/TNR, and labels are not split. |
| [Husain & Shankar, evals FAQ](https://hamel.dev/blog/posts/evals-faq/) | Do error analysis first: open coding, then axial coding into a failure taxonomy, then about 100 traces to saturation. Generic metrics create false confidence. | Not built | No error-analysis workflow ships. The rubric proposer drafts criteria, and reviewing them against observed failures is left to the author. |
| [Yan, "Evaluating the Effectiveness of LLM-Evaluators"](https://eugeneyan.com/writing/llm-evaluators/) (2024) | Use binary outputs where possible and pairwise comparison for subjective qualities. Measure agreement with κ, τ or ρ. | Adapted | κ is adopted. Pairwise judging is adopted for the report writer only ([open problem](open-problems.md#pairwise-judging-adopted-for-the-report-writer-only-2026-11-03)). |
| [Shankar et al., "Who Validates the Validators?"](https://arxiv.org/abs/2404.12272) (2024) | Criteria drift: grading outputs changes the criteria you grade them by. | Adapted | Judge configs are versioned and pinned to each run, and a changed prompt counts as a different judge. Re-scoring stored evidence measures self-agreement, and re-scoring it under a changed judge measures the drift (`judge_drift_check`, [step 9](judges-and-calibration.md#step-9-a-second-judge-for-agreement-between-judges-and-for-drift)). It runs when asked, not on every config change. |
| [Dev et al., Judge Reliability Harness](https://arxiv.org/abs/2603.05399) (2026) | No judge is uniformly reliable across benchmarks. | Adopted | Reliability is measured per dimension, scale, served model, judge config, temperature and the request settings the judge was sent with, and never pooled. The claim, sometimes attributed to this paper, that ordinal scoring is more fragile than binary is not in its abstract. |
| [Norman et al., "Reliability without Validity"](https://arxiv.org/abs/2606.19544) (2026); [Cohen, weighted κ](https://doi.org/10.1037/h0026256) (1968) | Exact-match agreement overstates reliability, so use a chance-corrected statistic. High test–retest reliability can coexist with severe bias. | Adopted | Both judge measurements use κ, quadratic-weighted on 1–5. The self-agreement tier is named as precision, never accuracy ([evidence tiers](reading-reports.md#how-far-a-judged-score-can-be-leaned-on-evidence-tiers)). |
| [Angelopoulos et al., prediction-powered inference](https://arxiv.org/abs/2301.09633) (2023) | Combine a small human-labelled set with many model predictions to get valid intervals. | Adopted | Where people rated some of a cell's judged scores, the judged reading carries a prediction-powered estimate beside the judge's mean: the judge's mean plus the rectifier, with a case-clustered interval, stated from 10 rated results ([judges and calibration](judges-and-calibration.md#step-7b-combine-the-ratings-with-the-judges-scores)). |
| [Ding, AdaRubric](https://arxiv.org/abs/2603.21362) (2026, single-author preprint) | Task-adapted rubrics track humans better than a static rubric (reported r≈0.79 against ≈0.46). | Adapted | Judged dimensions belong to a [template](concepts.md#template), not to a global fixed set. |
| [Seshadri et al., "Lost in Simulation"](https://arxiv.org/abs/2601.17087) (2026) | Swapping the simulated user's model moves agent success by up to 9 points, and simulators are miscalibrated against humans. | Adopted | The [simulator](concepts.md#simulator)'s model and settings are rig, so a run under a different simulator never pools with one under the first. |
| [Zhang et al., Who&When](https://arxiv.org/abs/2505.00212) (ICML 2025) | The best automated failure attribution names the responsible agent 53.5% of the time and the decisive step 14.2%. | Adopted | No judge is asked to assign blame among the participants of a transcript. |
| [Langfuse score configs](https://langfuse.com/docs/evaluation/scores/data-model) | Register each score's name, type and range once. | Adopted, extended | Every measure declares unit, direction and family in a `MetricDescriptor`. |

### Agent environments and worlds

The [world model](evaluating-agents.md#how-it-got-here) gives the design lineage. This table records the verdicts.

Most of what follows is established practice; what the engine adds is narrower
([what is new here](evaluating-agents.md#what-is-new-here)).

| Source | What it recommends | Here | Why |
|---|---|---|---|
| [OSWorld setup configs](https://raw.githubusercontent.com/xlang-ai/OSWorld/main/desktop_env/controllers/setup.py) | Each task declares a list of setup steps (download, launch, execute, open…) that a controller runs, in order, before the agent starts; a failed step stops the task. | Adapted | The starting state is declared too, but per world dimension, each with a schema, a read handle and the surfaces that show it, and seeded through production's own write paths. |
| [τ²-bench §3.2](https://arxiv.org/html/2506.07982) (2025) | Initialization functions set each task's starting state; the authors verify that a task is not resolved until all its solution functions are applied. | Adapted | The not-resolved check, at the level of each goal check: one that passes on the untouched seed as on its authored end state is refused. There are no solution functions, so nothing shows a task is solvable. |
| [AgentDojo task suites](https://raw.githubusercontent.com/ethz-spylab/agentdojo/main/src/agentdojo/task_suite/task_suite.py) | Injection vectors with defaults are filled into a declared environment; a suite check runs each task's ground truth and confirms a canary placed in every vector reaches a tool output. | Adapted | The canary idea is the conformance kit's perception check: each named surface must move when its dimension does. Payload injection is not an engine feature; a host builds it into its own tools. |
| [PRISM (D'Oro et al., "Computer Use at the Edge of the Statistical Precipice")](https://arxiv.org/html/2605.08261) (2026) | Environments reset deterministically to any specified initial state; an integrity check drops a configuration whose task is already complete in its initial state. | Adapted | The integrity check is the goal-check control on the untouched seed. The engine also asserts preconditions after seeding, per cell, and excludes a trial that failed one (`precondition_failed`). |
| [Harbor `nop` and `oracle` agents](https://docs.harborframework.com/agents/pre-integrated-agents) | `nop` does nothing and `oracle` runs the task's reference solution, so a sound task fails the first and passes the second. | Adapted | The do-nothing control is `nop`'s. There is no `oracle`: a control is an authored end state no run reaches, so it is not a reference solution and proves the check, not the task. |
| [Inspect error handling](https://inspect.aisi.org.uk/handling-errors.html) | A sample that raises is an error, not scored by default; `fail_on_error` sets how many the eval tolerates and `retry_on_error` retries them. | Adapted | The same split, decided by whose code failed: a rig fault excludes the cell and is counted, while the candidate's own raise is a scored failure. Nothing retries a cell. |
| [Turner-Trauring, verified fakes](https://pythonspeed.com/articles/verified-fakes) | Run the same contract tests against the real service and its fake, so the fake is proven to match. | Adopted | The store kit (`STORE_CONFORMANCE_CASES`) runs against the in-memory store and any host's store alike, and the world kit runs against the host's own world. |
| [vcrpy](https://vcrpy.readthedocs.io/en/latest/usage.html) | Record HTTP interactions to a cassette on the first run and replay them afterwards. | Adapted | [Cassettes](concepts.md#cassette) record what a tool answered per case. A replay asked something its capture never recorded is a rig failure that fails the run, its cell recorded first; it is never sent live. |
| [Gymnasium `Env`](https://gymnasium.farama.org/api/env/); [OpenEnv core API](https://huggingface.co/docs/openenv/main/en/reference/core.md) | Type the action and observation spaces. `reset` takes a seed and an untyped options dict (Gymnasium) or untyped keyword arguments (OpenEnv). | Not adopted | Neither declares what a harness may set before the agent starts. The world registry declares exactly that. |
| [Model Context Protocol](https://modelcontextprotocol.io/specification) | A server declares tools (`inputSchema`, `outputSchema`) and resources for a client that does not know it in advance. | Adapted (precedent) | It is the precedent for "the app declares, a generic engine consumes". It lacks "can a harness set this?" and "does the subject perceive this?", which the world contract adds. |
| [METR Task Standard](https://github.com/METR/task-standard) | Define a task as a class with imperative `install`, `start` and `score`. METR has since moved to Inspect. | Not adopted | Imperative setup cannot be introspected. |
| [τ-bench](https://arxiv.org/abs/2406.12045); [AppWorld](https://arxiv.org/abs/2407.18901) | Score the final environment state against the goal; AppWorld's state-based tests also catch collateral damage. | Adopted | Goal checks read the end state, the calls made and the world events that fired. |
| [Zhu et al., Agentic Benchmark Checklist](https://arxiv.org/abs/2507.02825) (2025) | Flaws in task setup and reward design misestimate performance by up to 100% in relative terms. On τ-bench's airline split, an agent that does nothing scores 38%. | Adopted as justification | Goal-check controls refuse a check that cannot tell doing nothing from doing the task. Preconditions exclude a trial whose world did not start where the case says. |
| [Meta ARE / Gaia2](https://arxiv.org/abs/2509.17158) (2025) | Seed initial state, and let events arrive independently of the agent. | Adapted | Triggered world dimensions fire during a cell, and goal checks read them with `fired()`. |
| [Java Technology Compatibility Kit](https://jcp.org/en/resources/guide-tck) | The specification owner ships tests that every implementation runs. | Adopted | The conformance kits a host runs against its own code: the [store kit](adopting-a-host.md#the-store-and-the-conformance-kit-that-proves-it) and the world kit, `check_world_conformance` ([world model](evaluating-agents.md#the-rules-the-contract-enforces)). |
| [PDDL](https://planning.wiki/ref/pddl) | The domain declares predicates, problems use them, and the planner's language never changes. | Adopted | The goal language has a closed grammar over an open host vocabulary. |
| [OpenTelemetry GenAI conventions](https://github.com/open-telemetry/semantic-conventions-genai/blob/main/docs/gen-ai/gen-ai-events.md), including `gen_ai.evaluation.result` | Trace model calls as spans, and emit eval scores as events parented to the evaluated span. | Not adopted | Spans are a latency source, never a scoring substrate: prompt content is opt-in and off by default, sampling and attribute limits drop data silently, and the conventions are at Development status. The engine scores stored outputs, the call ledger and the world's end state, and reads spans and latency only through a host's `TraceSink`. |
| Online evaluation, e.g. [Langfuse](https://langfuse.com/docs/evaluation/overview) | Score live production traces continuously, beside offline experiments. | Not built | Scope: the engine evaluates the runs it launches and the sessions a host records afterwards (witnessed runs), and does not monitor production. |

### Reporting and communicating uncertainty

| Source | What it recommends | Here | Why |
|---|---|---|---|
| [Mitchell et al., Model Cards](https://arxiv.org/abs/1810.03993) (2019) | Use fixed sections that end in caveats, and report results disaggregated by subgroup. | Adapted | A caveat attaches to the finding it qualifies, not to a closing section. [Strata](reading-reports.md#results-by-kind-of-case-strata) give the disaggregation. |
| [HELM, Liang et al.](https://arxiv.org/abs/2211.09110) (2022) | Never report a single number: measure many metrics, expose trade-offs, and name what is not covered. | Adopted | Reports give a frontier and bars, never an unqualified winner, and disclosures name what was not measured. |
| [van der Bles et al.](https://doi.org/10.1098/rsos.181870) (2019) | Keep direct uncertainty (the range) apart from indirect uncertainty (the quality of the evidence). | Adopted | Intervals and [evidence tiers](concepts.md#evidence-tier) render as separate axes. |
| [Padilla et al.](https://doi.org/10.3389/fpsyg.2020.579267) (2021) | Show verbal confidence alongside quantified uncertainty, never instead of it. | Adapted | Tier words sit beside n and intervals. A report's confidence is one of three closed forms, conditional on its open caveats, so no field can carry a probability a model made up; nothing calibrates one. |
| [Frans et al.](https://pmc.ncbi.nlm.nih.gov/articles/PMC10623599/) (2023) | Quantile dot plots were read more accurately than error bars, with no clear effect on decision quality. | Not adopted | An interval is drawn as a small glyph in the table row that states its figure, so rows compare at a glance, with every value also written as text. Quantile dot plots are not built. |
| [NeurIPS paper checklist](https://neurips.cc/Conferences/2022/PaperInformation/PaperChecklist), statistical significance item | Put error bars on main claims, say what variability they capture, and draw no impossible bounds. | Adopted | Intervals are computed over cases, never repeats; each heading says what they are and what they were adjusted for, the Methods their level, and intervals are clipped to the measure's scale. |
| [GRADE](https://book.gradepro.org/guideline/overview-of-the-grade-approach) | Rate certainty high, moderate, low or very low, downgrading for bias, imprecision and inconsistency. | Adapted | Evidence tiers are GRADE-like, but they grade the judge (`calibrated`, `separation`, `incidental`, `undetermined`), and code assigns them. |
| [Uncertainty Toolkit for Analysts in Government](https://analystsuncertaintytoolkit.github.io/UncertaintyWeb/) (UK) | Give ranges over point estimates, anchor verbal probability to numbers, give each caveat its reason, and quantify nothing rather than imply false precision. | Adopted | Every reading carries its interval or says why it has none, tier words sit beside numbers, and a caveat attaches to the finding it qualifies. |
| [Vega-Lite](https://vega.github.io/vega-lite/) | A declarative grammar in which a chart is data. | Rejected | A report draws two marks, the outcome bar and the interval glyph a table row draws beside its figure, as inline SVG of its own with every value written as text. A scriptless page cannot run vega-embed, and a pinned rasteriser wheel for two marks cost more than the marks; a host that wants its own pictures reads `campaign.json` and each aspect's bundle beside the page. |

### Where this engine departs from common practice

The principle behind each is in [principles](#principles).

- **Comparability is decided by a key, not by memory:** variant and context keys are content digests, and a
  report names which component differs.
- **Declared and witnessed evidence never pool:** observational data cannot license a causal claim.
- **The judge is part of the instrument:** its config is versioned and pinned to each run, so a changed judge is
  a different instrument.
- **Shipping cost and measuring cost are separate:** the frontier ranks on production cost.
- **A rig failure excludes, and a candidate failure fails:** Inspect, PRISM and Harbor draw the same line; here it
  is decided by whose code failed.
- **The denominator is part of the number:** a run short of its promised trials says so on every surface.
- **Evidence tiers instead of "calibrate first":** every judged reading carries the tier its judge's measured
  agreement reached, so judged scores stay usable while their standing stays visible.
- **A model writes the report, and code renders every number in it:** an analyst investigates frozen evidence
  with tools, code verifies the draft mechanically, and an editor reviews it before it is stored
  ([the analyst's report](reading-reports.md#the-analysts-report-written-over-frozen-evidence)).
- **"Best" is never unqualified:** a quality–cost–latency frontier plus bars (satisficing thresholds); the
  cheapest contestant above the bar is named only when a test shows it cheaper than each other one, otherwise
  the set the data cannot order (`cost_decision`, `tied_with`).

### Vocabulary map

| Industry term (where from) | This engine | Note |
|---|---|---|
| System under test (ISTQB); agent (Anthropic) | [subject](concepts.md#subject); candidate | The candidate is the subject built for one cell. |
| SUT adapter; solver (Inspect); provider (promptfoo) | [kind](concepts.md#kind-candidate-kind) | |
| Task, test case (Anthropic); sample (Inspect) | [case](concepts.md#case-test-case) | Avoid "task": Inspect uses it for the whole eval, and Braintrust uses it for the system under test. |
| Scenario (HELM); task definition | [template](concepts.md#template) | |
| Case dimension (Husain & Shankar) | [variation axis](concepts.md#variation-axis) | |
| Suite, dataset | [case set](concepts.md#case-set); a template's frozen cases | |
| Trial (Anthropic); epoch (Inspect); repetition (LangSmith) | [result (observation)](concepts.md#result-observation); a cell while running | |
| Trials per case; epochs; replicates (DOE) | [k](concepts.md#k-repeats) (`k_runs`) | `k_runs` counts trials, not runs. |
| Eval run (Inspect); experiment (Braintrust, LangSmith); job (Harbor) | [run](concepts.md#run) | In DOE and W&B a "run" is one trial. |
| Factor, with levels (Kohavi; NIST) | [lever](concepts.md#lever) | |
| Nuisance or held-constant factor; evaluation harness | [apparatus, rig](concepts.md#apparatus-rig) | |
| Variant, treatment (Kohavi); arm (clinical trials) | [variant](concepts.md#variant-and-variant-key), [arm](concepts.md#arm) | |
| Experiment, study; preregistered design | [campaign](concepts.md#campaign) | Its control is a variant, contemporaneous, never a temporal "baseline". |
| Grader, scorer, evaluator | [scorer](concepts.md#scorer); [goal-state check](concepts.md#goal-state-check); [judge](concepts.md#judge) | |
| Rubric criterion | [judged dimension](concepts.md#judged-dimension-rubric-dimension) | |
| `NOANSWER` (Inspect); "Unknown" (Anthropic) | "can't tell" (`cannot_tell`) | It excludes the trial on that dimension, and it is counted. |
| Certainty of evidence (GRADE) | [evidence tier](concepts.md#evidence-tier) | It grades the judge. |
| pass^k (τ-bench; Inspect `pass_k`) | the field **`pass_hat_k`**, with its curve `pass_hat_k_curve` | All of k pass. Not pass@k (at least one of k, Inspect `pass_at`), which the engine does not report. |
