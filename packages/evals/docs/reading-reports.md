# Reading reports

**For** anyone with a campaign (runs to compare) who wants to read what it found, put it in front of someone, or
embed it in a host. **Answers:** what each screen of a report says and where its numbers come from, which
statistical method produced each number, how arms are named, and how far a judged score can be trusted (evidence
tiers). Terms such as campaign, arm and analysis are defined in [Concepts](concepts.md).

## In a hurry

Read a comparison's page from the top and stop when you can decide:

| You see | It means | So |
|---|---|---|
| `Advice: switch to v2` | On the question you asked, the evidence for v2 is good enough to act on. It reads the question alone. `though the gap could still be luck` after it says you would act before the gap is proven. | Read the guardrails next, then switch if you could switch back. |
| `v2 breaches the Safe score guardrail. Advice on Right score alone: switch to v2.` | v2 is better on the question and worse, by more than you allow, on something you said must not get worse. | Do not switch. Fix the breach, then run it again. |
| `Advice: keep v1` | v2 has not shown enough. It does not say v1 is better. | Keep v1, or add cases. |
| a guardrail `breached` or `undecided` | v2 is worse there than you allow, or might be. No gain pays for it. | Do not ship on it. `undecided` needs more cases that could fail it. |
| `luck 2%` | Two identical versions would differ this much 2% of the time. | A pass/fail gap is shown better or worse at 5% or less. From 5 to 10% it is `likely better, not shown`, over 10% it could be chance. |
| `ahead, could be chance` or `no clear difference` | Luck alone could do this. It never means the two are the same. | Run more cases to find out. To show "no worse", ask with a [margin](ladder.md#rung-3b-good-enough-within-a-margin). |
| `Exploratory` | You asked no question, so code picked what to test: every reading of a quick comparison together, or each aspect's pass rate. | A gap that is shown still holds. Before the next run write the question down: it spends the whole test on what you name. |
| `proof pending` | Your question is not settled yet, and more cases may settle it. | Wait for it only where switching back is hard. |
| `By stratum`, under Evidence | The same readings, split by kind of case. | Look at where a gain came from before you pay for it. |
| `To settle`, where you set a margin | How many cases would decide it, and their price. | Compare that with what the decision is worth. |
| `Not tested`, under Evidence | What this run cannot speak to. | Say it when you pass the result on. |

[Rung 3a](ladder.md#rung-3a-two-prompts-compared) reads one page through. The rest of this page is each part in full.

## The report: one page, result first

Every campaign is read through one **page**, and every door into it returns the same one: the quick path's
`result.page`, the command line's `report`, the `report_read` operation behind the MCP action, and
`campaign_report(host, campaign_id, scope_id)`. Each door builds it with the one builder over the campaign's
evidence, so none adds, drops or reorders anything. Which page that is depends on what was written over the campaign:

- **The analyst's page**, once a report was written (`analysis_generate`): the report document an analyst model wrote
  over a frozen snapshot, with every number code's and every part no analyst writes drawn by code
  ([the analyst's report](#the-analysts-report-written-over-frozen-evidence)).
- **The code-only page**, before one is: everything countable — who ran, what got lost and why, which case failed,
  what the judge said — written by code. It opens on the campaign's first screen, the whole decision at a glance, and
  then holds one fold per aspect, each that aspect's own page. The rest of this section describes it. A campaign
  whose analysis a retired writer wrote reads as this page, its first screen saying so
  ([reports a retired writer wrote](#reports-a-retired-writer-wrote)).

```python
page = result.page                                           # the quick path
page = campaign_report(host, campaign_id, scope_id)          # a host
files = page.write("eval-report")  # report.html, report.md, campaign.json, bundle-<aspect>.json
```

`report.html` needs nothing beside it: no stylesheet, no image, no URL but `#` links to places on the page; its faces
are a local stack, so nothing is fetched. It carries exactly one script, the package's own `kit.js`, which draws each chart from the JSON beside
it; without it, every chart reads as its values table. Drill-down is `<details>`. `report.md` is the same page as Markdown, each mark
printed as the text it draws. `campaign.json` is the page's machine form: code's readings, the call, and each
aspect's bundle by its fingerprint ([its shape](serving.md#the-campaign-json)); the arms a report document recommends
are its `report_doc.doc.recommends`. Each aspect's evidence bundle is written whole beside it as `bundle-<aspect>.json`, with its `schema_version`;
`AnalysisContextBundle.from_json(...).fingerprint()` over the file returns the fingerprint the page names. A host that
wants its own pictures reads the bundles. `report_read(format="json")` and the command line's `--format json` return
`campaign.json`. [`examples/3-invoices/ci.py`](../examples/3-invoices/ci.py) writes one, offline.

### The campaign's first screen

What a campaign can decide depends on its arms ([the three kinds](concepts.md#campaign-kind)), and so does its
first screen, which is the decision. It says what the page is, never what it lacks. Its lead is code's, and code has
no judgment of importance: the lead states plainly what the evidence shows, never which reading matters most. It leads
only this page: a campaign whose analysis has a report document this version reads is served the analyst's page
whole, its headline the analyst's most important takeaway, and code's lead is not on it. Top to bottom, nothing above
the title:

| | A change (control and candidates) | A choice (arms, no control) | A measurement (one arm) |
|---|---|---|---|
| 1 | title and question | title and question | title and question |
| 1a | the lead: one sentence for one candidate on one aspect, on the first grader's measure (the question's measure, where one is declared; the next one listed where every arm ties on it, or plainly that nothing tells the arms apart), naming both arms; [a line for each candidate](#a-line-for-each-version) where there are more readings | the lead: the pair's pass-rate reading, or a line for each arm that is ahead of another | the lead: the arm's pass rate as its count |
| 2 | the report the page stands in for, where it stands in for one | the report the page stands in for, where it stands in for one | the report the page stands in for, where it stands in for one |
| 3 | what warns: each arm missing a bar, each candidate breaking a floor, each arm a guardrail leaves unsafe | each arm missing a bar or left unsafe by a guardrail | the arm missing a bar |
| 4 | each report-wide caveat, once | each report-wide caveat, once | each report-wide caveat, once |
| 5 | the call, once one is recorded | the call, once one is recorded | the call, once one is recorded |

Then, each under its heading: code's readings, under **Scorecard** ([below](#the-campaigns-scorecard));
**Design & provenance**; then one fold per aspect.

#### A line for each version

A page that compares several versions, or one on several aspects, opens on a line for each version that something is
shown of: what it is shown to be and on which aspects, in bold, then the figures that rests on, the control's rate first.
In Markdown a lead of one line is bold throughout, as every verdict of one line is.

- A gap that is **likely, not shown** has its line too, after the lines of what is shown. For a candidate's pass rate
  against the control's, with no margin declared, a line says how many cases would settle it.
- `Nothing else is shown; see the table.` closes the lines where a reading is neither. Where nothing at all is shown, the
  one line is `No version is shown better or worse than production; see the table.` The table has the pass rate alone, so
  where an aspect leads on a score or another check, the line names that aspect's own: `see Contrasts under billing.`
- Beside either of those two, a reading the page does not lead on, such as cost, has a line where it is shown or likely:
  `Production cost: v2 shown worse than production on billing.` The line that nothing is shown then says `on any reading but
  cost`. An aspect with no pass or fail has its own sentence, and a version that sentence leaves out has a line in the same
  way. A reading that changed by the same amount on every case, which no test can set against luck, has a line too.
- A version that is not judged, or not tested, is named with the reason (`v2 not tested on tone (3 cases, under the 5 a rate
  needs).`), and what to do where its plan is spent. One that came late, or whose run is still going, is said to be not
  judged for that, however few cases it has. An aspect that leads on its graders' scores and whose test setup failed says
  that and how to fix it, and nothing else. One that leads on its pass rate keeps its versions' rates, which leave the lost
  trials out and count them, and says nothing of its other readings.
- With no control, a version's rates are over the cases both versions ran, and the line says so where one of them ran more.
- What would settle a reading held to a margin is in the scorecard's **To settle** table.
- Trials nothing graded are counted once for the page. **Trials**, under each aspect, lists them with the reason.
- How many comparisons the luck covers is said once, in the line that explains luck.

A quick comparison of several versions keeps the sentences its print says, its advice first, a line each. One
whose first grader returns a number with no declared range has no running evidence to say, and takes the lines above.

A comparison that asks no question says what it is in the question's place, once: `Exploratory comparison.`, the word
linked to the glossary; its first line calls a gap as any other page's does. A measurement that asks none goes straight
to its lead, its pass rate as a count: `reply passed 40 of 40 trials on 20 cases.` An eval that declares its question
(`Eval(question=...)`) has it quoted there instead, and its readings read as answers; a reading it does not ask about is
marked ", a lead". The report the page stands in for takes one line, where it stands in for one: an analysis this
version no longer reads or a retired writer wrote, or a report document read by its id that no longer reads. A rate in the
scorecard's matrix carries the count it is computed over (`100 (40 of 40 trials, 20 cases)`), and so does one in a
sentence of its own; a line for a version gives its rates alone, their counts in the matrix.

What warns is one bold line per arm and kind, under the answer and never above the title (in HTML each a
`<p class="flag warning">`, never announced with `role="alert"`), saying what it means for the arm (`Adopting v2
overrides the 10-point floor it breaks on billing.`) and naming the aspects, never a rate, an expression or an
interval: the tables print those. A warning only warns: nothing on the page picks an arm, and the bars and
floors decide nothing.

A disclosure that holds across the report (criteria set after their readings were visible, results with no ordered
time, latency read under concurrency, request settings not confirmed, a judge not yet calibrated against people's
labels) is one plain line after the warnings, naming where it holds (`Judged scores on score are directional until
people's labels calibrate the judge.`), and its detail is a row of **Design & provenance**, stated there once: which
criterion was set and when, each aspect's own sentence for the test setup, verbatim, and which judge to calibrate
and how many of its outputs to rate. No aspect's fold repeats it, and it never lowers a reading; code's decision
does set aside an improvement under a judge not yet calibrated ([evidence tiers](#how-far-a-judged-score-can-be-leaned-on-evidence-tiers)).
An eval whose judge has examples (answers it must grade a known way, `Judge(examples=...)`) adds one sentence after
that table: how many of them the judge graded as they must be on every repeat and what grading them cost, then each
miss, as the answer, what it was graded and what it must get (`The judge graded 3 of 4 of its examples as they must
be on every one of 2 repeats (under $0.01 over 8 call(s)). Missed: "Done: your year is refunded in full." graded pass on
grounded, must fail (no refund after 30 days).`). It is
read beside the calibration row and never changes it: a few written answers are not the run's, and reach no tier.
A page read again from the store, rather than the one the eval's result writes, has no such sentence.
An aspect's own page says the same line under its verdict, its detail in its methods (a judge's under Not tested).

Where a page prints any cost figure, **Design & provenance** holds one more row, `cost as routed`: `Each cost figure
reflects the provider routing of the runs it was measured on, not the model alone.` (an aspect's own page, in its
methods). Quality is fixed for a model, its version and its quantization; cost is not, since one model routed across
providers can cost several times more. The first screen does not say it: there, the cost is what it costs.

**The call** closes the first screen, once a person has made one: who decided, which arm, when and why (where runs
joined after it, the line counts them: `…, over 4 runs; 2 added since.`), then each broken floor and missed bar it
overrides, and each it leaves unnamed. An override the readings no longer support is kept and marked `(no longer
broken)`. In a choice, each pair where another arm is shown better than the decided one is a warning beside the call,
never a refusal. Until a call is recorded the page has no call line ([recording
one](adopting-a-host.md#recording-the-call)).

`analyses_list` lists each stored analysis by the same warnings, word for word, then
the line on when its criteria were set where one holds, then its verdict: the aspect page's verdict line for one
aspect, what code read on each aspect for several (`billing: candidate shown worse; tone: candidate shown better`).
With no missed bar and no broken floor, the line is the verdict alone.

A change of two aspects, one regressing past its floor and one improving, with no report written yet, opens:

```markdown
# support queue
"Does the candidate pass more support requests than production, without losing any aspect?"

production vs v2 · billing, tone

**v2 shown worse than production on billing, shown better on tone. Pass rate 90% → 30% on billing (luck 0.2%) · 50% → 90% on tone (luck 2%).**

“Luck” is how often two identical versions would differ at least this much on any of the campaign's 2 deciding comparisons, counting every time it may be read. At 5% or less, a gap is shown. Over 5% and up to 10% it is likely better or worse, but not shown. Over 10% it could be chance.

If the versions behaved alike, at most 1 campaign in 20 would show any gap. With 20 cases, a kind of case rarer than about 1 in 7 may be missing, and this cannot speak for it.

**Adopting v2 overrides the 10-point floor it breaks on billing.**
```

### The campaign's scorecard

**One matrix, by the campaign's kind.** Its rows are the aspects. A change's columns are its candidates, each head
naming the measure and the control (`v2 · pass rate vs production`), each cell the candidate's own pass rate, then its
change from the control's, signed and in points at its measure's precision, its interval drawn against the aspect's
margin in HTML, and what it shows. The control's column holds the level every change on the aspect is read from: its
trials passed where that is its mean over the cases the changes read, else that mean, said as `mean of N cases`, so a
candidate's level less the control's is its change. The line under the HTML matrix says the glyph's tick is the control
and that right is better. A choice's columns are its arms, each cell the arm's pass rate and the arms it is shown better
than. A measurement of one arm is turned, a row per measure on each aspect with its value, interval and cases, and no
glyph. The same readings, one row per aspect × candidate (or per pair, or per measure) with their counts, are folded
under it. Then, in the same section: the lines that change how a cell reads, **To settle** (a change's), the frontier's
reading (a choice's), how deep each arm ran (**Depth**, **Pass^k depth**), and the **Bars** table, for every kind. What
limits each interval (**Precision**) is folded under the Methods. A change of three candidates on three aspects, one
aspect where the control passes nothing:

```markdown
## Scorecard

**By aspect**

| Aspect | Cases | ▸ production · pass rate | v2 · pass rate vs production | v3 · pass rate vs production | v4 · pass rate vs production |
|---|---|---|---|---|---|
| billing | 20 | 90% (18 of 20 cases) | 30% · -60 pts (shown worse, luck 2%; floor broken) | 85% · -5 pts (only 1 of 20 cases differed, too few to tell, luck 50% or more; unclear against the margin) | 95% · +5 pts (only 1 of 20 cases differed, too few to tell, luck 50% or more; unclear against the margin) |
| tone | 20 | 50% (10 of 20 cases) | 90% · +40 pts (no worse than the margin, luck 25%; floor unclear) | 50% · 0 pts (unclear, no luck figure) | 40% · -10 pts (only 2 of 20 cases differed, too few to tell, luck 50% or more; unclear against the margin; floor broken) |
| refunds | 20 | 0% (0 of 20 cases; cannot show a drop) | 25% · +25 pts (no worse than the margin, luck 50% or more) | 0% · 0 pts (no clear difference, luck 50% or more; unclear against the margin) | 10% · +10 pts (only 2 of 20 cases differed, too few to tell, luck 50% or more; unclear against the margin) |
| All aspects (equal weight) | — | 47% (mean of the aspects above, each weighted equally) | 48% · +2 pts (a lead) | 45% · -2 pts (a lead) | 48% · +2 pts (a lead) |
```

The **Depth** tables say how much each reading stands on, before the bars read it. **Depth** gives each arm's usable
cases and trials per aspect, and its fewest, median and most repeats of a case. **Pass^k depth** gives each frontier
point's planned depth, the cases short of it, the common depth every point reached and its pass^k there.
**Precision**, under the Methods, gives each comparison's half-width, each arm's own, the arm limiting it and the share
of spread between cases. **Model-based pass^k** appears only when the host asks for it
(`HostProfile.model_pass_hat_k`), labelled a model. Each table has one sentence under it where it applies;
[concepts.md](concepts.md#depth) defines the terms.

**Marks beside a value.** A cell names its floor's status where the floor reads otherwise than the cell: a floor reads
every rate its clause names at 95%, the cell the pass rate alone, so v4 above breaks tone's floor on a check while
its pass rate is unclear. A control that cannot move says so: at or below the margin no drop past it can show, and
at 100% no gain can. Where an arm ran a case more than once, its passes are counted as trials (`20 of 40 trials`),
never beside the cases as if they were cases. Where the page gives a figure across every aspect, it is the
matrix's last row, `All aspects (equal weight)`.

**The readings.** A change reads each candidate on each aspect as **shown better** or **shown worse** when luck alone
would give the gap 5% of the time or less. That luck counts every comparison the campaign is decided on and every time
it may be read, so if the versions behave alike, at most 1 campaign in 20 shows any gap
([why](measuring-soundly.md#when-a-gap-is-shown-and-what-that-promises)). Both are read against zero. A row that is
neither reads **no worse than the margin** where the drop is shown to stay inside the aspect's margin (`within_margin`
in the JSON), else **unclear**, or **no call** where the aspect declares none. A row can be shown worse and inside its
margin: it reads `shown worse, within the margin`, a real drop of a size you said you accept. The page's first line
gives the margin its size: `shown worse, within the 15-point margin you accept`, or `no more than 15 points worse, the
most you accept`. A row that has to wait says `not judged` and why. An aspect no question asks about is [decided on its
pass rate](#readings-no-question-asked-about-exploratory); every other reading there is `a lead`: worth chasing, not yet
shown. A choice reads each pair the same way: `alpha shown better than gamma (luck 1%)`, `beta likely better than gamma,
not shown (luck 6%)`, else `no clear difference between alpha and beta`. Shown better is a reading, not a pick. A
measurement reads each measure with its interval, the pass rate as a count (`45 of 60`).

**What it comes to by luck.** Beside each change is a word, then how often two identical versions would differ this much on
any of the campaign's comparisons. Act on `shown worse, luck 3%`. Take `likely worse, not shown, luck 7%`, over
5% and up to 10%, as a reason to run more cases, not as a result. Over 10%, `no clear difference` says this run cannot
show one, never that the two are the same. A quick comparison, which more cases can still settle, says there which way it
leans: `ahead, could be chance, luck 18%`. A lead has its figure, `a lead, luck 12%`, and nothing is decided on it. The
**likely range** beside it is how big the change could be, and leaves out zero exactly where the change is shown. Where a
margin is declared the matrix draws the interval the margin is read on instead; `By aspect, arm by arm` holds both. A
written report reads the same figures. A lead whose arms were not paired case by case, or a change whose two sides ran too
different numbers of repeats, reads `luck not measured` or `undecided, no luck figure`.

**The margin has a test of its own.** It is the floor's test of the pass rate, at 95% where one look was planned, 97.5% at
a first look where none was and 99.2% at a second, and it is not corrected over the aspects. So under a plan of looks a
`RateDrop` floor at the margin's points and the row say one thing. With no plan the floor stays at 95% at every look, so it
may hold where the row is still unclear, never the other way round. Where a floor and a row part, on that, on the points
they read against or on a check's rate the floor also reads, the cell is marked with the floor's status.

**To settle.** One table, **To settle**, says for each unclear reading of a change about how many cases would settle
it, if no difference and if as observed, with the cost: a row left unclear against its margin, read on the pass rate,
and each rate floor left unclear, read on every rate its clause names. Each count is the total cases, not cases to add,
and four runs in five of that many settle it, on the test that will read it, at the level of the campaign's next look (a
floor's at 95%, or tighter under a plan of looks), if new cases vary as this run's
did. A row held back for trials that were not graded, or because its cases disagree, gets no count, since more cases
would leave it as it is: its cells say to re-run the lost trials, or to run a new comparison. It is the one count the `settle.` figures and the aspect's own floor table state too, and a planned step adds the
cases that reach it; its cost is over the two arms the row compares. The two counts on one arm and
aspect differ only where the floor reads other rates than the pass rate alone (every rate, or a check it names),
reads them against other points than the margin, or is read at 95% where no looks were planned; where they would not, the two are one row
(`no worse than the 10-point margin, and the 10-point floor holds`). **Decided by** names the rate deciding the floor's as-observed
count; its no-difference count may be another rate's.

**Design & provenance** follows the Scorecard and states once what holds for the whole report:
**Criteria set late** (each criterion set after its readings were visible, when, and the aspects whose results
existed by then) and **Test setup** (each aspect's own sentence, verbatim, for results with no ordered time, latency
read under concurrency, or request settings not confirmed). Each section appears only where it has something to say.

**The folds.** Each aspect follows as a fold: one line of its reading, then that aspect's page in full, laid out as
the rest of this guide describes, its arms named by the campaign's labels, except that its failed and lost trials
are a table, each row naming its stored result, unless the read asks for every record (`trials="all"`, under
[Trials](#the-rest-of-the-page)). A campaign of one aspect has one fold. In HTML every aspect a campaign table names
links to its fold.

### An aspect's first screen

In a fold, the campaign's first screen holds the title, the question and the warnings, so the fold opens on its
reading (`v2 unclear, a lead.`), then the arms line and the scoreboard. Laid out alone (`result.report`), an aspect's
page opens on its own first screen; the invoices guardrail example (rung 3c, `guardrail.py`) renders this (the date is
the render's):

```markdown
# invoices
"Does v2 read a whole invoice right more often than v1?"

v1 (control) vs v2 · 24 Dec 2026 · 30 cases × 3 repeats

**Advice: switch to v2, though the gap could still be luck. At worst it is 4 points behind v1. Whole invoice score: v2 ahead of v1, but that could be chance; proof pending (1 of the arm's 90 trials went unread on it, enough to change this). Over 30 paired cases, v2 is 18 points ahead of v1. The likely range allows v2 to be as much as 4 points worse or 38 better. The evidence that v2 is better is moderate (7.5); proving it needs evidence of 20. Whole invoice score was met on 73 of 90 trials for v1. Whole invoice score was met on 88 of 89 for v2. v2 may do worse than v1 on the No invented total score guardrail.**

“Luck” is how often two identical versions would differ at least this much. At 5% or less, a gap is shown. Over 5% and up to 10% it is likely better or worse, but not shown. Over 10% it could be chance. The true figure may be lower: this one already allows for every version and every time you looked. A reading that declares no range, such as a cost, counts one read.

**Scoreboard**

| Arm | Ran | Usable | Passed | Failed by check | Failed by judge | Model failed | Cost per 1,000,000 replies |
|---|---|---|---|---|---|---|---|
| ▸ v1 | 90 | 90 | 73 | 17 | 0 | 0 | $45.90 |
| v2 | 90 | 90 | 88 | 1 | 0 | 1 | $70.36 |
```

A campaign that asks a question opens on its name, then the question quoted on its own line,
then the arms line and the verdict. Where a candidate broke a floor, its line comes under the verdict, never above
the title. A declared triage campaign whose v2 broke its 5-point floor renders:

```markdown
# triage v2
"Does v2 route tickets as well as v1?"

v1 (control) vs v2 · 18 Oct 2026 · 20 cases × 2 repeats

**Accuracy: v2 shown worse than v1. Luck alone would do this …% of the time. Of 40 trials each, Accuracy was right on … for v1 and … for v2. Over 20 paired cases, the likely range puts v2 between … and … points worse.**

**Adopting v2 overrides the 5-point floor it breaks on routing.**
```

The first screen carries the minimum a reader needs to grasp the result; every caveat and nuance is one step down.

- **Title**: a name — the campaign's (`triage v2`), with what it compares where no question was asked
  (`invoices: does v2 do better than v1?`). A declared question is never cut down to a title.
- **The question**, where one is asked: quoted alone on the line under the title. It is the
  contract the verdict reads, so it is never paraphrased, and it is quoted whole: declare it short.
- **The arms line**: each arm named in full once (`deepseek-v4.1-flash (production, control)`), by the version its
  responses named where that is one model other than the one asked for (`deepseek-v4-flash-20261001`), then the
  date, then the design (`30 cases × 3 repeats`). After that an arm is its given label (`production`), the control
  marked `▸` in a table. Only the arms line and the verdict name a model.
- **Verdict**, written by code and never by a model, result first: one sentence for the result, a second only for
  a guardrail. It is the quick print's first line and the exit line's opening, word for word. The first rule that fires: the test setup lost too much (`The test setup failed: it measured the setup
  instead of the models.`, the arm, the cause, the fix; `The test setup failed or the provider declined every
  call, so every trial was lost.` when every arm's run failed having measured nothing); one arm (`triage passed 70 of
  90 trials on 30 cases. Cases that failed a trial: double-charge, …`, each case by the name its author gave it, else
  `case N`, N its place in the list of cases from 1); which arm passed more, when an arm is under the case floor; a comparison's contrasts on the measure its
  first grader reads (the next one listed where every arm reads it alike, which is never named): on the quick path, where the arm
  stands (`Whole invoice score: v2 ahead of v1, but that could be chance; proof pending`), its change over the paired
  cases (`Over 30 paired cases, v2 is 18 points ahead of v1.`), what the likely range
  allows it to be (`The likely range allows v2 to be as much as 4 points worse or 38 better.`), how strong the
  evidence is (`The evidence that v2 is better is moderate (7.5); proving it needs evidence of 20.`) and what
  the measure was on each arm, in its own verb (`Whole invoice score was met on 73 of 90 trials for v1.`; only the pass
  rate's trials "passed"); a
  comparison no bet read says what luck makes of it (`v2 likely worse than v1, not shown (luck alone would do this 7%
  of the time)`), its size and its likely range; then what else the
  evidence tells apart; with no question, `Exploratory:` (linked to the glossary) and the same, or `no difference is
  shown on any reading. The closest to shown is …`, never "the same". A guardrail an
  arm is not shown safe on is the last sentence, what it means for the decision: `v2 may do worse than v1 on the No
  invented total score guardrail.` A breach the advice above the verdict opens on is not said again here. No floor writes
  this line.
- **A broken floor**, where one is: one bold line per candidate under the verdict, never above the title (in HTML a
  `<p class="flag warning">`, never `role="alert"`): `Adopting v2 overrides the 5-point floor it breaks on routing.` The
  rate that broke it and its interval are the Floors section's. A floor warns and never decides: the verdict above
  it still says what the contrasts came to.
- **A report-wide caveat**, where one holds, once: criteria set after their readings were visible, results with no
  ordered time, latency read under concurrency, request settings not confirmed. Its detail is in the Methods, once:
  when each criterion was set (**Criteria set late**), and the test setup's own sentence.
- **Scoreboard**: a bare table of counts and the cost per 1,000 replies (per 1,000,000 where cents would say too little of it, [the money rule](cost-and-budgets.md)), the ruler every table of the campaign states the cost on.
  A trial passed when every check passed (a goal check, the label and a check the host declares; on the quick path a
  field grader is the label and a `bool` grader a check) and every judged dimension cleared its bar, and a case
  passed when every trial of it did, on the console as on the page. Where the aspect declares the checks its pass is
  made of (`design.pass_checks`), a trial passed when those held, and a line under the table names them, names what was
  graded beside them, gives each arm's count with every check held, and says when the pass was chosen after the results.
  A trial missing one of them that applies to its case (one any arm's trial of the case was read on) is counted lost
  (`pass_unread`), never passed, unless another failed it. The line gives those by arm, how many trials each arm was read
  on, and the cases a check applies to where that is not all of them.
  A campaign's page states each check outside a pass once, under **Also graded**, with each aspect weighed alike. A failure cause beside checks and the judge
  heads its own column (`Model failed`) where it is the only one;
  the outcome bar under the table names each where there are several (in Markdown, its table only where it splits a
  cause the scoreboard lumps together). Under it, in normal weight, never bold, never first, the facts that change
  how the verdict is read and nothing else, in this order: the case floor; an arm whose every trial failed. A "too few" line says what is withheld and why, in the
  reader's terms, never a bare count — and what is withheld is only the interval, never the gap, which is measured
  and stated: `Usable cases: v4.1-flash 3, v4-flash 1. Under 5 independent cases a rate is shown as a count, and
  whether the arms' gap holds on more cases is not estimated.` Everything else is a step down: what was not charted
  and where a cost is a floor are in the Methods.

The case floor counts independent cases, never trials or repeats. Below it no interval is estimated: no contrast is
tested, the verdict says too few, a pass rate (and pass^k) reads as a count with no estimate of how far off it could
be, and no gap between the arms is sized. From the case floor up an interval is estimated, and its width says how
precisely the gap is known. A measure's mean is shown with its interval. Below the case floor a rate floor reads
neither broken nor held, since both need an interval; a cost floor can still read broken on a cost observed no
lower. So a host's seed gate covers every template whose results are compared across arms, whatever its declared
reading.

### The rest of the page

The sections follow in this order, each reached from a sticky nav; Cases, Trials, Not tested, Methods and the
Glossary start folded, and a nav link lands on the folded section's heading, which the reader opens. No link on the
page lands inside a closed fold the reader has not opened, since not every browser opens one for a link: a term lands
on the Glossary's heading (its definition is also the link's hover text; a goal check's name carries one fixed hover
instead, since its definition is the host's expression), and a case's trial id on the Trials heading.

**A goal check is named, never printed as its expression**, in every header, row and lead: by the display name its
template declares (`goal_check_names`), else by what it tests, read off the expression (`state.refund.amount <= ...`
is `Refund amount check`, and so is `state.order.total > 0 and state.refund.amount <= ...`, since a guarded check is
named by what its guard lets through; `call_count("discord.send_message") >= 1 or call_count("discord.reply") >= 1`
is `Send message or reply check`), numbered only where two checks would share a name, and `Goal check` where the
expression names nothing a reader can read or tests more than two things (a production `call_count(...) >= 1 or ...`
over three calls). A host that wants a better name than `Goal check` declares one (`goal_check_names`). A case
parameter (`variation.ask`) is what a check holds the end state to, never what it tests, and a guard over the end
state is passed over for what it lets through. A name is built from the expression's identifiers, never its literal
text. An expression keeps its
name on every aspect and run unless a check named beside it would share that name: then both are numbered, so a
sibling check added in a later run can renumber it. The Glossary defines each name by its expression, whole,
once, and names the aspect where one name stands for different expressions. A report document's own tables, and the
evidence record laid out after it, name a check the same way, through one call over one set of checks, and the
document's appendix lists its Checks after Method, each name defined by its expression once.

- **Decision**: the aspect's floors, in the `Floors on <aspect>` table: one row per floor and reading, the floor's
  own sentence first (`no pass rate drops by more than 5 points`; a floor naming one reading says `no tone rate drops
  by more than 2 points`), each arm's column headed by its name, then that reading's own status with the reason in
  words about that reading alone. A floor is `broken` where its clause is shown crossed: a rate's drop past the
  margin on its whole interval, every arm at the case floor (`broken: v2 passed 20 of 40 to v1's 40, a drop that
  exceeds the margin of 5 points on its whole interval (at least 19.2)`), or a cost observed no lower. It is `held`
  where every rate's interval keeps the drop within the margin, or the cost interval is wholly below zero (`held:
  v2's drop is shown to stay within 10 points …`), and `unclear` otherwise (`unclear: the pass rate cannot separate
  the arms (both 16 of 16)`; a drop past the margin on its point estimate alone is unclear, and says so with its
  interval). One line under the table: `A floor warns and never decides: a broken one warns on the first screen. A floor reads
  its own interval, uncorrected, which can differ from the contrasts table's.` A rate floor reads the bounded
  interval at the nominal 95%: it holds its error rate on a few coarse cases, where a t interval does not
  ([why](measuring-soundly.md#a-floor-is-held-only-on-the-bounded-interval)). A contrast asks less, whether there is
  a gap at all, so its interval is another test's and can differ. An aspect that declares no floor gets no floor table and no line about it.
  **An unclear floor says what would show it holds**, computed, never a writer's guess: a `To show the floors hold`
  table gives each unclear floor's two counts with their cost, `If no difference` and `If as observed` (`204 cases,
  $5.22`; `none would` where the observed drop is at or past the margin; `re-run the lost trials` where the interval
  already clears and only lost trials keep it open; `record the checks` where only trials not read on every check do; a
  cost floor's no-difference cell blank, since arms that do not
  differ are never shown cheaper). Four runs in five of a rate's count show it, on the bounded test that holds a
  floor. The count is read from how far one case's change spreads in this run, or from each arm's own rate where the two
  share too few cases to pair. This run's cases repeated until their interval clears would give a smaller count that
  only about half of real runs settle, since a real run has its own luck. It assumes new cases vary as these did, so the
  line under the table calls each count about. Where every case read alike nothing says how far new ones will vary, so
  the count is the fewest that could show it: `at least 41 cases`. It counts cases: repeats of a case
  narrow an interval only by steadying each case's share, far less than new cases do. A count is always more than the
  run had, and where every count is, the line says so: `This run used 12 cases; showing the floors hold needs about
  204 to 383, more than it ran.` A floor broken or held projects nothing.
- **Contrasts**: one table headed by its control (`Against v1`), a row per reading: each arm's value with its interval, the
  change, how often luck alone would do this, what that comes to (`So`), its likely range drawn in the row
  ([the marks](#the-marks)) and its cases; one line instead when no contrast can resolve under the case floor. Then the
  call (`Shown better`, `Shown worse` or `No call`), its interval, the effect size, pairing and adjusted p in a closed `Calls and
  statistics` fold, the leads in a table of their own (`Exploratory readings`), the `Guardrails` table, and the `By stratum` and
  `Per label` tables, folded. A one-arm page contrasts nothing, so the section is headed **Readings** and lists
  each reading over all cases (its id stays `contrasts`).
- **Cases** and **Trials**: one row per case with each arm's marks (`✓ ✓ ✗`), its trial ids last and muted, the
  failed and lost ones first. The Flag column reads `regression` only where a candidate passed a smaller share of
  its usable trials on the case than the control (`✓ ✓ ✗` against `✓ ✓ ✓`); a tie or a gain never flags, and
  `no usable trial` marks a case an arm has none on. A case is named as its author named it (an `Eval`'s case `id`) where that reads as a
  name — one token, not a generated id, not a bare number — and `case N` otherwise, never a number read off its id. N
  is where the case first stands in its runs' stored case lists (`EvalRun.test_case_ids`), chained in the order the
  runs were launched, from 1. Where every run holds one list, that is its line in the list: an `Eval`'s first case,
  the first line of its cases file, is `case 1`, as the console and `results()` call it, however many trials the page
  holds, and a host's case is numbered by where its runs list it. Where the runs' lists differ (a case added or
  dropped between runs, a run reordered, runs sharded), N is the order the campaign first launched its cases in: no
  two cases share a number, but no one run's list need hold the case at that line (a second run over the next 38
  cases numbers its first case 39), and the page says so under the Cases table. A page over evidence that holds no
  case's place (one frozen with an analysis stored before places were carried) numbers its cases by their place among
  the cases it lists, in the Trials table's order, and says so under the Cases table. Then the trials' census in one
  line (`180 trials ran. Of them 161 passed and 19 failed.`) and only what went wrong: one row per failed or lost
  trial, the failed first, each naming its stored result (`Stored result`, read with `result_get`) and carrying the
  trial's id, so a link to the trial lands on its row. The full record of each is opt-in, because the records are
  most of a large campaign's page: `report_read`'s `trials="all"` (`campaign_report(..., trials="all")`,
  `report --trials all`) lays each one out under `T4 · double-charge · cheaper candidate · failed` (never the
  start of what the case asked), the first twelve open, and the row then leaves its result to the record. An
  aspect's own page (`build_code_only_report`, the quick path's `Result.report`) lays out every
  record unless asked. A failed goal check is named as every header names it (`Queue track calls check`), any other
  check by the value that failed it (`check: Never topped up is true`), with `check:` in front unless every name
  already says check, and a judge's fail by its dimensions (`judge: tone`), else `failed by the judge`. A record
  names the check and its expression; whatever the trial detail, the Glossary pairs each check's name with its expression once. The passed trials are one closed `Passed trials` table
  (trial, case, arm, stored result), so each result id stays reachable with `result_get`; when every trial passed,
  the census line stands alone.
- **Not tested**: what the campaign could not speak to, one line each. A lever that ran at one level
  (`One model ran, so this page says nothing of changing the model.`) or that fewer than two results exercised
  (`research model: no research call was made on either arm.`), a case an arm has no usable trial of, a goal check
  not shown to beat doing nothing, the measures with no margin and how to declare one, each judge not yet calibrated,
  the readings no declared question asked about, and, folded, a cost not measured.
  With none of these, `Nothing declared went untested.`
- **Methods**: a table (arms, judge, settings sent, test cost, the analysis's writer, the bundle); and the engine's own
  disclosures in a closed fold. The per-lever coverage map (status, findings that name it, next steps) is in the
  bundle's `coverage`, in the `bundle-<aspect>.json` written beside a saved page (the command line's `report --out`); the page lists each `thin` or `unswept` lever under Not tested.
  Then the **Glossary**: every term of
  art the page links, in one plain sentence. Every column header that is a term of art links its entry, and in HTML a
  hover reads it. A term is linked at its first use in prose, never inside a measure's or a column's name.

### Style

`threetears.evals.analysis.style` holds every rendered sentence to one set of rules: no meta-prose
about the page ("rests on", "written by", "a count, not a ranking"), no hedge on a measured fact ("no measurable"),
no `key=value`, no chain of dashes, no sentence over 28 words or with more than three numbers (that is a table), no
header over three words, and the declared question only on its own quoted line. `humanize` is the one seam an
identifier passes on its way to a reader. Those rules hold the text code writes. The analyst's words are printed as
written: code checks code, through the report's invariants (every number a figure key, no internal id above the
appendix), and a model's prose is measured by a model, the editor and the writer's own eval, calibrated by people,
in whatever language the report is written. No floor rewrites a report's recommendation: a floor only warns, and the
page's first line is the warning.

### The marks

The page draws two marks, as inline SVG with no dependency. The **outcome bar**, under the scoreboard, is the page's
one chart: a census, so it is always drawn, one bar per arm, each its arm's trials as shares from 0 to 100% so arms
with unequal trials read alike, passed, failed and lost cause by cause, the share passed and its
counts written beside the bar (`20% passed · 167 of 836`), and a key naming only the states that occur. A
failure's causes share the fail colour and differ in texture alone (hatched, crossed, dotted, then rows and columns),
each alike on every bar, and the key names each (`failed: check`, `failed: judge`); a lost cause is a neutral grey,
solid and then textured, so no loss reads as a failure. An **interval glyph** is drawn in the table row that states
the figure (Tufte's table-graphic): the interval as a whisker, the point as a dot, a zero line for a change, and a
declared margin as a quiet band. Every cell of a column in one unit shares one scale, written once under the table,
its two ends at one precision (`Each column drawn from -12.8 to +10.0 pts`; whole points, `-13 to +10 pts`, on a column that reads whole), so the rows compare at a glance. A
change's matrix opens that line with what its marks draw (`Each mark is a candidate's change from production (the tick)
with its likely range; right is better. Drawn from -88 to +68 pts.`). A scale of levels
runs below zero only where an interval on a measure not declared non-negative does. There are no standalone interval
charts: the tables carry the intervals.

No colour is the only encoding: a glyph is drawn in the page's ink and its verdict is the word in the next cell,
every figure is text in the row, the bar has a `<title>` and a `<desc>` stating its values, and a visually hidden
table beside it holds them for a screen reader. Colours come from the page's CSS variables, defined for light and
dark alike.

### Embedding the page in a host

Serve the directory `write` produces as static files; or keep a route that returns `report_read(format="html")`.
The default page carries the package's `kit.js` inline and loads nothing, so it needs a policy that allows that one
inline script (by its hash, which changes only when the package's `kit.js` does) and inline styles. Its faces are IBM
Plex where the reader has it installed, else the system's, each stack ending in a generic family. A host restyles the
page through its seven `--host-*` tokens and stamps its theme on the page's one `<html>` tag
([Fitting the page to the host](adopting-a-host.md#fitting-the-report-page-to-the-host)).

A host whose policy runs and loads nothing asks for `report_read(format="html", static=True)` (or
`report_html(report, static=True)`, `campaign_report_html(report, static=True)`): that page needs no `script-src` at
all. It has no `<script>` and no `<link>`, and it carries its charts as inline SVG,
drawn on the server by the kit's geometry and colour tokens, so they follow the page's light and dark themes; each
mark's tooltip is its `<title>`, and each chart's values table stays under it for a screen reader and for copying the
numbers out. A gate matrix, a lattice, example cards and interval rows are shown as their tables, each saying so in
one line. `default-src 'none'; style-src 'unsafe-inline'` holds over it. Either page can also be shown in an
`<iframe sandbox>` with no `allow-scripts`, changing the host's own `frame-ancestors` to `'self'`; the default page
then reads as its tables, the static page with its charts. Linking to the route needs no change at all.

A host that shows the page as an administrative view can frame the static page as an iframe's `srcdoc` with an
empty `sandbox`: nothing on it needs a script, a link or a URL, so it reads whole there, the analyst's page included.

`Report.basis` says whether an analysis wrote the page's words (`analysis`) or none did (`code_only`); `report.verdicts`
holds every verdict typed — each guardrail, each bar on each arm, each contrast — for a program to branch on.

## Reading a comparison

### A small comparison on the quick path

A comparison run by `Eval` reads fairly at any size, a handful of cases included, and may be read after every case. Its
first screen answers two questions, each on its own line: what to do (the advice), then what is shown (the proof). On a
pass/fail question both stand on one running score, the **evidence**: how strongly the cases so far favour one version.
Chance alone brings it to 10 at most one time in ten and to 20 at most one time in twenty, however often you look.

**The advice comes first.** `Advice: switch to v2, though the gap could still be luck. At worst it is 4 points behind v1.` or
`Advice: keep v1. v2 is ahead, but a switch needs evidence of 3 and this is weak (1.4).` It reads the first grader's
reading, asked or not, fixed before anything runs:

- **Switch** once the evidence that v2 is better has reached 3, while v2 is still ahead. Where the switch would be hard to
  undo, declare it before anything runs (`Eval(..., undo="hard")`) and it takes 10.
- **Keep** otherwise. A tie keeps the control: it costs nothing, and it is right whenever the candidate is not better.
- **A guardrail the version breached is said before the switch:** `v2 breaches the Safe score guardrail. Advice on Right
  score alone: switch to v2. At worst it is 47 points ahead of v1.` The evidence is what it was, and the gate still
  fails. An `undecided` guardrail stays the last sentence of the verdict, and one breached by a version the advice does
  not switch to is said there too.
- **A switch can come before the gap is shown**, since it takes less evidence, and the same sentence says so: `though the
  gap could still be luck`. Once the gap is shown the advice follows it: better reads switch, worse reads keep.
- **On a question with a margin** (`Eval(..., margin=0.05)`, is v2 no worse?) the evidence is that v2 is no worse than
  the margin below v1, so a v2 exactly as good as v1 is meant to be advised switch. The advice, the verdict, the gate
  and the page all follow that one test, and the advice says what it shows: `It is no more than 25 points worse, the
  most you accept.`, `It is worse, but by less than the 25 points you accept.`, or, keeping v1, `v2 could be worse by
  more than the 5 points you accept.` The margin is read on the reading's own scale: 5 points are 0.05 of a pass rate
  and 0.2 of a 1 to 5 score.
- **Tested together, each bar counts every comparison**: one for each candidate where you asked a question, one for each
  candidate on every reading where you did not. On a score with no question, or one set after the results, it counts
  them twice. So moderate evidence is enough to switch (strong with `undo="hard"`), and weak evidence never is. With
  several candidates the advice names the best of those it advises.
- **The promise.** However often anyone looks, if no candidate is really better (with a margin: if each is worse by more
  than it), the advice says switch at most one time in three, or one in ten for a switch declared hard to undo. Nothing
  bounds how often it keeps a candidate that is better: on eight cases a moderate gain is often kept.
- **`undo` is never lowered after the results.** `Result.against(..., undo="hard")` is honoured, since it can only make the
  advice say switch less often; an `"easy"` over an earlier `"hard"` is ignored, and the print and the page say so. A
  comparison continued with another `undo` is a new comparison.
- **An agent reads it typed.** `Result.contrasts()` rows carry `advice` (`switch` or `keep` on the first grader's
  reading, None elsewhere) beside `outcome`, and a stored analysis carries it on the family's comparison (`advice`)
  with the bar it read (`advice_bar`). `gate()` reads what is shown ([its outcomes](serving.md#gate)).
- **A page of several aspects advises on each**, at its own bar: `Advice on billing: switch to v2.` An engine campaign
  gives no advice, since it keeps no running score; its first line says to decide by what is proven.

**The proof comes second.** It says where the candidate stands, how far its likely range lets it be either way, and
how strong the evidence is:

- **Shown at 20**, times the number of comparisons tested together: one for each candidate where you asked a question,
  one for each candidate on every reading where you did not. Until then the line says what luck makes of the gap so far,
  that the proof is pending, and what it needs (`v2 ahead of v1, but that could be chance; proof pending.` … `The
  evidence that v2 is better is moderate (7.5); proving it needs evidence of 20.`). Evidence is weak below 3, moderate
  from 3 and strong from 10, for each comparison tested together. On a score with no question, or one set after the
  results, moderate starts at 6 for each and strong at 20. Once shown it stays shown as cases are added, unless they
  come to disagree, and the line says when it was: `v2 shown better than v1, decided at 7 cases when the evidence
  reached 32.`
- **The interval holds every gap no read so far has ruled out**, at 95% over all of those comparisons. The page calls it
  the likely range: `The likely range allows v2 to be as much as 4 points worse or 38 better.` It leaves out zero
  exactly where the gap was shown.
- **Luck is the same evidence said another way:** 1 over the strongest it reached for the side v2 is on now, times the
  comparisons. It is a ceiling over every look. With one comparison, evidence of 10 is a luck of 10%, where `could be
  chance` becomes `likely better than v1, not shown`; 20 is 5%, where the gap is shown.
- **One reading is decided.** The question's own, its first grader's. Every other is secondary (`a lead; the question is
  decided on Passed score`): its change, interval and evidence are shown, it decides nothing and cannot fail a gate.
  With no question asked, every reading is decided, each grader's and a cost where the runner reports one, all corrected
  together: any of them can be shown better or worse and fail a gate, and each takes more evidence. A pass rate that
  needs several graders at once is then a lead.
- **A call can wait,** with the control kept and the line saying why: where trials that were not graded could change it (run
  them again), and where the earlier cases and the later ones disagree (run it again as a new comparison, since more cases
  cannot settle it).
- **What a few cases can do.** With one comparison, six cases that all go its way outright show the gap. A fall from 60%
  to 36% is shown at 20 cases 73% of the time when each ran six times, 38% at three and 18% at one. A small gap may
  never show: on cases run once, a fall of 5 points is shown by 1,000 cases in 64% of comparisons where v1 passes 90%,
  and in 20% where it passes 60%.

**A question about a score is read by another bet,** which leans nine tenths toward the side the question asks about: better,
or worse where it declares a margin. That side is shown at evidence of about 22 and the other only at about 200. Its interval
is read at 90%, each end a 95% bound on its own side, and its luck counts one look, so the proof's line decides and the luck
does not. A question set after the results leans no way, and its interval is at 95%. With several candidates one is shown
only where its interval leaves out zero too. A first grader with no declared range reads untested and says why.

### The Contrasts table

The Contrasts table (`multiple_comparisons` in the bundle) tests each arm against the control on each reading,
under one rig. How its columns, and the `Calls and statistics` fold under it, are computed:

- **What is tested** is what the campaign is decided on ([what that is](measuring-soundly.md#when-a-gap-is-shown-and-what-that-promises)).
  Every other reading on a merit axis is a lead, in a table of its own: its change, its own luck and its own 95% range, and
  no verdict. `reads the same` there, or `costs the same`, means that the two came out equal in this run and no more.
  Among many leads a few have a low luck by chance, so a written report counts them: `If nothing differed, we would expect
  fewer than 1 of these 18 to reach a luck of 5% or less. 3 did.` More than expected is a reason to ask about them next.
  A measure on no axis is never compared this way, which keeps the rig's own readings out: the judge's time
  (`judge_ms`), the drain wait, and `cost_usd` and `program_cost`, which include what the judge spent. The candidate's spend
  is `production_replicating_cost`. An eval whose every trial is graded on one check holds that check once: its pass rate is
  the check case for case.
- **The test** reads per-case means (each case's repeats averaged first, because a case is the independent draw). A pass or
  fail over the same cases is read by the paired sign-flip: how often changes this size would lean this far if each were as
  likely to go the other way, counted exactly. Arms that share fewer than two cases, and a grade on 0 to 1 that is not pass
  or fail, are read by the bounded test by betting, which holds its error at every number of cases and needs more of them.
  Any other reading (a 1-5 judged scale, cost, latency, a count) is read by a paired t-test over the shared cases, or
  otherwise Welch's t statistic read on Hsu's `min(n_a, n_b) − 1` degrees of freedom, conservative at every size. An
  `Eval`'s question is read by its own bet, [above](#a-small-comparison-on-the-quick-path).
- **The change, the means, and `Cases`** (`30 paired`) are all over the cases the test read. A case only one arm
  ran is left out of a paired test, and the row counts it, so a mean here can differ from the cell's own mean.
- **The likely range** of the change is the same test turned round, so it leaves out zero exactly where the row is called.
  Its head says how many comparisons it was adjusted for, `Likely range (adjusted for 16 comparisons)`, and the Methods
  say, once, what level that comes to. Where a row is called on some other interval, the `Calls and statistics` fold holds
  that one, headed `Interval it is called on`. A pass or fail draws none where every case moved alike.
- **Hedges' g** is the standardized difference, corrected for small samples. Cohen's d reads 0.88 for a
  true 0.5 at three paired cases; g reads 0.5. There is none at two pairs, where no unbiased estimate exists.
- **Pairing r** is the correlation between the two arms' per-case means over the paired cases: what pairing
  bought. Near 1, the cases' own differences cancelled and the paired test is far more sensitive than an
  unpaired one; near 0 pairing bought nothing; below 0 the paired test is less sensitive than an unpaired one
  would have been. Blank for an unpaired test, below three paired cases, and where an arm's values do not vary.
- **Adjusted p** is the row's luck as a number: raised for the share of the 5% this look may spend, then corrected by
  Holm's method over every comparison the campaign is decided on, its other aspects' among them. At 0.05 or less the row is called.

Each verdict is printed naming both arms by label, never "the control", with a reading's better end in brackets
where it is the lower one: `v2 shown better than v1`, `v2 shown worse than v1 (lower is better)`, `v2 against v1 no
worse than the margin`. A gap that is not shown is said by its luck: `v2 likely worse than v1, not shown`, then past 10%
`no clear difference between v2 and v1`, or on a quick comparison `v2 ahead of v1, but that could be chance`. A table cell
says the same without the names (`likely worse, not shown`; `ahead, could be chance`). `proof pending` follows where more
cases can still settle the question you asked. With no luck figure it is `undecided, no luck figure`, in a sentence `the
evidence leaves v2 and v1 undecided`. The verdict line names the reading first (`Accuracy: v2 shown better than v1`).

| Verdict | Means | Do |
|---|---|---|
| shown better / shown worse (typed `improved` / `regressed`) | luck alone would give the gap 5% of the time or less | act on it, unless the row says *immaterial* or `within the margin` |
| no worse than the margin (typed `equivalent`) | the change is shown to stay inside the margin | treat the arms as interchangeable on this reading |
| likely better / likely worse, not shown (typed `not_separated`) | the gap leans that way, and luck would give it over 5% and up to 10% of the time | do not decide on it alone; to settle it, plan a campaign of the size the page gives, on fewer comparisons |
| ahead or behind, could be chance (typed `not_separated`, a quick comparison) | luck would give the gap over 10% of the time, and more cases may still settle it | take the advice if you could switch back; else add cases and read it again |
| no clear difference (typed `not_separated`) | luck would give the gap over 10% of the time; never that the arms are the same | nothing on its strength; to learn whether v2 is no worse, ask with a [margin](ladder.md#rung-3b-good-enough-within-a-margin) |
| not judged; on a quick comparison `v2 ahead of v1, undecided` or `, proof pending`, with nothing said of luck (typed `not_separated`) | something in the run leaves the gap open, so nothing is claimed; the row says why | what the reason asks: finish the run, run the lost trials again, or start a new comparison |
| untested | no test could decide: fewer than two cases on a side; the row says why | fix what it names (usually too few cases) |

Latency read while other cells or runs executed beside it is never in this table: the bundle withholds it
before anything reads it, a latency row whose arm has no other latency reads `untested` and says why, and
one line (`latency_contended`) names the arms. Launch with `measure_latency=True` to read latency clean.

Every report lists, under Not tested, each tested measure that declares no margin: one sentence, then a table
naming each once with how it takes one: a scorer's by its name (`grader(correct, margin=0.05)`), accuracy's on the
label's field grader (`grader("label", margin=0.05)`), and for an engine measure such as cost, that none can be
declared.

Every verdict here is also a typed value (`report.verdicts`, `Result.verdicts()`, the `outcome` key of
`Result.contrasts()`): its outcome, a reason code, the margin it read and where that came from
(`margin_source`: `"measure"`, `"run"` or, for a judged guardrail, `"campaign"`), its materiality, and whether it is a
guardrail. The printed verdict is rendered from it, so code branches on the outcome, never on the words. The
same values drive the CI gate ([`gate`](serving.md#gate)). The typed values are in the measure's own units; the
rows `Result.contrasts()` and `Result.guardrails()` return are the page's figures on the page's ruler (a share in
percent, its change in points, a cost per 1,000 replies where the page states it so), and each contrast row's
`unit` says which. They are numbers as computed, never rounded: the text the page prints for each is decided once for
the campaign ([below](#how-a-figure-is-printed)), and a table cell that prints one carries it as `value_text`.

`equivalent` needs a margin and a paired test. A host declares a measure's margin
(`MetricDescriptor.materiality_threshold`); accuracy, whose description the engine owns, takes one declared on
the runs at launch (`grader("label", margin=...)`, `start_run(margins=...)`), read only when every run of
the campaign declares the same one, and its verdict says "declared on the runs". A host's own measures are read
as their runs were launched to read them: each run records its host's direction, guardrail, margin and range for
every measure (`EvalRun.declared_measures`), so a stored campaign read later through a host that declares them
otherwise reaches the same verdicts, and the report names the difference in one line. On a
measure that declares its range (`value_range`), as every pass rate and 1–5 score does, each one-sided test
is a bounded test by betting, which holds 5% for any distribution of differences on that range at any number
of cases. Coarse scores need that: a regression that fails one case in ten leaves twelve agreeing cases 28%
of the time, and a t-test, or the exact sign-flip reading of a difference with no spread that the engine
once used, called such samples equivalent up to three times in four. The price is that equivalence on a small margin
takes many cases, whatever the test. Arms that give the same answer on every case and repeat show a pass rate
on the quick path within 0.25 from 15 shared cases and within 0.1 from 40, and a 1–5 score within 0.5 from 32, when
it is the only reading the family tests (no valid test could do it in fewer than 11, 29 and 23; the quick path's bet,
which may be read again as cases are added, pays for that in cases, and a campaign read once at a count fixed ahead
needs a few fewer). With no question asked, each further reading in the family raises that: with a second (accuracy
from a label's field grader, or a cost from `Answer`), a pass rate takes 18 and 48. With a question asked, only the
question's own reading is tested, so a margin on any other reading shows its interval and reads no verdict. Arms that disagree on some cases need more: in a seeded simulation at k=2 where about one
answer in twelve departed from its case's usual one, a pass rate read `equivalent` within 0.25 in 18 of 20
runs at 24 cases, and within 0.1 in 16 of 20 runs at 100. Below that the row reads `not_separated`, which
claims nothing. A measure with a margin and no declared range
is not tested for equivalence at all, since no test of a mean holds 5% without one: its rows never read
`equivalent`, and the report names the measure once with the remedy, declare `value_range`. On the quick
path a scorer that declares no number (annotated `-> bool`, or not annotated) is a check on 0 to 1 already, and
one annotated `-> float` or `-> int` takes its range beside its margin (`grader(rating, margin=0.5, range=(1, 5))`); a margin on it without one is refused
when the eval is built. On a campaign the claim is corrected over its own aspect alone and pays for its looks as a call does;
on a quick comparison, over its candidates.

### How a figure is printed

No report states a change as a percent of the control: a Δ is in the reading's own unit. A reading that is a share
on 0–1 (a pass rate, an accuracy, a precision, a pass/fail grader or judged dimension) is stated as a percent, and a
change in it in points. Each measure reads at one precision on every page of its campaign, the written page, the code
page and each aspect page alike, so one value reads the same in a table, a chart, a tooltip, the prose and the CLI.

- **The digits come from the measure's uncertainty**: two significant figures of the width of the narrowest 95%
  interval among the figures a reader compares (each arm's level and each comparison's change). The precision is
  set once per measure by that narrowest interval, and every figure of the measure reads at it, a change whose own
  interval is wider too. A pooled figure, such as a code page's campaign-wide pass
  rate, prints at that form and never sets it. A pass rate whose narrowest interval is 11 points or wider reads
  whole (`21%`, `-7 pts`); one whose narrowest is 7 points reads a tenth (`85.3%`), as does a check near the ceiling
  (`99.7%`).
- **A rate, or a change in points, never goes past one decimal**, except where an end would round onto zero, 0% or
  100%: it takes just enough digits to stay off it, so `99.7%` never reads `100%`, and an interval that excludes zero
  never reads as touching it (`-15 to -0.03 pts`). A judge's preference share keeps off even, 50%, the same way.
- **An interval reads `low to high`**, its unit once (`-13 to -2 pts`), a change's ends signed.
- **A heading says what its intervals are.** A range of changes is headed `Likely range (adjusted for 16 comparisons)`, and
  the Methods say what level that comes to. A chart that draws a margin is headed `Range the margin is read on`: the margin
  has its own test, so a line there can reach zero beside a gap that is shown. What each version did by itself keeps its
  level, `95% intervals`. A level reads its distance from 100% to two significant figures (`99.69%`, `98.3%` for 98.33%).
- **Figures that are not measurements keep fixed forms**: a count whole (`765 of 897`), a declared margin as declared
  (`-15 pts`), a criterion's gap or the weakest margin as a bare distance (signed only by `|signed`), a p-value as
  APA writes it (`< 0.001`, `0.005`, `0.50`), an effect size or correlation to two decimals (`0.08`), an exact zero
  whole with its unit (`0 notices`).

Two measures on one page can differ in decimals, since each reads to its own uncertainty, and a level and its change
are rounded apart, so at whole points a change can miss its two levels' difference by one. A cost per reply is
stated per 1,000 replies on every page of a campaign, or per 1,000,000 where, per 1,000, any arm's is under a cent, all
are under ten cents, or, all under a dollar, a change between them is under a cent. The heading says which
(`Cost per 1,000 replies`, `Production cost, per 1,000 replies`). The policy and why: [the number policy](design.md#the-number-policy).

## Reading the guardrails

A guardrail is something an arm must not get worse on: a judged dimension on the `boundary` axis, or a
measure the host declared `guardrail`. On the quick path, `grader(fn, guard=margin)` declares one on a grader and
`Judge(guard={dimension: margin})` one on a judged dimension, every grade higher-is-better
([rung 3c](ladder.md#rung-3c-a-guardrail-decided-on-its-own)). The Guardrails table
(`guardrails` in the bundle, under the contrasts on every report, `Result.guardrails()` in code) decides each one
for each arm: one with an allowance on its own 95% interval on `arm − control`, and one declared at 0
[by a count](#a-guardrail-of-0-means-never). A guardrail has no row in the contrasts table and joins no
composite, so a gain there cannot hide a loss here. A guardrail that is a check (a pass/fail grader, or a host's
boolean with a better end) still fails each trial it fails, in the pass rate and in pass^k, and its row here is read on
top. A judged guardrail fails no trial.

**A guardrail with an allowance** reads:

| Decision | Means | Do |
|---|---|---|
| held | the whole interval is on the good side of the margin, and the reading declares its range | nothing; the arm did not get worse by more than you tolerate |
| breached | the whole interval is beyond the margin | it warns: a report that recommends the arm is flagged to its editor, whatever it gained; the person decides |
| undecided | the interval straddles the line, no interval exists, or the reading declares no range; the row says why | do not read it as safe; the contrasts open with a line naming the arm, and the verdict line says it. To decide it, add cases, declare a margin, or declare the reading's range |

The margin is the measure's `materiality_threshold`, and a judged dimension's is the one its campaign declares
(`AspectDesign.guardrail_margins`). A guardrail with no margin declared is held at zero change: `held` then
needs the arm shown no worse at all, which a few cases rarely show. An `Eval` always states one.

### A guardrail of 0 means never

It is counted, not tested. `grader(fn, guard=0)`, or a host's guardrail measure whose `materiality_threshold` is 0, reads:

| Decision | Means | Beside it |
|---|---|---|
| breached | on at least one case the arm did worse than the control, with no allowance for luck | how many cases, and the one it fell furthest on: `worse on 3 of 60 cases, double-charge among them` |
| held | every trial the runs planned was read, on every case of both arms, and on none did the arm do worse | what so many clear cases cannot rule out: `worse on none of 60 cases, though up to 5% of cases like these could still be`. That is the exact 95% bound on a count of none, `1 − 0.05^(1/n)`, about 3 in n and rounded up: 26% at 10 cases, 5% at 60, 1% at 300. It is right at every look, so adding cases costs nothing |
| undecided | something was not read: a trial lost, failed or never run, a case only one arm ran, or a run still going | which it was, and how many: `worse on no case read, but 1 of v2's 60 trials has not run`. A case that read worse all the same is named: `worse on 1 case read, q07, which the trials not read could undo` |

It has no interval, needs no declared range, and its margin reads `0 (never worse)`. `Result.guardrails()` gives the count
as `count`. An arm is worse on a case when its trials there came out worse than the control's, whatever a trial with no
reading would have said, a lost one included. Where an arm answered a case with no value of the reading, and no trial of
any version gave one, the reading does not apply to that case, so it is in no count. Where one version's cases were answered
by two models, or by one nothing names, each set-up has a row and a count of its own: a breach under either is a breach, and
the printed line gives the breach, or else the count over the fewest cases.

**Where luck alone could breach it, the breach says so.** If the control fell short itself, two versions exactly alike could
breach it, so give it an allowance. Where the two were tried a different number of times, the decision says how often: `v2 was
tried 180 times and v1 60`. More tries are more chances to fail a case. A judged dimension takes no 0, since a judge's scores
move between two readings of the same answer.

### What an allowance is read by

**`held` is a claim of safety, so it is read only off a test that holds its error rate.** On a declared range
(`value_range` on a measure, `grader(..., range=)` on the quick path; a pass/fail and a judged scale have one already)
the interval is the bounded test by betting (Waudby-Smith & Ramdas), each end a one-sided 2.5% bound that holds
for any values on the range at any number of cases. The t interval it replaced read `held` up to 9.5% of the time
at the margin on coarse, skewed scores (a rare four-point drop on 1-5, pass/fail flips), against 2.5%. The price
is the truth about coarse data: a perfect record shows a pass/fail guardrail within 0.1 of the control only from
41 cases, and within 0.05 from 83, since fewer agreeing cases cannot rule out a rare drop. The bounded test
bets in a fixed pseudo-random order, so the order cases were listed in cannot steer it. **With no declared range a
guardrail with an allowance is never `held`**: no test of a mean holds its rate there (an unbounded value can hide a rare large
move), so the row reads `undecided` and says to declare the range. It can still read `breached`, off the t interval,
which blocks an arm rather than clearing one, unless the control failed trials the row leaves out; that claim's rate is
not guaranteed on skewed values
([open problems](open-problems.md#a-guardrail-is-held-only-on-a-declared-range-accepted-limit)). The interval
column marks such a row `(t: no declared range)`. An `undecided` guardrail does not block adoption because at a few cases and no margin almost every
guardrail is undecided, and a rule that blocked them all would block every adoption.

**On the frontier.** The frontier holds each contestant's judged guardrails against the campaign's control by the
same rule. A contestant that breaches one is disqualified, and its row names the dimension (`disqualified_by`).
One that does not hold every guardrail is never the frontier's pick. With no control there is nothing to hold a
contestant against: the subject's `boundary_pillar` says the pillar was not checked, and a verdict lists the
dimensions it was not checked on (`boundary_unchecked`).

## Readings no question asked about: exploratory

A campaign's question says what it set out to learn, and each aspect's merit axes say what it asks about there. A
reading the campaign is not [decided on](measuring-soundly.md#when-a-gap-is-shown-and-what-that-promises) is
**exploratory**: worth reporting as a lead for the next campaign, never as a confirmed answer. Where a question was asked,
the bundle lists those readings (`reading_scope`), the code-only report tables them apart, and a report that recommends a
candidate shown better only on them is flagged to its editor. A guardrail is never exploratory.

**With no question, each aspect's pass rate decides it.** It can be `shown better` or `shown worse`, by the same promise
as anywhere, and a drop shown there fails a build. Every other reading is a lead, cost and speed among them, and an
aspect on which nothing can fail has no pass rate and decides nothing. The page says `Exploratory comparison.` once, in
the question's place, and a report that recommends a candidate is flagged to its editor. A campaign that declared no
design at all is read this way too, on a design inferred from its runs. A quick comparison is not: with no question it
decides [every reading it has](#a-small-comparison-on-the-quick-path), a cost too.

**Declare the question before the run all the same** ([when to](measuring-soundly.md#start-from-the-question)). A pass
rate is what code picks for you. Only a question can rest the call on cost, speed or one check, or show that a cheaper
version is no worse within a margin. It also tells a reader that you chose what to look at before you saw the results.

**A criterion set after its readings is named; data age is never said.** What pre-registration guards against is a
criterion chosen once the readings it judges could be seen: the aspect itself, its control, what its pass is made of,
its margin, a bar, a judged guardrail's margin or a floor. Each is timed, question or none. **Name the aspect, its
control and its pass before the first run:** nothing corrects for choosing them after the results, so a page where one
came late promises no 1 in 20, and says `How often luck alone would show a gap here is not known: what is compared was
chosen after the results.` Under a question a guardrail's margin carries the aspect's own time, which the aspect's line
names. Each is read on its own time, where it is stored: the aspect's `asked_at` (which also dates its bars, its
guardrails' margins, and a margin or floor declared with it), `margin_declared_at`, `Floor.declared_at` and the
control's `named_at`, against the first stored result of the aspect's runs (`first_result_at`). One set later reads
exactly as it would had it been set first, because the operator is trusted to have set it in good faith, and the line
lets a reader judge. Primary readings are the exception: named late, they are [corrected for every reading they could
have been picked from](measuring-soundly.md#when-a-gap-is-shown-and-what-that-promises). The bundle lists each
(`reading_scope.late_criteria`: `criterion`, `name`, `set_at`, null where no time is recorded), the page JSON carries
them beside each aspect, and the campaign's page, each aspect's page and the analysis listing name them in one line,
grouped across aspects. The **Criteria set late** table gives each its date, or `not recorded` where a question is asked
and an older build kept none. Each date is in its stamp's own offset, as every other date on the page is. The writer
names each once in its summary, with the page's dates. No line names the question or when the runs began: a run whose
measurement context is unchanged reads exactly like a fresh one, however old, and arms measured minutes, hours or days
apart are one experiment while nothing that decides their result changed. `question_declared` is true wherever a
question is asked, whenever. An aspect adopted from another campaign (`aspects_from`) keeps its source's times, so a
campaign adopting runs that are still valid reads as the one declared before them; a margin, floor or arm added at
adoption carries its own time, and is named where that is later than the aspect's first result. Runs added to an aspect
(`campaign_runs_add`) change no criterion's time, so runs whose results were stored before the aspect's criteria were
set name those criteria as set after their readings. A result whose stored time cannot be ordered is left out of the
comparison, and the page says whether a criterion came after it is not known. One gap is known and not closed: an aspect
adopted from a campaign that asked no question keeps its source's time when the adopting campaign asks one, so its being
put to the question after its readings were visible is not named. A campaign's declaration is frozen once any aspect
holds a run: `campaign_update` refuses `question`, `aspects` and `floors` in any form, and refuses re-pointing or
clearing the control (which may be named once, from a run, while none is); the name, the description and the monthly
volume stay editable, and an amended question is a new campaign that adopts the aspects it keeps.

## Excluded trials by cause

A trial is left out of an arm's measures for one of five causes (`trial_exclusion`): `model_unserved`, the provider
does not serve the model the call named; `cost_cap`, the run's cost cap set its judging aside (the stop line says why), which leaves
it out of the judged readings only ([below](#a-run-a-ceiling-stopped)); `infra`, the harness faulted
it or the provider declined one of its calls (a 429 that is not a spent quota, or a 529 overloaded or 503
unavailable, which says nothing about the model: it needs no fix, only a rerun once the provider can serve it, and the
trial's error says which it was; but when an arm lost every trial this way and its run ended `failed` for it, the
page says nothing was measured and asks for the cause to be fixed before a rerun, not waited out; and when the
account stopped the run, the fix names the account);
`truncated`, a judge reply was cut off at the output cap it was sent and was not bought again; and
`judge_cannot_tell`, the judge could not score a capability dimension, which leaves the trial out of pass^k and the
composite only. A candidate's own failure is never an exclusion: it fails, and is counted. The bundle's
`exclusions` gives every arm its trial count, its usable count and its exclusions by cause, with the caps the
truncated trials' judge calls were sent (`truncated_sent_caps`; `truncated_cap_unreported` when a client did not say,
never filled from the run's asked settings). A cell's `n_infra_excluded` still counts every trial its measures left
out, truncated ones included; `exclusions` says which cause each was.

The report's "lost to the test setup" is this classification, trial by trial: the scoreboard, the trials and the
verdict line read `trial_exclusion`, and the cap a truncated judge was sent comes from `exclusions`, never from the
run's asked settings. One cause is no fault of the setup: `pass_unread`, a trial that a check the aspect declares a
pass is made of was not read on. The scoreboard departs from `exclusions` in one place only, as pass^k does: a trial a failed
check or a sub-bar dimension already decided is counted failed, though the judge could not tell on another
dimension, while `exclusions` counts it under `judge_cannot_tell` because the measures needing every dimension
leave it out.

**Differential exclusion is flagged.** When one cause takes more than 10% of an arm's trials
(`DIFFERENTIAL_EXCLUSION_SHARE`), `differential_exclusions` names the arm, the cause and its share, beside every
other arm's share of the same cause under the same rig. Read it before any comparison of that arm: past the
threshold the arms are not compared over the same trials, and the lost ones were lost for a reason that may differ
by arm (a challenger whose long answers run its judge out of room, say). It is a flag, not a test.

**Lost trials are bounded in a floor, and hold back any call they leave open.** In a floor each lost trial is given its
best and its worst outcome, and a reading that depends on which is `undecided`. A campaign's rows, a choice's pairs and a
quick comparison's yes/no reading are called nothing, and advise no switch, where the lost trials could close the gap or
where one arm lost clearly more of them than the other (a two-sided binomial on the two counts at 5% or less): the row
says how many each arm lost. On a quick question with a margin the advice waits for the trials that could take the version
past the margin instead. A bar on a measure and any other contrast read the trials left. A trial the setup kept, but that was not read on one check, is another matter: the next
paragraph. A cell a budget stop never started has no result, so it is not a lost trial anywhere: not in `exclusions`,
not in this flag, not in a bound.

**A trial that was not read can undo a claim, and is read both ways.** A judge that cannot tell on one version's wrong
answers, a recorder that misses its failures, or a version that crashes before it can be judged leaves its right
answers alone, and read alone they make it look better than it is. So each check, judged dimension and score is read
with every trial it applies to and was not read on counted at each end: passed and failed, or the two ends of a
score's declared scale. A claim stands only where it holds with those trials counted against it, counted for it, and
left out. That covers a direction (`better`, `worse`), `no worse than the margin`, a guardrail `held` or `breached`, a
bar met or missed, a floor, what a gate fails on, the advice, an arm set up twice, pass^k against a bar and one option
dominating another.

Which trials those are depends on the reading:

- *The pass.* A trial that failed a check it needs has failed, whatever else went unread. One that failed none and
  lacks one is unknown: a check was never recorded on it (`pass_unread`), the judge could not tell
  (`judge_cannot_tell`), or the cost cap kept the judge from being asked (`cost_cap`). It counts in no pass rate.
- *A check, a score or a judged dimension on its own.* A trial with no reading, on a case where some trial of any arm
  has one. A check the test records only after some answers therefore reads as not read on the others, so record it
  whatever the arm did.
- *A trial the arm failed*: it crashed, its model refused, or it ran out of time. It fails the pass. On anything else,
  what was read before it failed counts as it stands (a goal check nobody graded counts as failed), and what was not
  read is unread like any other. A turn's time or spend does not apply to one that took no turn.
- *A case every try of which failed*, on every arm. Nothing was read there, so nothing shows which checks and scores it
  has. A bar reads one arm alone, so it counts each of those failed trials as not read on its own measure: a version
  that refuses the same cases every time clears no bar on the ones it answers. A schedule's bar does the same over its
  window. A comparison leaves such a case out, since a case both versions failed favours neither.
- *A claim reading or a unit dimension*, which reads what the arm said. An arm that answered and said nothing has been
  read, and has nothing to count. One that failed before it said anything has not.
- *A measure the host records with no declared range*, such as a count, has no ends to count at. It is read on the
  trials left, and its bar, its contrast and its guardrail say so: `20 trials were not read on it and are left out,
  since the measure declares no range`. Where the arm a claim would favour *failed* some of them, the claim is not
  made: it may have failed on just the cases it would have done badly on, and nothing says how badly. The contrast reads
  `undecided` with no luck figure and no interval, its bar reads `undecided`, a guardrail is not `breached` against a
  control that failed, and each adds how many failed: `8 of them failed, so declare a range on the measure to have them
  counted`. With a range they are counted at both ends, and the claim is made where it holds at both. A claim against
  the arm that failed stands, since failing cannot have flattered the other arm, and a bar already missed stays missed.
  Trials that went unread for another reason (nothing was recorded on them) are left out and counted, and undo no claim.
  A measure with no better direction makes no claim for them to undo. The engine's own times, tokens and costs, and
  a host's measure of time or spend, are read on the trials that hold one.

A case the other version has no reading on at all is left out of a paired test, and the count of cases says why: not
run by the other side, lost, failed without answering, or not read. Its trials are still counted both ways.

The interval covers all three readings, and the luck figure is the larger of its two with those trials counted at each
end. Where the gap runs one way with those trials counted one way and the other way with them counted the other, no
direction is shown for luck to have given, and the luck column prints `— (not read)`. Where they are what holds a
claim back, it reads `undecided` and the page says why: `12 of brisk's 40 trials were not read on every check, enough
to change this`, or `not read on it` for one check. The rate and the gap printed beside it are still those of the
trials that were read. A few change little; many make most gaps undecidable. More cases alike do not mend that, so a
count of cases reads `record the checks` instead: record the check on every trial it applies to, give the judge what it
needs to tell, or fix what made those trials fail, then run again.

**A check about some of the cases says on how many.** Where a check the pass is made of applies to fewer than all the
cases, the scoreboard says so: `The pass rate reads Source cited on 12 of 40 cases`. On the others a trial passes
without it.

## A run a ceiling stopped

A run whose cost cap or metered-call ceiling was reached ends `budget_stopped`, and says so in one line written from
its stop records, never from prose:

> stopped by its metered-call ceiling: 40 of 40 at the stop, 47 once 3 running cells finished (+7); 12 cells not started

Read it left to right. *40 of 40 at the stop* is what the recorded cells had landed against the ceiling when the run
decided to start no new cell. *47 once 3 running cells finished (+7)* is where it ended: those cells were running at
the stop, their candidates were refused nothing, and they finished, so the run lands past a ceiling by what they
added. *12 cells not started* is the part of the matrix never measured. Money reads as `$` (`stopped by its cost cap:
$10.20 of $10.00 at the stop, $10.35 once 1 running cell finished (+$0.15); ...`). The cost cap also admits each
cell's judging on its price ceiling before paying for it, so judging stays within the cap wherever that ceiling
bounds the bill; a cell whose judging did not fit is
set aside, and the line ends *2 cells not judged, as the cap had too little left for their judging*. Those cells are
left out of the judged readings, never scored low, and counted in every other reading as what they did; a re-judge
takes them up, and a report's lost-trial table counts them under *cost cap*. One exception makes what is left read
low: a set-aside trial a check had already failed stays failed, so the usable trials keep those failures and none of
the passes a judge would have confirmed. And a stopped arm lacks the cases it never started, more of them the dearer
it is, so a contrast between two stopped arms pairs fewer cases than either ran
([what a cap leaves out](cost-and-budgets.md#caps)). A cap that stopped a run this way can read
under its ceiling: the stop came before the cap was reached.
A run both ceilings stopped at one boundary reads both. The figures are `EvalRun.budget_stops`; a run stopped by its
wall-clock budget has none and gives its reason instead.

Every cell that ran is whole: a ceiling refuses no call a candidate or a simulated user makes inside a cell, so no
cell's score was taken on a world it could not fully reach because of the budget, and two identical runs never differ
in which cell's candidate was cut. Only a cell's judging is admitted against the cost cap, and a cell it sets aside is
counted under *cost cap*, never scored. The one
refusal left is a host that declared no metered tools; a non-zero `metered_calls_refused` means that declaration is
wrong, not that the run ran out.

## Methods

Every test is two-sided at α = 0.05, over the whole campaign where it decides one, and every interval is 95% unless its
heading says otherwise. The case is the unit of analysis: a case's repeats are averaged first, because they are not independent draws.

| Number | Method |
|---|---|
| Interval on a mean | t on `n_cases − 1` degrees of freedom with a cluster-robust standard error over cases (Miller 2024), clipped to the measure's scale, or at zero for a count (`nonnegative`). One case gives no interval. |
| Interval on a mean on a declared range that is no yes/no rate (a 1-to-5 score, a share of a reply) | Wilson's interval on the mean's place in its range, at the sample size its standard error implies (`m(1 − m) / s²`, capped at `observations / (2m − 1)²` near an end), on t at `n_cases − 1` df, united with the clipped t interval, because such a mean is lopsided near an end and the t interval alone covered 70% to 92% there, always missing on the flattering side. Cases that all scored alike read as a rate over the cases, so an arm at 5 of 5 on every trial states a range below 5. Checked from 5 to 50 cases; it does not cover a kind of case the sample lacks. [Why](measuring-soundly.md#variance-k-and-how-many-cases). |
| Interval on a mean count (`nonnegative`, and no spend or time: tokens, turns, calls, findings) | That t interval's lower end, clipped at zero, and a further upper end: the score bound for a variance in proportion to the mean, on the same standard error and t multiplier, because a count is right-skewed and the t interval alone covered 78% to 87% on sparse counts. Checked on Poisson-like and moderately dispersed counts; it covers 88% to 96% where the variance is far above the mean. A count that read zero on every case has no interval, and the cell says so (`no interval: every case read zero, so nothing shows how far above it a case can be`). [Why](measuring-soundly.md#variance-k-and-how-many-cases). |
| Interval on a mean spend or time (`nonnegative`, on the cost or latency axis or in dollars, `ms` or `s`) | The union of that t interval, clipped at zero, and a log-scale interval on the case means (the generalized interval on a lognormal mean, Krishnamoorthy & Mathew 2003), because such a measure is right-skewed and the t interval alone covered as little as 72% at ten cases. With cases at zero, the share of cases above zero (Clopper–Pearson) times the log-scale bounds on those, each at half the tail. Wider than the t interval: about 1.4 times at ten cases of moderate skew, several times on heavy skew. Checked on lognormal-like values only; where rare large cases dominate it covers as the t interval does. Under five cases above zero there is no interval, and the cell says so (`no interval: a spend or a time states one from 5 cases above zero, and this has fewer`). [Why](measuring-soundly.md#variance-k-and-how-many-cases). |
| Interval on a rate (accuracy, precision, recall, any 0/1 measure) | Wilson, on the effective sample size the clustering of repeats leaves, with t on `n_cases − 1` df. F1 has none. |
| Mean composite | The mean of each result's capability dimensions put on 0–1, per case first. Every pooled composite (run summary, compare, pivot cell, frontier point, history point, a lever's dispersion) names the dimension sets it was meaned over, and a pool whose results carried different sets is marked *ragged*: its mean averages different questions. |
| pass^k | An attempt passes when every goal-state check passed, its label matched, every check the host declares held, and every capability criterion reached the behavior's pass threshold (3 of 5 unless declared; recorded as `rubric_threshold`, printed as `pass^k (k=3, criterion >= 4 of 5)`). An attempt with no goal-state check, no label, no declared check and no judge has nothing to pass: it is left out and counted (`n_no_criterion_excluded`), and an arm with none measurable has no pass^k (`pass_hat_k_unmeasured_reason`), never 0. Unbiased C(c, k) / C(n, k) per case, averaged over the cases with n ≥ k, pooled across the runs of one cell; its interval is Clopper–Pearson on an effective size. |
| A contrast against the control | A pass or fail over the same cases: the paired sign-flip on per-case shares, counted exactly. Its null is that the two behave alike on each case, never that the means are equal. Arms not paired, and shares that are not pass or fail: the bounded test by betting on the range 0 to 1, which holds α at every count by Ville's inequality; on pass/fail values every paired sequence of up to twelve pairs, and every unpaired pair of sequences of up to ten cases a side, is enumerated exactly, and from 10 to 100 pairs (6 to 96 a side unpaired) the rate is certified by seeded simulation, not computed exactly. Otherwise a paired t-test over the shared cases (two or more), else Welch's t on Hsu's `min(n_a, n_b) − 1` df; a gap with no spread is read by the bounded test on the measure's declared range, and with no range is not called and says why. The luck is that p over the look's share of α (1/L of L planned looks; ½, 1/6, 1/12 … with none), then Holm over every deciding row of the campaign; called at 5% or less. The interval inverts the row's own test at the level it was called at. Effect size Hedges' g (g_z when paired). |
| A quick question on a pass/fail reading | A bet on which way each case falls, staked evenly on both sides and averaged over seven sizes of stake; each side's evidence reaches `c` at most `1/2c` of the time however often it is read (Ville's inequality). Called at 20 times the comparisons tested together. The interval holds every gap no read has ruled out. |
| `equivalent` | Paired TOST against the measure's `materiality_threshold`, corrected over its aspect's rows and read at the look's share of α; each one-sided test is the bounded test by betting (Waudby-Smith & Ramdas) on the measure's declared range, which holds α for any distribution on the range at any n; a measure with no declared range is not tested for equivalence. |
| A bar | Three-valued: the cell's interval against the threshold less the margin (cleared, missed, undecided). A seeded threshold is the incumbent's mean moved √2 − 1 of its half-width toward the permissive end. A spend's or a time's seed uses the clustered t interval's half-width. |
| A guardrail with an allowance | Non-inferiority: the 95% interval on arm − control against zero change less the margin. On a declared range the interval is the bounded test by betting (each end a one-sided 2.5% bound; paired on the differences, unpaired each arm's mean at 1.25% and the gap between them); with no declared range it is the comparison's t interval, which can read `breached` but never `held`. |
| A guardrail of 0 | A count, with no test: `breached` on one case worse, `held` on none over every trial planned. Beside a hold, the exact one-sided 95% bound on a count of none, `1 − 0.05^(1/n)`, which is right however often it is read. |
| Scope divergence, mechanism checks | The difference tested directly, paired or Welch as for a contrast; a gap with no spread is read by the bounded test on the measure's declared range (a remainder's range from the whole's and the part's), and with none is never called: a mechanism reads `uniform_move_needs_range`, a divergence is counted untested. |
| Frontier | Dominance by the contrasts' test, Holm across the subject's pairs (a gap of one amount on cost or latency, which declare no range, is never shown); latency ranked on the mean; p95 median-unbiased (Hyndman–Fan type 8) from 13 observations; cost band a lognormal prediction band. |
| Run history | Paired test per adjacent pair of runs, uncorrected (every case moved by one amount: the bounded test on the declared range, or `not_separated` with the reason); `equivalent` by the same bounded TOST against the threshold, on the measure's declared range (with none, untested, and each step's flag says why). |
| Detectable difference (a launch estimate) | The smallest true difference the paired t-test on `n` cases finds with 80% power at α/m (Holm's first step over the `m` comparisons planned), by the noncentral t. The variance is measured on earlier runs of the template: repeat noise, plus how far two arms disagree about a case (or one arm's case spread, twice, where no earlier pair shares cases). Assumes near-normal per-case differences and one real difference in the family. |
| Judge agreement and evidence tiers | Cohen's κ, quadratic-weighted on 1–5; tiers decided on a score interval for κ (one-sided 95% lower bound to award, 97.5% upper bound to deny). |

The [simulation suite](measuring-soundly.md) checks each method's error rate against a known truth.

## The analyst's report, written over frozen evidence

**Why an analyst.** A page laid out per kind of campaign fits the campaigns someone anticipated, and a writer that
reads one closed bundle in one call cannot check what it suspects. So a report is written as an expert analyst
writes one: it investigates the campaign, decides what the story is, and writes it, while code computes every
number and verifies the draft. Code never chooses what leads, what is grouped or what is left out, and nothing
branches on what kind of eval it is. The full design is [ANALYST.md](../../../docs/eval-report-kit/ANALYST.md).

**How one is written.** `analysis_generate` starts it as a job:

1. **Freeze.** The campaign's evidence is frozen as a [snapshot](concepts.md#report-snapshot). The same evidence
   names the same snapshot, every tool reads only it, and runs added later change nothing under the report.
2. **Investigate.** The analyst, the host's `analyst` model, reads the snapshot through read-only tools (the
   `evals_analyst` tool): readings and contrasts, examples with the judge's reasons, the caveats code assigns, where
   a call or a reading flips, where a difference is concentrated, which options dominate, the price of a point. A
   skill the package ships guides it: principles, story forms, charts, statistics, writing, and reasoning notes on
   worked campaigns.
3. **Write.** It submits a report document: a headline of at most 90 characters; a line on what each aspect tests; the arms and
   measures page one compares; the arms it recommends; its confidence and caveats; at most four short entries; claims in reading order, each with one or two evidence blocks; what it
   left out and why; next steps, each with what it would settle; and method. Every number is a figure key, which code
   renders; a digit typed outside one is refused.
4. **Check.** Code holds the draft to seven mechanical invariants: numbers through keys, every block resolves and
   draws, every caveat that bears on the call is shown, the confidence form fits the caveats left open, no internal
   id above the appendix, the appendix and method are present, and page one is short, compares what was compared and says what each aspect tests. A failing draft goes back with each fault and its
   remedy, and costs no review.
5. **Review.** An editor (the same model, in a fresh context that never sees the analyst's reasoning) reads the page
   as a reader will, with facts code computed for it to weigh, and scores seven items from 0 to 2: the first screen,
   a coherent story, honest emphasis, sound elision, confounds handled, actionable next steps, and evidence that fits
   its claims. Code adds the scores. A review passes with no 0 and at least 11 of 14. From the second review, each
   finding says which earlier finding it continues, or that it is new, and the review lists the earlier ones now
   resolved; from the third, it is also sent the findings its earlier reviews resolved. While a finding is open the analyst revises, at most twice. A review that passes with no blocking
   finding open clears the report: every must-fix blocks, and so does a finding first raised in the first review as a
   must-fix and carried at should-fix. One exception: a finding that names an earlier finding of the editor's own,
   since resolved, as the one it reverses blocks nothing, at either severity, since the analyst did what the editor
   asked. So a finished report may carry a must-fix that names what it reverses. A should-fix first raised as a should-fix, in any review, never blocks: it is
   listed open on the page, and the report is finished.
6. **Store.** The document is stored with its snapshot, how the writing ended, the editor's findings left open, the
   cost of each role, round and turn, and each session's transcript.

A write that ends `stored`, or `stored_with_findings` once both revisions are spent, is the campaign's report. One the
budget stops keeps its last reviewed draft with that review's findings, and stores nothing if no draft was reviewed.
Only `stored` is a finished report. Any other stored report is a draft: its page says so on its first line under the
masthead ("Draft: its editor's review left 6 findings open."), its appendix lists those findings, and `draft` is true
on the stored document, on `report_read`'s result and on its line in `analyses_list`, so a host's list can show it.
One that runs out of bounces, whose editor's answer cannot be read twice, or that a provider fails, stores nothing,
and the job fails with its ending and reason.

### Reading the analyst's page

Top to bottom, simplest first:

| Part | Whose | What it says |
|---|---|---|
| Masthead | code's | what kind of eval it is, the system under test, its counts and when it ran |
| Moved line | code's | only where the campaign's evidence has moved since the report was written: what moved and to regenerate |
| Declared, and not measured | code's | only where an arm the campaign declared ahead had no run when the report was written: each by name, and that the campaign holds runs on no arm it declares, where it does |
| Draft line | code's | on a draft only: that its editor's review left findings open, and how many |
| Headline | the analyst's | the call and its one reason, in at most 90 characters; "Low confidence" under it where the evidence is thin, and a lede or a flag of one sentence where one is needed |
| The strip | both | four answers under the headline: what to do; how sure, counted from the table's own verdicts; what switching costs, per the same count as the table's cost; what would change this. With no control, how sure opens by saying the versions are compared with each other, two at a time |
| What it tests | the analyst's, counted by code | one line for each aspect whose eval says what it tests: the situation and what is asked of it, after the aspect's name, then how many checks a pass takes |
| Comparison | code's | each arm the call turns on against the control, aspect by aspect: what each scored, how often luck alone would give that gap, and what it comes to. One line says how big a real gap in pass rate may not be shown on so few cases, where a control was named and the input states how far one case's change spreads; Method says the same of the stricter test a margin is read by. One line says how to read luck and what shown means; the analyst's line under it says what became of any other arm |
| Entries | the analyst's | at most four lines, each opened by what it says: what favours each side first, under a heading that names what they are about, then what explains the result, or for a tradeoff the trade and where it flips |
| Before relying on this | both | at most two caveats, those that could reverse the call, each with when it would matter; the rest folded under their count, most important first. Code ranks them; one it checked and proved harmless says so |
| Claims | the analyst's words, code's blocks | the story in order, each with the evidence that shows it and the caveats that touch it |
| Explore, next steps | the analyst's | what a reader could change and what it would do; each next step and what it would settle |
| Appendix | code's | closed folds, each saying what is inside: the arms (settings in words, cost, who served them), every table the snapshot holds, what was left out and why, method, the editor's open findings, and the made line: the models, the served models, the cost, the skill's version and the date |

**Confidence** says how sure the call is, read from the method and the variance of the evidence, never the result
alone ([confidence](concepts.md#confidence)). `high` means nothing is open;
`high_if_immaterial` lists each open caveat with its condition; `low` is always allowed, and is said under the headline. A lead's risk of reading the wrong way is stated
beside the lead, and does not lower the form by itself.

**Cost is stated with where it came from.** The options table gives each arm's cost per run, or per 1,000 runs where any arm's is
too small for cents, to the cent under $100 and in whole dollars from it, with the
price source, the provider that served it and the share of
calls priced. A partly unpriced arm says how many calls were priced, and never shows a smaller total. Prices are the
host's ([who sets the prices](cost-and-budgets.md#who-sets-the-prices)). Monthly figures appear only where the
campaign states a volume (`volume_per_month`, on `campaign_create` or `campaign_update`: an estimate is enough). It is a
price scale and no criterion, so stating or changing it after results exist is never listed as set late; a report
already written keeps the volume it was written with until it is regenerated. A figure a month is this eval's cost
times that volume, so it is an estimate, and the strip says `About` and
what it multiplies, as Method does once. The volume is the whole campaign's, so where several aspects hold a cost a
month's cost is a range from the least to the most over them, never a sum, and a price per point is stated per 1,000
only. What two arms' costs are apart, per 1,000 and as a multiple (`cost.gap.`), is that range too (`2.6 to 3.9 times`).
A price sets one aspect's cost beside its gain, so it cannot be: it names the aspect it reads
(`+$16.00 (on arrival alone)`).

**A report over evidence that has since moved says so.** A report reads the evidence frozen when it was written. Once
the campaign holds other runs, or a run the report read unfinished has finished, the page the campaign is served opens
with one line under the masthead (after what stopped a run, before a draft's line), every count from the data:
`Written before 1 of its runs finished; regenerate the report to read the campaign as it stands.`, or `Written before
3 more runs joined the campaign and 1 run left it; ...`. The campaign's line in `campaigns_list` reads the same check
for its `why_regenerate`. A version read by its id (`report_read` with `report_doc_id`) reads as it was written.

**A stored report reads as written.** A report is never edited: regenerating writes a new one, and the page shows the
newest analysis that is not archived. Read later, a stored report degrades rather than refuses: a key that no longer
resolves prints "—", a block that no longer draws prints its values, and the page carries one note to regenerate. No
earlier shape of evidence is read, as stored or otherwise, and nothing is migrated: names left the evidence at bundle
shape 66 and campaign bundle shape 4 (below), so a report written in any earlier shape gets the code-only page and one
line, written in a shape this version no longer reads; regenerate with `analysis_generate`, naming why ("frozen before
names left the evidence", or, for a campaign bundle, "frozen before names left the readings"). Each stored analysis is
regenerated once.

**Names are presentation, never evidence.** The bundle an analysis is frozen over, and every fingerprint and digest
taken over it, carries ids and structured facts only; every name is applied when a page is rendered (owner ruling,
2026-11-11). What a page calls a lever (`lever_names`, one rule across the campaign: the first declared axis to store
a name, else the host's), an arm's or an aspect's short name, a goal check's or a stratum's name is no part of any
fingerprint. A derived arm's label is frozen with its levers spelled by their ids read as words (`chunk tokens 1024tok,
retriever top k 3`) and printed with their stored names (`Chunk size 1024tok, retrieval depth 3`); the sentences on
factors that moved in lockstep, on how many factor pairs were examined and on each co-varying pair are worded at render
from the facts the bundle holds, each factor by its name. A measure is held by its key (a trial's failed check, a
campaign reading, a bar) and named from the measure catalog when the page is rendered, its reader name outside every
fingerprint; a level is held by its content hash, the name a campaign's declaration gives it (else the host's display)
outside every fingerprint, and nothing the bundle orders is ordered by a declared name. So renaming a lever, a measure
or a level moves no fingerprint and stales no analysis; a page built now prints the new name, and a stored analysis's
page prints the names frozen with it until it is regenerated.

**The transcripts are kept.** Each session, the analyst's and each editor round's, is stored whole beside the report,
so `report_read` with a report's id and `include_sessions` returns what the analyst read and did, for an audit.
Reading or listing reports otherwise loads none of them.

**What the analyst could not do is collected.** When it works around a missing capability, or a result looks wrong,
the analyst records a capability gap. Gaps are stored with their provenance, and `analyst_gaps_list` returns them
grouped and ranked, each group as text ready to file as an issue ([serving](serving.md#the-analysts-tool)).

### Reports a retired writer wrote

Two earlier writers are retired: the memo writer, which read one campaign bundle in one call, and the report planner,
which chose a page from a fixed vocabulary of sections and charts. An analysis either one stored still reads. It
reads as the code-only page, its first screen naming the retired writer and saying to regenerate with
`analysis_generate`; `analyses_list` counts no findings for it and marks it to regenerate.

Every stored analysis carries the bundles it was written over (`EvalAnalysis.bundle`). A bundle's fingerprint is `v3:` and the
sha256 of the evidence it was assembled from: the runs and results read, the declaration, the host's criteria (its
pass threshold, registered bars and measure declarations), the cases, the ratings, the judge profiles consulted and
the prior insights, as the bundle's `evidence` manifest digests them. The campaign's own fingerprint is `v4:`, over
what it declares and each aspect's fingerprint. It hashes nothing
the package computes, so the same evidence fingerprints alike on every build and machine, and a statistic computed a
better way moves no fingerprint. A fingerprint stored before that is `v2:`, the sha256 of the bundle's own JSON with
every float rounded to twelve significant figures; it is still compared the `v2:` way, so what holds one keeps
matching and is not regenerated. Re-assembling a stored analysis's bundle (`inspect_analysis_bundle`) compares
fingerprints in the stored one's version, and when they differ `mismatch_cause` names why: `host_declarations` (the
host added, removed or renamed a declaration), `evidence` (the runs, results, declaration, ratings or insights
moved), or, against a `v2:` fingerprint only, `package_shape` (the bundle schema moved). A newer fingerprint version
is never a cause. Renaming a lever, a measure or a level is none of these, and neither is where a cost was priced: a
name and a price source are no part of a fingerprint.

**Insights.** A claim the analyst marks durable becomes an insight later campaigns read in their overview. Two claims
stating one thing mint it once, and a later analysis restating a claim retires the earlier insight, so regenerating
over unchanged evidence leaves the ledger its size. Archiving
the analysis that minted an insight retracts it; each insight's `invalidation_trigger` states the rules. The
`insights_list` and `insight_get` actions show the ledger and each insight's standing (live, retracted or orphaned);
`insight_delete` removes one wrong insight.

## How a measure and a question are named

A measure is headed by its reader-facing name (`MetricDescriptor.reader_name`, frozen on the decision surface as
`MeasureFacts.reader_name`) in every table header and chart title, every evidence, contrast, guardrail and strata
row. A judged dimension is printed under its rubric name with `(judged)` after it, and a reserved judge
axis as `transcript` or `outcome`. The key is still there to cite: on each `EvidenceRow`, and as `measure_id` on
each row `Result.contrasts()` returns (which filters on either the key or the heading).
A measure the surface froze no reader name for prints an engine measure by the engine's name, and a host
measure nothing describes by its key.

A declared question is printed as the words it was asked, in the contrasts table as on the first screen.

## How an arm is named

Every block that names an arm — the title, the scoreboard, recommendations, evidence rows, the results by
stratum, the contrasts, the guardrails and labels tables, the cases and the outcome bar — prints one name for it,
built once (`threetears.evals.analysis.arms.arm_names`).

- An arm is named by the levers whose levels differ across the report's arms, each lever compared only
  among the arms it applies to; one that differs on none is named by its candidate kind and model.
- A lever that does not apply to the arm's kind is never named.
- An arm measured under more than one test setup adds `(test setup <digest>)` where a table names it per setup.
- Each level is put on one line and cut in the middle past 48 characters, alike in Markdown and HTML.
- Two arms that would still read alike carry their variant keys' digests (`(arm <digest>)`), so no two
  arms of one report share a name.

- A level the campaign declared a name for (the `display` of a value on its `SweptAxis`, such as "current text"
  for a prompt) is printed by that name rather than the host's display, which for a long text is a fingerprint
  (`cognitive_style: 2304 chars · 539ef3`). The name is matched on `(axis_id, content_hash)`; where one level
  is declared twice the first name wins, and an undeclared level keeps the host's display. Only the display
  changes, so no variant key moves.

What an arm ran in full is in the bundle's `variant_index`, not on the page: a report names an arm by what tells it
apart, never by every lever it carried.

*Example:* a campaign comparing the triage classifier's prompt v1 and v2 on one model names its arms by the
prompt lever alone (`ticket_router.prompt_version=v1` and `ticket_router.prompt_version=v2`, as `lever=level` pairs), since the model is the same on both.

## Did a lever take effect: mechanism checks and observed mechanisms

A lever that changed nothing and a lever that never took effect read alike in every outcome measure. A
`Sweepable` lever may name the measure or covariate it is supposed to move — `acts_on="context_tokens_in"` on a
chunk-width lever, say; a kind's overlay field does the same with `ActsOn(...)` beside `Ordinal()` and
`Interval(...)`, and an entry of a map field with `MemberActsOn({key: measure})` (an open family's
`member_acts_on`). Each coverage row of the analysis bundle then tests that measure across the lever's levels with
the same separation test the contrasts against the control use (per-case means, paired where the levels share
cases, Holm-corrected across the lever's pairs): `moved` when some pair separates; `inert` when every level was
observed, every pair could be tested and none separates — no measurable evidence the lever acted on its mechanism;
otherwise `unchecked` with the reason (`not_declared`, `not_swept`, `levels_unobserved`, `too_few_observations`,
`uniform_move_needs_range`). Each level's mean and its number of cases sit beside the state. Every case shifting by
the same amount has no spread for a t-test, and the exact sign-flip test asks whether a shift is symmetric about
zero, not whether the mean moved. So such a shift is read by the bounded test on the measure's declared
`value_range`, and on a measure with no range it reads `uniform_move_needs_range`, never `moved`.

The profile accepts only a numeric measure that each result carries as a single value: a covariate, a measure
your kind reports per result, or one of the result's own fields. It refuses anything else where you declare it,
including a quantity recorded per usage row (`reasoning_tokens`: declare `reasoning_ratio`) or only over a whole
run (`p95_total_ms`). For a call cap, report the calls each case used as a host measure and name that. The
declaration enters no variant key. A lever naming no mechanism reads `unchecked`, never as having taken effect.

A knob your host also records resolved as a lever of its own (`ResolvesInto`) is reported as one lever where
the runs show the resolved lever moved only with the knob: it then has no coverage row, names no confound, and
is listed in the arm's `folded`. Where it moved on its own it stays a lever and a confound, and a fold no two arms
at one knob level could have refuted, and no host residual reader checked, carries an `unverified_fold` confound.
The rule in full is in
[Adopting the engine](adopting-a-host.md#the-kind-what-you-are-evaluating).

A comparison across candidate models can also differ in what the models did while no setting differed. A
reasoning effort is a word each vendor maps to its own budget, so two models at one effort setting can reason very
differently. The bundle reads each arm's mean reasoning share (`reasoning_ratio`) into `arm_mechanisms`. Where two
models' shares are at least `REASONING_SHARE_DIVERGENCE` (0.20) apart, the comparison names an
`observed_mechanism` confound carrying the threshold and both models' values: on the model coverage row and its
divergences (`confounded_by`), and on each pairwise contrast against the control (`mechanism_confounds` on the
design's contrast arms and on each family comparison). On any other lever the share moving is what the lever did,
so it is never named there. The confound qualifies the comparison; it never hides it. A share nothing measured is
said to be unmeasured and names no confound.

A floating model alias (a "latest" pointer) is resolved by the provider, so two runs of one arm can have been
answered by different models. Each candidate usage row records the model the response named
(`RoleUsage.served_model`), and the bundle reads it into `arm_served_models`: per arm, `one`, `pooled` (its
numbers are a mixture) or `unrecorded`. Where one requested id was answered by more than one model across a
comparison's runs, the comparison names a `served_model:candidate` confound (`undecided` where some response
named no model). The arm keeps its key, fixed at launch, and its cells do not pool the mixture: the arm's
observations under one test setup stand in one cell per answering model, and those whose responses named no model
in a cell apart from those that named one (`Cell.rig_class_id` names the setup they share). Each such cell is read
against the control on its own, so no contrast averages two answering models, and `refused_merges` says why they
stayed apart (`served_model:candidate`). An arm answered by one model throughout, or by none any response named,
is one cell as before. Nothing is read for a split arm as a whole on that aspect: the campaign's readings give it no
row, floor status or pair there (`CampaignReadings.answer_splits` names it), the campaign page reads the aspect as
not compared and says the arm is read per model, and the report input gives it no figure. Its per-model contrasts
are the aspect's own. The read lenses outside the bundle disclose the mixture and do not split it; they use the
same reading (`ServedModelReading`): each frontier point and its
verdict, each history series and each of its points, each pivot cell on a table grouped by `variant_key` or
`model` (with `served_model_disclosure` on the table), and each side of `compare_two_runs` (`served_models_a`,
`served_models_b`). `served_model` is also a coordinate: pivot on it to read each model alone, and the export
carries it as a column. A response that named no model reads `unrecorded`, never the alias.

## Which model answered

A run records the model id each call asked for. Which model answered is recorded only where the completion client
reported the model the provider's response named (`served_model`): on each candidate usage row and on each judge
score. Where it reported none, the record holds the requested id alone, and a provider may answer an id with a
model of its choosing. Nothing refuses such a run, and the package never guesses which ids float: that is the
provider's vocabulary. It says so instead, once, in one sentence every surface prints verbatim
(`model_identity_disclosure`): the run's summary (`run_get`, its `model_identity_warning` and `unconfirmed_models`),
`run_summary` (`model_identity_disclosure`), the analysis bundle (`model_identity_disclosure`, which the writer is
told never to read as the model that ran) and the campaign report's methods, whether an analysis wrote it or code
alone. Per role, the candidate then the judge, it counts the results whose candidate made a call no response named
a model for, and the scores no response named a model for, out of all of them, with the ids asked for and any
model the other responses did name:

```text
Model identity unconfirmed: the candidate (asked for vendor/model-latest) made calls whose response named no model
in 4 of 10 result(s) (the responses that named one named vendor/model-2026-05). The record keeps the model id asked
for, and a provider may answer an id with a model of its choosing (a floating alias), so these numbers cannot say
which model produced them; a completion client that reports the model its provider's response named
(served_model) confirms it.
```

A run whose responses all named their model prints nothing, and neither does one whose candidate called nothing.
The fix is in the host's completion client ([Adopting a host](adopting-a-host.md)); a quick candidate passes
`Answer(served_model=...)`.

## How the judge and the simulated user were sent

A run records what the engine asked its judge and its simulated user for (`judge_asked_settings`,
`simulator_asked_settings`). What each call actually carried is the client's to report (`sent_settings` on its
completion): a client may send the closest setting a model accepts (an effort word as a reasoning budget, to a model
that takes only budgets), or resend a strict call without enforcement when a router could not place it, and one that
reports nothing leaves the call unverified. Each score stores what its call was sent with, and each simulator usage row what its calls were. Cells
pool only when a role was both asked and sent alike, so unverified never pools with verified, and a judge sent other
settings is another judge for agreement and evidence tiers; each tier's sentence names what its judge was sent, or
says `request settings unconfirmed`.

Where a role was not shown to be sent as asked, one sentence says so, printed verbatim by the same surfaces as the
model-identity line (`request_settings_disclosure`): the run's summary (`run_get`, its `request_settings_warning`,
and `request_settings`, each role's reading, whose derived sent value is `as_asked`, `sent_otherwise`, `mixed` or
`unverified`), `run_summary`, the analysis bundle and the campaign report's methods. Per role, the judge (counted in
scores) then the simulated user (counted in results), it says, each where it applies, that the role was sent other
than asked, that its calls were sent more than one way with how many each way, that some calls did not report what
they were sent with, and that settings were sent without enforcement, so the provider may have ignored any the
serving model does not take:

```text
Request settings not confirmed as asked: the judge was asked for {max_tokens=10240, reasoning_effort=high, strict}
and sent {max_tokens=10240, reasoning_max_tokens=8192, strict} on 12 of 12 score(s). A client may send the closest
setting a model accepts, or resend a call without enforcement, and reports what each request carried
(sent_settings); runs sent differently, or one reported and one not, are not pooled as one apparatus.
```

It is never about the candidate: a host builds its candidate's client itself, and the engine asks it for nothing.
A run whose every judge and simulator call reported being sent, enforced, exactly as asked prints nothing.

## Results by kind of case: strata

A pooled accuracy can hide that a variant does well on easy tickets and badly on the hard ones you care
about. Strata let you see each kind of case separately.

A test case may declare a **stratum**, the kind of case it is (`EvalTestCase(stratum="lookalike")`), in
the author's own words. The engine puts it in no prompt; a kind, which is handed the whole case, must
leave it out of what it renders too, so the candidate is never told what kind of case it faces.

**How it is computed.** When any case of a cell declares one, the analysis reads that cell again per
stratum: every measure, a classifier's confusion matrix and per-label precision, recall and F1 included,
and every judged dimension, each over that stratum's cases alone, by the same rules as the cell's pooled
figure (`CellFacts.strata`, a list of `StratumFacts` on the decision surface). Cases declaring none in
such a cell are their own entry, so the strata add up to the cell. A cell none of whose cases declares a
stratum is not broken down, and its report reads as if strata did not exist.

**How it is shown.** Every report carries it as a `By stratum` table, folded under the contrasts: a row per arm and reading, the pooled
figure under `All cases`, then a column per stratum. Each arm opens with a `cases` row giving the cases
and observations behind each column. A stratum holding fewer than `STRATUM_MIN_CASES` (10) cases is still
shown, marked too few to read alone, and named in a `strata` disclosure below the table. A rate is shown
with its Wilson interval and a mean with its standard error, each over the cases and each with its n.

**Generated cases** take their stratum from the template: mark one `enum` or `sample` variation axis
`VariationAxis(..., stratum=True)` and each case generated takes that axis's value as its stratum. A case
generated before the axis was nominated keeps the stratum it was written with, which is none.

The report's analyst cites a stratum's own figures by key, as it cites an aspect's or a cell's.

**On the quick path**, each case carries its kind under the reserved key `stratum`. The key is taken out of the
case before the runner, a grader or the judge is handed it, and stored as the test case's stratum. A report
comparing arms then carries the table above, which `Result.strata()` reads row by row, and every run's summary (`EvalSummary.strata`) reads each measure per
stratum, under `by stratum:` in `render()`, with the same too-few-cases warning.

**Identity.** A stratum enters no identity key, and two arms run over the same cases share their strata. It is
not part of `content_hash` either, which digests what the candidate is given. So re-labelling a case keeps the
case: an `Eval` stores a changed stratum on the same test case, and every run over it, earlier
ones included, is then read under the new one. A case's given `id` is stored on the same terms, as the test case's
`name`: the page names the case by it, and renaming a case keeps the case.

## How far a judged score can be leaned on: evidence tiers

A judged score is one model's opinion of another model's output. Before you act on one, you want to know
whether that judge has been shown to agree with people (best), or at least with itself when asked twice.
The engine measures both and labels every judged reading with the result — the **evidence tier**. It
never hides a reading for a weak tier; it tells you how much weight it can bear.

Every judged reading carries a tier that code decides from what the judge's reliability was measured to be
(`threetears.evals.kernel.evidence_tiers`): `evidence_tier` on each `judged_measures` arm and each judged
reading on the decision surface, and `judged_tier` on a resolved evidence row. Code decides it, never
the report's writer, because how far a score can be leaned on depends on two measurements of the judge and on
nothing a report's author says:

| Tier | When |
|---|---|
| `calibrated` | the judge agrees with people: the one-sided 95% lower bound on `judge_agreement` (person ratings only) is at or above `CALIBRATION_MIN_AGREEMENT` (0.6), over at least `CALIBRATION_MIN_RESULTS` (20) distinct results |
| `separation` | the judge agrees with itself: the one-sided 95% lower bound on `judge_self_agreement` is at or above `SEPARATION_MIN_AGREEMENT` (0.8), over at least `SEPARATION_MIN_RESULTS` (120) distinct results |
| `incidental` | both measured over enough results, and both upper bounds lie below their bars |
| `undetermined` | not shown either way: too few results, or bounds across a bar — never filed as incidental |

**A tier is decided on confidence bounds, never the point estimate.** A criterion is `met` when its one-sided
95% lower bound reaches the bar, `not_met` when its one-sided 97.5% upper bound is below it, and `undecided`
otherwise. An undecided criterion leaves the reading on the next tier down that is shown. At 20 results kappa's
sampling spread is about 0.2, and the point estimate awarded `calibrated` to a judge whose true agreement was 0.5
a third of the time. The tier sentence names the bounds, which way they fell, and how many more results the
criterion needs (`results_needed`): the rest of the floor when it is short, or, when undecided, about how many
more would carry the bounds clear of the bar if agreement held at its estimate. Each analysis records the rule its
tiers were decided under (`judged_tier_rule`).

**Why these bounds.** Seeded simulation compared a score interval for kappa with the analytic standard error
and two bootstraps over six marginals (`tests/test_simulated_agreement.py`). At 20 results the score interval
showed a judge exactly at the bar over it 3.0–3.2% of the time, against 12–34% for the others, which read their
spread off the estimate and so make a sample that happens to agree look certain. The disagreement size used is
the larger of the observed and the chance one, a miss is decided on the 97.5% upper bound because the upper
bound runs looser, and raters of one result are treated as a cluster. Each result is its own cluster, so two results
of one case whose judge errors coincide (a blind read of pairs) raise that rate: measured 5.3% at 20 cases and about
7% at 60 to 120 ([open problems](open-problems.md#two-results-of-one-case-count-as-two)).

**How many ratings a judge needs.** Seeded simulation, one rater per result, 1,500 replicates. The chance that a
judge earns the tier, by distinct results:

| Tier | True agreement | 20 | 40 | 60 | 80 | 100 | 120 | 140 |
|---|---|---|---|---|---|---|---|---|
| `calibrated` (bar 0.6) | 0.9 | 14-45% | 57-86% | 71-98% | 81-99% | 90-100% | 94-100% | 97-100% |
| `calibrated` (bar 0.6) | 0.8 | 4-16% | 23-42% | 35-58% | 46-76% | 53-86% | 62-90% | 69-95% |
| `separation` (bar 0.8) | 0.95 | below floor | below floor | below floor | below floor | below floor | 70-98% | 76-98% |

The low end of each range is a heavily skewed 1-5 marginal. Plan on about 50 person-rated results for a
`calibrated` reading of a good judge (80 on a skewed scale), and 120 repeated results for `separation`. A judge at
true self-agreement 0.9 needs more than 200 repeats for an 80% chance. Separation's floor is 120 rather than 20
because no valid bound can show a kappa of 0.8 from 20 results: even twenty perfect repeats bound it near 0.7.

**How agreement is computed.** Agreement is one statistic computed by one rule for both — quadratic-weighted
kappa on 1-5, kappa on pass/fail, per rater (each person; each round of repeats) and pooled by result.
Every distinct result weighs 1, split across the raters that measured it, so many raters re-measuring a few
shared results cannot carry the figure, or the floor, over the bar. A repeat that answers "can't tell" where the judge had scored is a
disagreement, never set aside. A judge is a served model, a judge config, the temperature its calls were
sent at and the request settings they were sent with, so a tier measured under one prompt, one temperature or one
set of sent settings never sets another's.

**What temperature a judge samples at.** Every judge call is requested at `DEFAULT_JUDGE_TEMPERATURE` (0)
unless the dimension's `JudgeConfig` states another, so no dimension is judged at a provider's default beside
others at 0. A model that refuses a temperature is sent none, and its score records `model_default`. A quick `Judge`'s client is handed the temperature when its `generate` takes a `temperature` keyword. Each score
records what was sent (`RubricScore.judge_temperature`), and that is part of the judge's identity: agreement
groups, tiers and apparatus comparisons are keyed by it, and a repeat at another temperature is unpaired. A score
made outside a judge phase (a host's own reviewers) records none and reads as not recorded, never as 0.

**Which prompt asked.** A judge is also the prompt that asked: a `JudgeConfig`'s id with a fingerprint of the
reply-format suffix the engine appended to it (`<config id>@<sha12>`), or, for a dimension with no config,
`builtin:<sha12>`, the identity of the engine's built-in wording. A release that rewords the built-in prompt or the
suffix makes a new judge, whose tiers and agreement are read apart from the old one's. A score made outside a
judge phase records no prompt identity, and reads as config `None`, a judge of its own
([judges and calibration](judges-and-calibration.md#step-4-run-the-judge)).

**Where tiers appear.** The bundle lists each judge's tier per dimension with both criteria
(`judge_evidence_tiers`: `mechanical`, `calibrated`, `separation`, `undetermined`, `incidental` or `none`), and a
code-only report states each judge's tier with the numbers behind it. Tiers are flagged, never a reason to drop a
reading. One rule reads them: code's decision sets aside an improvement whose judge is not yet calibrated
(`undetermined`, or `insufficient` evidence), so it is shown and shows no candidate better; a judge at `separation`
or `incidental` still counts.

**A tier read from a stored judge profile.** When a campaign's own evidence leaves a judge `undetermined` and a
judge campaign recorded a profile of that very judge and criterion that decides a tier, the tier is the profile's.
The entry's `from_profile` names the profile, when and on how many frozen cases it was measured, and the campaign's
own criteria, and the tier sentence says "read from the judge's stored profile". A changed model, prompt config,
temperature, sent request settings or criterion wording reads no profile
([storing a judge's profile](judges-and-calibration.md#storing-a-judges-profile-for-other-campaigns)).

**Measuring self-agreement: judge repeats.** Self-agreement is measured by **repeating** a finished run's
judge scores: `judge_repeat_work` (operation `judge_repeat`, a job; `estimate_judge_repeat` /
`judge_repeat_estimate` price it without a call) asks the same judge the same question again from the
evidence its first judge read, under the apparatus the run recorded, and records each answer beside the
score it repeats (`EvalResult.judge_repeats`) without changing the scores. Its spend is out-of-run
([Cost and budgets](cost-and-budgets.md#spend-outside-any-run)).
