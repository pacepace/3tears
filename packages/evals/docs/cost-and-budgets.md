# Cost and budgets

**For** anyone whose evals call paid models. **Answers:** what an eval of your own costs and how to keep it cheap; then,
for an app with its own host, who sets the prices, what a launch or a report will cost, what stops it, and how spend is
counted. If you are writing a host, read [Adopting the engine](adopting-a-host.md) first; the terms used here (arm, run,
launcher, cell) are defined in [Concepts](concepts.md).

## An eval of your own

- **Know the size.** An eval makes cases × versions × `k` calls, and as many again for each criterion a judge reads. Run
  five cases first, read `total spend`, and multiply.
- **Pay once.** Give each `Model` a `recording=` and commit it. Every later run is free, in CI too, and after an edit
  `THREETEARS_EVALS_RECORD=missing` pays only for the calls that are new
  ([recording](../examples/README.md#recording)).
- **Set a cap.** `Eval(..., max_cost_usd=5)` stops the eval before its next case once it has spent that much. The cases
  already running finish, so it can land a little over. A stopped eval gives no verdict and exits 1; raise the cap and
  run it again, and it does only what is missing. Several versions share the cap equally.
- **Report spend from your own client.** Calls through `Model` are counted for you. A runner on another client returns
  `Answer(value, model=..., served_model=..., cost_usd=...)`; without it the spend is not seen, the cap cannot stop it, and the page has no
  price.
- **Read the price beside the gain.** A comparison's page gives each version's cost per 1,000 replies next to its pass
  rate ([rung 3b](ladder.md#rung-3b-good-enough-within-a-margin) turns down a saving on it).

The rest of this page is the engine in full.

## The rules, in plain words

**The engine never pretends a cost it could not count was zero.** A call nobody could price is recorded as
**unpriced**, not as $0. Every surface spells an amount through `dollars_text`, which reads `None` as `unpriced`
(`UNPRICED`), so the word is the same wherever a spend is printed.

**Caps bind only on a host that enforces them** (`LaunchSettings.enforcement_enabled`, which every host sets).
There, the engine does not spend money it has not priced first:

- Every **run** has a dollar cap. Before a launch starts, the engine predicts what each arm will cost and
  refuses an arm it predicts will blow its cap — or one it cannot predict at all. A capped run stops before its
  next cell once a recorded result is unpriced.
- Calls made **outside any run** (writing new cases, proposing a rubric, re-asking a judge) are priced before
  they are sent, against a separate out-of-run cap, and written to a ledger you can read back.
- **Writing a campaign report** is held to a budget the host sets, in dollars or, for a model with no price, in
  tokens and turns. Every turn is admitted before it is sent.

With enforcement off, runs record themselves as `uncapped` (below) and nothing is refused on price. An `Eval` runs that
way unless you give it `max_cost_usd=`. Even then its runner is your own function, which cannot be priced before it is
called, so its cap is read between cases ([below](#caps)).

The sections below state each rule exactly.

## Who sets the prices

**The engine counts; the host prices.** A host may pay a negotiated rate, route through its own key, run on a
subscription or a local model, and the engine cannot know which. So every model call reports what it used: its tokens
(cache reads, and cache writes by how long they are kept), the model asked for, the model and the provider that
served it. The money comes from the host's **pricer**, which `Model` is handed and asks for every call, a completion
or a tool turn alike. It has two halves:

- **Before a call, the rates.** The pricer answers the rates the host is billed for the model on that provider, and
  whether they are guaranteed. The engine computes the call's bound from them, the same arithmetic for every host, and
  every cap and budget is checked against that bound. A bound built on rates the host does not guarantee (a router
  that may serve another provider, the host's own key on a router) is an estimate: it admits the call, disclosed as
  an estimate, and a report written that way says its cap was checked against estimates. A pricer with no rates for a
  model leaves the bound to the default pricer.
- **After a call, the price.** The pricer receives the provider's own usage block as returned (a router's reported
  cost and whether the key was the host's, say), the provider that served it, and the cache writes split by how long
  they are kept, and answers the price and where it came from. One it cannot price is `None` with a reason, never
  `$0`.

**The default pricer** is the package's own, for standalone and development use: Anthropic's published
rates for a direct Anthropic call, then OpenRouter's public catalogue. A host replaces it. A host that brings its own
client instead of `Model` prices its own calls and reports what each cost ([below](#how-a-results-cost-is-counted)).

## Caps

**The per-run cap.** A launch's runs are held to the host's per-run ceiling, which a launch's
`max_cost_usd` may only lower — one above it is refused on every surface. A run the cap stops
mid-flight ends `budget_stopped`, with the results it already delivered kept: an honest outcome, not
an infrastructure failure.

**A stopped run resumes as itself** (`job_resume`, see [Operations and jobs](serving.md#operations-and-jobs)). A
`budget_stopped` run resumes under a cap above what it has spent, so one its cost cap stopped needs a raised
`max_cost_usd`, which `jobs_resumable` names; one the wall clock stopped resumes as it is. An `exhausted` run (its
provider account refused) resumes once the account is topped up, and the cells the account refused run again. The
cap is not part of the measurement, so raising it is no difference, and each of the run's lifetimes records the cap
it ran under.

- **What it has spent** is what its stored rows record: each row's `cost_usd`, plus `superseded_spend_usd`, the
  spend of an attempt a cancel cut short that the row was later written over. Each attempt counts once, and that
  sum seeds the resumed run's cap. It is a lower bound when a holding was lost to a hard kill, since a cell in flight
  then left no row; that holding's lifetime entry says so (`spend_lower_bound`). The out-of-run ledger
  (`OutOfRunSpend`) is not counted: it holds calls made outside every run, such as a launch's case generation, which
  no run's cap counts, and none of a run's own spend.
- **The resumed run runs under its own cap:** the one it stored, or the raised one, never the host's current cap. A
  run stored uncapped inherits the host's.
- **A raised cap is still held to the host's ceiling,** as a launch's is. A run whose stored cap is above a ceiling
  the host has since lowered is refused until one of them moves: raise the ceiling back, or resume with a lower
  `max_cost_usd` that is still above the spend.
- **The metered-call ceiling counts the whole run too.** Each row records its cell's metered calls
  (`EvalResult.metered_calls`, an overwritten attempt's included), and their sum is counted as landed before the
  resumed run's first cell; their refused calls carry into the run's `metered_calls_refused` the same way. A run
  whose stored cells have reached the ceiling it would resume under is refused, since it would run nothing. A resume
  cannot name a metered-call ceiling: one the run inherited is the host's current `max_metered_calls`, so raise that;
  one its launch chose is replayed as it was, so launch the template again with a higher one. A row stored before
  rows recorded their metered calls counts none, so for such a run the count is a lower bound.

**Both per-run ceilings are read between cells, against what has landed.** The cost cap and the metered-call ceiling
(`max_metered_calls`) are checked before each cell starts, against the recorded cells only: their `cost_usd` for the
cap, their metered calls for the ceiling, a resumed run's earlier holdings' cells included. Once either is reached no
new cell starts, the cells already running finish, and the run ends `budget_stopped` once they are saved.
**Neither ever refuses a candidate's call inside a cell.** A refusal there made the cell that happened to ask after
the ceiling was spent the contaminated one, so at width above 1 two identical runs contaminated different cells; a
candidate is measured whole or never begun.

**What a cap leaves out is not left out at random, in two ways.** Read both before comparing arms a cap stopped.

- **The dearer arm loses more cases.** The cap is per run and each arm is its own run, so on one `max_cost_usd` the
  arm that costs more per cell reaches it after fewer cells. Each run starts its cells in its own shuffled order, so
  which cases it never started is chance, but how many is not, and two stopped arms lack different cases. A paired
  contrast reads only the cases both arms ran, so it rests on fewer cases than either arm's count, and on the
  unpaired test below two shared. A cell never started has no result: it is in no lost-trial count, so
  `differential_exclusions` does not flag it, no floor bounds it and it holds no call back. The run's stop line
  (`cells_not_started`) is the only place it is counted.
- **Setting judging aside lowers the pass rate of what is left.** A trial whose judging the cap set aside is lost
  to the pass rate and pass^k (cause `cost_cap`) unless a check had already failed it: that trial stays failed, since
  no judge could rescue it. The trials set aside therefore leave behind every failure a check decided and none of
  the passes a judge would have confirmed, and the arm's pass rate over its usable trials reads below what all of
  them would have given. A floor gives the lost trials their best and worst outcomes, and a gap they could close is
  not called; a bar and the frontier's pass^k read only what is left. A re-judge (`result_regrade` with `apply`) removes the bias, since it scores the set-aside trials.

Give every arm a cap its whole matrix fits (the launch estimate prices each arm), so that a cap is a guard that
does not bind, never the thing that ends a comparison.

- **Judging is admitted against the cost cap, before any of a cell's judge calls is paid for.** Judging is the
  engine's own spend, and a cell running when the cap was crossed would otherwise judge on past it. A cell's judge
  phase is priced whole, every call at its client's `price_ceiling`
  times `JUDGE_CALL_ATTEMPTS`, and admitted when that fits what the run has spent (its recorded cells and its
  running ones, a running cell's candidate counted from the rows it returned) beside what the phases already
  admitted hold. A phase that does not fit waits while another holds, since that one's bills may come in under its
  ceiling, and is set aside once none does. A phase is admitted whole, never call by call: a cell judged on some of
  its dimensions is set aside all the same, and the calls it made would be spent for nothing. **So judging stays
  within the cost cap wherever its price ceiling bounds what its calls are billed.** A ceiling can fall short of the
  bill: a model whose rates are an estimate (`Model.ceiling_is_estimate`) may be billed otherwise, and the shipped
  adapter prices a resent request as unbilled (below). A judge that cannot price a call is asked one call at a time, with no other
  phase beside it, each call only while the run is within its cap, so it can pass the cap by that last call alone.
  When the cap keeps such a phase's next dimension unasked after the judge had failed it on one, the cell is the
  judge's fault (excluded as one, and a re-judge recovers it), not set aside, and the stop record does not count it.
  A judged run also starts no new cell once what has landed and what its running cells have spent reach the cap,
  reaching it exactly included: such a cell would pay for its candidate and have its judging set aside. Where it is
  the judging the running cells hold that fills the cap, a new cell waits for a phase to end, since a phase is
  seldom billed all it holds. **So a cap finishes the run when it holds the run's spend and, beside it, the most one
  phase could be billed.** A cell whose deadline strikes while its judging waits for the cap's room is set aside the same way, but stops
  nothing: a phase waits only while another holds room it may not bill, so the cap's shortage was never established,
  and the cells after it are asked of the cap as every cell is. It is not counted on the cap's record either (its
  mark is its count: the summary's `n_not_judged`). So a hung judge call holding its room can see several cells pay
  for their candidates and be set aside this way, within the cap.
- **A cell whose judging was set aside is never scored low.** It asks the judge nothing; it is marked
  (`EvalResult.judging_set_aside`) and left out of the judged readings (its dimensions, pass^k and the composite;
  a trial a check had already failed stays failed, which biases what is left, as above)
  under its own exclusion cause, `cost_cap` ("cost cap" in a report's loss table), while its measures, checks and cost
  count as measured, a report it finished among them. Each of its dimensions carries a judge error that names the
  cap, and a re-judge
  (`regrade`, or the `result_regrade` action, with `apply`) takes it up from the evidence it stored, without buying its candidate again. A resume does not
  run it again: its candidate is measured, so the cell is done. The first such cell stops the run as a crossing
  does (no new cell starts), and the stop record counts the cells (`cells_not_judged`).
- **A run may still land past the cost cap by what its running cells' candidates spend**, and past the
  metered-call ceiling by the running cells' calls: at most `width - 1` cells, plus the one whose landing reached
  the ceiling. A serial run (`measure_latency=True`) has none. A run whose last cell reaches a ceiling stops
  nothing: no cell was kept from starting.
- **A looping cell is bounded by the cell timeout, not by a ceiling.** Nothing inside a cell ends it on its
  spend; a candidate that loops until `cell_timeout_s` is excluded as `cell_timeout`, as before.
- **A candidate's or a simulated user's call nobody can price** (a client with no `price_ceiling`, or one answering
  `None`) is made like any other; the engine's judge call is asked one at a time while the run is within its cap
  (above). An unpriced spend still counts: a capped run stops before its next cell once a recorded result's spend could not
  be priced, because the cap cannot be read against what it cannot count.
- **A kind reports its spend as it lands** (`CellSink.add_spend`, or by wrapping its client in `CappedCompletion`),
  and returns it on its output, which is what the cap counts once the cell's result is recorded.
- **The in-cell cap's names are gone** (`CellSink.reserve`, `CellSink.cost_cap_reached` and `CostCapReached`, all
  removed): count a call's cost with `add_spend` once it returns.
  The shipped adapter's resend of a request a provider refused for a setting it carried is not another attempt:
  the refused request generated nothing and is taken to be unbilled (an assumption no provider documents), so its
  `price_ceiling` prices one attempt per request. **It is not free in time.** A refused send can take up to
  one request timeout before it is refused, and a call makes at most `MAX_RESENDS` of them
  (`threetears.evals.negotiation`, 4) before the one that is served, so an outer wall-clock ceiling around one call
  (a host's own, or a cell timeout sized for a number of calls) allows `MAX_RESENDS` × the request timeout past the
  served request's own: up to `MAX_RESENDS + 1` timeouts per call. A host's own client built on `negotiate` is
  bounded the same way.
- **A candidate's or a simulated user's call whose ceiling is above the whole cap** is made, and the run stops
  `budget_stopped` before its next cell having spent more than the cap on it; a judge call above it is never sent,
  and every cell's judging is set aside. A launch still refuses such an arm before anything is spent (step 3
  below), when its kind prices its calls before launch: a cap smaller than one call cannot bound the run. The
  judge kind's call is priced at the client's `price_ceiling` for the case's prompt times 2 (the judge's parse
  retry, `JUDGE_CALL_ATTEMPTS`), and the judge asks up to `JUDGE_MAX_TOKENS` (10,240) output tokens, so a
  judge-role `price_ceiling` well above what 10,240 output tokens plus the prompt cost at the model's rates is
  pricing a larger output cap than the judge sends.

**What stopped the run is recorded as a typed record, from the counters.** `EvalRun.budget_stops` holds one
`BudgetStop` per ceiling that stopped it: the `currency` (`cost_usd` or `metered_calls`), the `ceiling`,
`landed_at_stop` (what had landed when the stop was decided), `landed_final` (once the running cells finished),
`cells_in_flight`, `cells_not_started` and, for the cost cap, `cells_not_judged`. The overshoot is
`landed_final - ceiling`, derived and never stored; it is negative when the cap stopped the run by setting a cell's
judging aside before the cap was reached. When both ceilings are reached at the same boundary, both are recorded. The
run's summary prints one line written from the records, never from prose, for example `stopped by its metered-call
ceiling: 40 of 40 at the stop, 47 once 3 running cells finished (+7); 12 cells not started`, which ends `; 2 cells
not judged, as the cap had too little left for their judging` when the cost cap set any aside (`as the cap refused
their judging` where the refusal it records, below, was for something it could not price); money reads as `$`.
**The hold the cap refused is stated, so the cap can be sized from it.** When the cost cap stopped the run by
refusing a running cell's judging or a claim criterion, its record also stores the first hold it refused,
`refusal` (a `HoldRefusal`; absent when no hold was refused): its `phase` (`rubric_dims` or `claim_criterion`, with
the `criterion`), its `cause`, the `hold` the phase asked for (its price ceiling, in dollars) wherever the phase was
priced, and, for a cap that was short of it, what it had `left` for it (the cap less what had landed, what the
running cells had spent and what the admitted phases held). The causes:

| cause | what refused the hold | figures |
|---|---|---|
| `short` | the cap had too little left for a priced hold | `hold` and `left` |
| `unpriced_phase` | the phase, or a call or bill of it, could not be priced, so it was sent a call at a time and refused once the run's spend reached the cap | `hold` where the phase had one |
| `unpriced_running` | the running cells' spend could not be priced, so the cap could count nothing beside the hold | `hold` where priced |
| `unpriced_result` | a recorded result's spend could not be priced, which refuses every hold | `hold` where priced |

The stop line ends with the refusal in the cause's words, for example `; the cap first refused claim criterion
research.claims, which asked it to hold $4.85, the most it could cost, with $4.82 of the cap left for it`, and the
run's log line at the refusal states the same, each later refusal in the run on a line of its own. For `short`, a cap
that leaves `hold` beside a cell's other spend admits that phase; for the unpriced causes, the cap cannot admit any
hold until what could not be priced is priced. A record stored before the field has none.
**A claim criterion's hold is the most its grading can cost**: every call of each step at every attempt and every
repair item its budget allows, each at the call's output cap and its prompt's bound (one token a byte, at the
highest rate its row lists). A verify call's evidence is bounded by the documents' own characters: the bytes of the
widest characters the page budget lets the step read of each document, as written or after NFKC normalisation,
whichever is more, and a line under its id for each sentence the selected tiles can show, never every sentence of
every document. A web check's windows are bounded at four bytes a character and a line every two characters, since
its pages are not fetched when it is priced; a re-grade over stored searches prices the windows it stored. A run the wall-clock budget stopped has no
record, and its `budget_stop_reason` says so. A run the account's refusal or the unserved-model circuit stopped first
ends `exhausted`, but when the cost cap then set a running cell's judging aside it keeps the cap's record in
`budget_stops` all the same, so the count of the cells left unjudged is not lost. That record is a count beside the
stop, never the stop: no stop line is written from it. The run's error names what gave out and how many cells the cap
left unjudged, its job status is that error, its summary's `stopped_because` is `None`, and its results line counts
the cells not judged. So `budget_stops` no longer means a ceiling stopped the run; read `status`. A resume moves the records to the lifetime entry of the holding
they stopped, so the run itself only ever describes its current holding.

**The metered-call ceiling.** `max_metered_calls` bounds the third-party calls a run's tools may make, counted at
the host's action dispatcher (`MeteredCallLedger.admit`). It counts landed calls, those of the recorded cells
(`MeteredCallLedger.land`), and stops new cells as above. `metered_calls_refused` (on the run and on each cell) now
counts only the one refusal that remains.

**An uncapped run** (the host's cost enforcement off) records `max_cost_usd` as null and
`max_cost_usd_origin` as `uncapped`. When a bisection compares spend ceilings, it reads that
run's ceiling as the level `uncapped`, so two uncapped runs agree and an uncapped run differs from a capped
one. Only a run that recorded no ceiling and no origin is undecided. Either way it is a plain fact about the runs: the
ceiling is no dimension of the rig, so it splits no cell and no confound list names it.

**The quick path's cap.** An `Eval` runs uncapped unless given `max_cost_usd=`, and the summary
says which. The cap is the per-run cap above, counting each result's reported spend (the runner's, and the
judge's); an eval of several arms splits it equally across them. The candidate cannot be priced before it is called, so
the cap is read between cases against the results already recorded. A run can overshoot by the cases running when
the cap is reached; `measure_latency=True` runs one case at a time and has none. A runner that returns no `Answer` and calls no `Model` is invisible to it, and the summary says so.
A judge's examples, graded once the arms have run, draw on what the arms left of the whole cap, read the same way
before each example's call: the call that crosses it lands, so the eval can end over its cap by that call, and the
examples' line says what the eval landed against it. Spend nobody priced, the arms' or the examples', stops the
grading instead, since no cap can bound it, and the line says that.

**The wall-clock budget.** Each run's job also runs under a time budget sized to its matrix (cases × k ×
the cell timeout, plus a margin, clamped between a floor and an 8-hour cap). When it binds, the run ends
`budget_stopped` too, not `failed`: like the cost cap, it is a bound someone set doing its job, and the
results already delivered are kept and counted in the run's completeness record. `budget_stop_reason` tells
the two apart (a clock stop's reason opens with `wall-clock budget`), and `error_details` stays empty,
because that list counts faults.

**A report's two time bounds.** Writing a campaign report runs under two bounds the host sets. Its preparation (the
evidence, the snapshot, the client) makes no model call, so it runs under its own short bound,
`AnalysisGeneration.preparation_budget_s` (default `ANALYSIS_PREPARATION_BUDGET_S`, 900 s); one that outruns it ends
the attempt `failed` with nothing spent. The writing itself runs under the job's `budget_s`, which the host derives
from the engine's own worst case: every analyst round, revision, bounce and editor review the writer's limits allow,
times the host's bound on one request. Set it above that ceiling, with headroom, so a paid write is never cut short
([deriving your budgets](adopting-a-host.md#deriving-your-budgets-from-the-engines-ceilings)).

**The cell deadline.** Each cell runs under a deadline: the kind's own (its launcher's
`KindWiring.cell_timeout_s`, else 600 s). A cell that outlives it is excluded as `cell_timeout`. A launch can
name `cell_timeout_s` for a long-horizon run, up to the host's `LaunchSettings.max_cell_timeout_s`. A host that
declares no ceiling lets a launch only lower the kind's deadline. The job's wall-clock budget is sized from
the deadline in force. The run records it as `cell_timeout_s`, with `cell_timeout_s_origin` (`launch`, `kind`
or `default`). A run its host assembled without a launch records neither, and its deadline reads as unknown,
never as today's default.

**Wall time.** A run executes its cells (case × repeat) in a shuffled order, several at once: as many as its
kind declares it is safe at (`CandidateKind.max_concurrent_cells`, handed to the launch as
`KindWiring.max_concurrent_cells`; a kind that declares nothing runs one at a time), never more than the host's
ceiling `LaunchSettings.max_concurrent_cells` (4 by default). A cell's judge calls run up to `judge_concurrency`
at once. Estimate a run's wall time as cases × k × the time one cell takes, divided by the width: 30 cases at k=3
and 6 s a cell is a little over 2 minutes at a width of 4. The arms of one launch share one width by default
(`arm_schedule` `interleaved`: their cells are taken in turn, case by case), so a launch loads its providers no
more than one run would, and two arms take about twice one run's time. `concurrent` runs each arm at its own width
beside the others, in about one run's time, with every arm loading its providers at once; `sequential` runs one
arm after another. A launch that declares latency under test (`measure_latency=True`)
runs its cells one at a time and its arms one after another, with no other run beside them: the same run
then takes about 9 minutes, times the number of arms. The cost cap and the metered-call ceiling are read between
cells at any width, so a run lands past one by at most the cells running when it is reached (above). A host with its own
pool or queue supplies a `CellExecutor` on `LaunchHost.cell_executor`.

**The out-of-run cap** is `LaunchSettings.max_out_of_run_cost_usd`. It bounds every call the engine makes
outside a run (below).

**A host with no metered tools** sets `LaunchSettings.max_metered_calls=None`: its runs record a
ceiling of `0` with origin `none_declared`, and a metered call that happens anyway is refused at dispatch and
counted on `metered_calls_refused`. That is the one in-cell refusal left, and it is no budget: it catches a wrong
declaration, so it stays, and no between-cells stop is read from it.

## Every arm is priced before any launcher runs

**Every arm is priced before any launcher runs, by one rule.** In order:

1. **Plan.** The engine asks the kind what each arm will run (`LaunchableKind.plan_arm` → `ArmPlan`: for
   an arm over stored cases, how many of the template's stored cases it plays, for a generating arm at
   most `n_variations`; the model; the judges it will be scored by, resolved with `plan_judge`; and its
   simulator). Then it asks the host's client factory whether each provider still serves the arm's candidate,
   judge and simulator models (the served-model check, below), with or without a cap.
2. **Price.** Under an enforced cap, it prices each arm with the host's `LaunchHost.launch_pricer`
   (`ArmQuote.case_source` says which). `threetears.evals.ops.history_launch_pricer` bounds it by the upper
   end of the band of runs launched the same way — template, model, cassette mode, the model each scored
   dim was judged by, the simulator that ran, resolved apparatus settings — or by its central estimate plus
   3%, whichever is higher: that cap figure (`ArmPrice.predicted_usd`) is what the cap is checked against,
   so an arm whose history barely varies needs a cap at least 3% above its estimate, and the band as the
   history computed it stays beside it (`low_usd`, `central_usd`, `band_high_usd`). The band is a 95% prediction band
   read on the log scale, since costs are positive and a few long conversations cost several times the rest.
   With three past results it is wide on the high side (three costs of $0.10, $0.20 and $0.30 put a
   15-observation arm's upper end near $59), so a capped launch on thin history can be refused. It treats
   each observation as independent, which repeats of one case are not, and says so (`band_basis`).
   A template's new revision (what a definition reset writes) has no history of its own, so while it has no
   priced result it is priced from the revision before it, walking back one revision at a time, and the basis
   opens `priced from revision 1 of '<name>': this revision has no priced result yet; model, judge, simulator
   and apparatus unchanged (...)`. The walk crosses a step only where the template's candidate kind, judged
   dimensions with their judge pins, conversation shape, world seed and allowed tools are equal, and draws only
   on runs launched as the arm will be; a step changing one of them leaves the arm unpriced, naming what
   changed, as does an earlier revision priced only under another judge, simulator, rig or model. The case
   count is not compared: the price scales per-observation cost to the arm's own cases. This is pricing only;
   analysis never pools two revisions.
   A template with no priced result of its own or of an earlier revision borrows from its siblings: other
   templates in the scope of the same candidate kind (not revisions of its own), drawing only on their runs
   launched as the arm will be (model, cassette mode, judges, simulator, apparatus and overlays) on the arm's
   subject. A sibling whose judged dimensions with their judge pins, conversation shape, world seed, allowed tools
   or kind spec differ is not drawn on, and is named: the price is per case, and a case's cost is not scaled across
   such a change. The price's `method_id` is `borrowed-history`, where a template's own history reads
   `usage-history`; its basis opens `borrowed from template '<name>' ('<id>'), <n> result(s): ...`,
   and a capped launch admits against it as against any price. Its band holds only if the arm's cases cost as the
   siblings' do, and the basis says so. It runs to the outer ends of a band over the siblings' observations and
   one over each case's mean cost, never nearer its centre than 3% either side, so it is never narrower than a
   direct estimate from the same results. It needs results over at least three cases. A borrowed figure budgets a
   launch only; nothing pools it into a reading. An arm with neither its own nor a sibling's priced history reads
   unpriced, and its basis says what each lacks, naming a sibling that differs in a launch condition, its subject
   or its template.
3. **Refuse.** First, whatever the cap, it refuses an arm naming a model its provider's list does not name
   (`ArmPlan.served_checks`). Under a cap, it refuses an arm whose largest call cannot be priced
   (`ArmPlan.call_unpriced`, an `UnpricedCall` naming the call and why): unknown is not $0, and that one call
   could pass the cap. Then it refuses an arm whose largest call is priced above its run's cap on its own
   (`ArmPlan.call_ceiling`): a candidate's or a simulated user's such call the run would make and stop
   `budget_stopped` having spent more than the cap on it, and a judge call above the whole cap would set every
   cell's judging aside after its candidate was paid for, whatever the arm is predicted to cost in all. The kind prices it right after planning (`LaunchableKind.price_largest_call`), on the clients the
   cells will call through, built as a cell builds it, each client's prices brought up to date first
   (`refresh_prices`): a launch or a resume in a process that has read no price catalogue yet reads it here,
   rather than finding every ceiling unknown. A call a client still cannot price after that (the catalogue could
   not be read, or holds no row for the model) is the kind's `UnpricedCall`:
   - **The judge kind** prices each case's judge call exactly and keeps the largest. What lowers it: a cheaper judge model, shorter frozen
     evidence on the largest case, or a judge-role client priced at the output cap the judge asks for.
   - **A subject kind** (a persona, a classifier, any kind whose launcher builds its judge with
     `build_judge_service`) cannot price its largest call: its judge and simulator prompts carry a transcript
     that does not exist yet. It prices a **floor** under it instead, with `price_subject_call_floor` (from
     `threetears.evals.run`), and the ceiling says so (`CallCeiling.lower_bound`, reported on the estimate as
     `call_ceiling_lower_bound`). Each call is priced with every part its cell fills left empty — the
     variation, the goal-state outcomes, the kind's subject, case material and transcript — and everything
     else as sent: the dim's instructions and reply contract, the template's intent, every heading, the reply
     format and every parse-retry attempt. That is the smallest request the cell could send, and every real one
     is it with text added. The judge's floor is the largest dim's, since every judged case makes every dim's
     call. The simulated user's is the smallest actor's utterance call, counted only when the conversation is
     bound to make one: not when every round up to the turn limit is the world's, or round one is the only
     actors' round and an opener can end it. `llm_decided` scheduling calls are not priced. The arm's floor is
     the larger of the two.

     The floor is sound on a client whose `price_ceiling` does not fall as a prompt grows, which holds for
     any ceiling priced from a bound on the prompt's length and a fixed output cap. It catches the ceilings the
     output cap and the retry multiplier dominate, whatever the transcript. A ceiling
     a long transcript dominates it cannot see: a floor under the cap admits the arm, and the cell makes that
     call anyway. Its spend lands when it returns, and the cap is read before the next cell starts, so the run
     can land past the cap by the calls in flight. A candidate's own calls are the kind's and are not priced. Wire it as
     `price_largest_call=lambda request: price_subject_call_floor(eval_host, request, judged_artifact=...)`,
     with the `eval_host` your launcher builds its judge and simulator clients on and the declaration it hands
     `build_judge_service`. The simulator client comes from the host's factory in the `simulator` role, for
     the planned simulator model.

   The refusal names the call, its ceiling and the cap one such call needs (rounded up to the cent, plus the
   arm's predicted spend for room around it, or the host's operator when that is above the host's ceiling),
   and what lowers the ceiling. A floor's refusal says "even the smallest such call this arm could make" is
   priced above the cap, and its remedy names the floor as a cap to exceed, not one that would be enough,
   since the real call adds its transcript on top. A kind that does not price its calls before launch
   (`price_largest_call=None`) is not checked here: a cell makes such a call when it reaches it, and the run
   stops before its next cell once the cap is spent. Then
   it refuses an arm predicted above its run's cap, or one
   nothing can predict — no pricer, no plan, or no history to bound — whose cap the run would merely inherit.
   An unpriceable arm under a cap the launch named runs under it. The estimate reports each arm's largest
   call as `call_ceiling_usd`, and `call_ceiling_lower_bound` when that figure is a floor. With no cap in force
   there is nothing to check a ceiling against, so an arm whose largest call cannot be priced is admitted.

**The served-model check.** A model a provider has retired answers every call with an error, and a run of it
would judge each empty reply as the model doing badly. So admission asks the host's client factory, through its
optional `model_listing(model, *, role)` (the `ModelListingReader` port, found by `isinstance`), what the provider's own list of the models it serves says of each model
an arm names: the candidate, every judge model and the simulator model. The candidate is asked in the role its kind
calls it through (`LaunchableKind.candidate_role`: the judge kind's is `judge`). A candidate the host calls through
its own route is asked with no role, and only the host's factory can say where it goes: the shipped `Clients` does
not route it, so it answers nothing, and the check is reported skipped rather than read from a list of a provider the
candidate may never be sent to. A host turns the check on in one line: `candidate_role="<factory role>"` on its kind's
launch entry when the candidate goes through a factory client, or a factory `model_listing` that answers for
`role=None` ([adopting a host](adopting-a-host.md#bringing-a-provider)); the skip notice names both. Until one of
the two is in place, every launch of such a kind carries the notice, and its candidate is checked by nothing but
the unserved-model circuit once it runs. The shipped `Clients` reads OpenRouter's model list, which is the price catalogue its
models share, so one read serves this check and the pricing after it: rows younger than the catalogue's
`refresh_after` are kept, older ones fetched again. A model that list does not name is refused, naming the model
and the provider. So a model the provider retired within the last `refresh_after` (six hours by default) can pass the
check; its run's cells then meet the provider's answer, and the unserved-model circuit stops the arm (three cells in a
row, [adopting a host](adopting-a-host.md)), which is the backstop. A list that cannot be read, or whose refresh failed so it is not current, leaves the arm admitted,
and the check skipped is said with the reason on the estimate (`ArmEstimate.served_check_skipped`, and its text),
on the admitted launch (`AdmittedLaunch.notices`), and on the answer of `run_launch`, `sweep_launch`,
`sweep_resume` and `job_resume` (`JobsStarted.notices`). A model
whose provider the factory reads no list of (a direct Anthropic or OpenAI model, an OpenAI-compatible `base_url`)
is not checked, and neither is any model of a factory without `model_listing`, such as a host's own adapter. A
price from past runs never stands in for this check.

Every arm is planned before any is priced, so `plan_arm` is where a kind makes its request-level refusals
(no model and no default — `require_candidate_model`, the tail's own refusal — a judge or simulator it
needs): the operator hears those before any "cannot be priced". The launch tail holds each launcher to its
plan (no more cases, no other model, judges or simulator), and refuses an arm that was never priced under
an enforced cap — a host composing its own launch through `launch_as_group` prices its arms with
`price_arms`.

**Estimating without launching.** `launch_estimate` (`quote_launch` in `run`) runs the same steps
read-only and reports each arm's price and the launch's verdict, word for word. Hand its result to a cost
pivot as `predicted_cost`, and each prediction sits only in the cell of its model and template. Once the
launch ran, pass its run ids as `launched_run_ids` too, and each predicted cell says how many of its
observations came from other runs — the history the prediction was drawn from among them.

**The cap a judged run finishes under is larger than its price.** Its cap must hold, beside what the run spends, the
most one trial's judging could be billed (above), so a cap set just over the estimate can stop a run with most of it
unspent. Each run records the largest hold its judging asked for (`EvalRun.largest_judging_hold_usd`), and the
estimate adds the largest of the runs it is priced from to the cap figure: `finishing_cap_usd`. It says so, and says
when the launch's own cap is below it: `a cap of $0.31 lets it finish: ...`. The figure is never below the most one
call is reserved at, since a launch refuses a smaller cap than that, and it is left out for an arm no cap would launch
(a call nothing can price). It can be above the host's own ceiling (`host_ceiling_usd`), which a launch cannot raise, and
the estimate says so. Where no run it is priced from recorded a hold (runs stored before this was recorded, run
uncapped or lost), the figure leaves judging out and `finishing_cap_lower_bound` is true: the arm may need more, by an
amount nothing says yet. The launch refuses nothing on it: a smaller cap is admitted, and bounds the run as any cap
does.

**What the launch could detect.** Beside the price, the estimate's `detectable_effect` block says, per
reading a comparison would test, "with N cases and k repeats this campaign can detect Δ ≥ x (from runs …)".
Δ is the smallest true difference called four times in five were the campaign decided on that reading, at the α/m the first step of
Holm's correction asks of the family: a yes/no reading by the paired sign-flip that calls it, any other by the paired t-test. Its variance comes from earlier runs of the same template: the repeat
noise, and how far two arms disagree about one case (measured where two earlier runs launched differently
shared cases; otherwise one arm's case-to-case spread, counted twice). With no earlier run, or no repeated
cases, a reading says it cannot estimate and why; no default variance is ever used. The block states its
assumptions, among them near-normal per-case differences and that only the one comparison differs. **For a share that is no yes or no (a share of an answer's claims) Δ is the least the launch could detect, not what it
will.** The figure plans the paired t-test, and such a share is called only where its bounded interval excludes zero too
([why](measuring-soundly.md#a-floor-is-held-only-on-the-bounded-interval)); that interval needs more cases. At the
stated Δ, 20 to 80 planned cases separated a rate 37–62% of the time in simulation, against the 80% stated, and
the bounded interval reached 80% at one and a half to two times the cases. Each such line says so. The trial pass rate leads
the block (`lead`): the gap a campaign decided on it alone would call better or worse four times in five, at its first look
with no number of looks declared, and the larger one the stricter test a margin or a floor is read by calls as often. Every further
row a campaign is decided on makes the gap it needs larger. The block
reads every earlier run's results, a page at a time, keeping of each result only its per-case values, so its memory
holds a page of results and those values (a few of them per reading), never the results themselves. Its read time still grows with the history, so for a template whose earlier runs
(archived ones left out) hold more than `PLANNING_READ_BUDGET` results by their matrices, or by their stored keys, it
reads none of their results and says so in its `cannot_estimate`,
naming the budget and how to narrow (archive earlier runs it need not plan from); the price is still estimated
and returned, since it does not depend on the block. `detectable_effects` called
on its own refuses past the budget, as the read tier's aggregates do.

A host therefore prices no arm itself: a wrapper that priced assembled runs would be a second rule, and a
second pricing of the same arm.

## Spend outside any run

These engine calls have no run around them: a launch's case generation (an `llm` variation axis's writer),
the rubric proposer (`propose_draft`), a campaign report, a judge repeat, a second judge and a judge
temperature comparison. Each is bounded before it spends: in dollars against the out-of-run cap under enforcement,
or, for a report, against the report budget the host sets (dollars, or tokens and turns). Every one is ledgered
either way.

**Priced in the call, spent in the job.** No transport call waits on a model, so every one of these that an
action starts is split where its spending starts. The action's call makes the refusals, prices every call against
the cap and admits them — a launch also prices every arm and takes its room under the admission ceiling — and
refuses there, with nothing spent. The work that spends runs as a job (see
[Operations and jobs](serving.md#operations-and-jobs)): a launch's case generation runs in the
launch's job, before its runs start; a second judge's and a temperature comparison's calls in theirs. A job refused
part-way — a kind's launcher refusing an arm, a provider refusing the account — ends `failed` on its record, and
what it had spent is in the ledger as it went.

**Planned, admitted in the call, made in the job.** Every one of these calls is a public plan before it is
anything else, so the call can price it. The package never plans, admits and makes a call in one step: a
planner returns the `PlannedCall` (`gen.plan_draft` for a proposal, `kernel.plan_variation_calls` for a
generation), the caller quotes it and admits it under its `OutOfRunBudget` in its call, and the executor
(`gen.propose_draft`, `gen.generate_variations`) takes the admitted call and only makes it, on the client it was
priced on. The engine's own jobs (a second judge, a judge repeat, a temperature comparison) admit in their call
the same way, and each has an estimate that quotes the same plan. Writing a report is the one exception: how many
turns it takes is the analyst's to decide, so its job admits each turn against the report's budget before sending
it.

**Case generation.** Generation runs before any run exists, so its calls are outside every run's cost cap
and metered-call ceiling. In the launch's call, the engine builds the writer from the host's client factory,
plans every `llm` axis's call, and admits them together on that writer (`price_ceiling`) against
`LaunchSettings.max_out_of_run_cost_usd`, so a generation the cap cannot pay for is refused before the launch
returns. Each arm's request carries the admission (`LaunchRequest.generation`); the launcher makes those calls
and no others, and each is ledgered as an `OutOfRunSpend` under the launch's group. The launcher's side is in
[Generating cases at launch](adopting-a-host.md#generating-cases-at-launch).

**A rubric proposal.** A host plans it with `plan_draft(axis=..., ...)`, which refuses an overriding
proposer prompt written for another draft shape before anything is priced (see
[the engine's prompts](adopting-a-host.md#the-engines-prompts-shipped-defaults-optional-overrides)), admits the call with
`budget.admit(client, "proposer", [call])` in its action's call (refusing there, with nothing called), and makes
it in the action's job with `propose_draft(client, admitted, budget=..., axis=..., subject_id=...)`, which
releases the client. A client admitted and never made is the host's to release.

**A campaign report.** Writing a report (`analysis_generate`) is held to the report budget the host sets, never to
a figure a caller passes: an action caller cannot raise spend. The budget is dollars, or tokens for a model the host
has no price for, declared as one or the other, and either may carry a turn cap (`ReportBudget(usd=10.0, turns=60)`):
dollars bound what a report spends, never how many turns it sends, so the turn cap is what bounds how long it runs
and what `writer_ceiling_s(..., turns=)` counts. Every turn, the analyst's and the editor's, is admitted on
its bound before it is sent, and a refusal sends nothing. On rates the host guarantees the budget can refuse a turn but
never overshoot on one; on rates it does not, the bound is an estimate, and the report says its cap was checked
against estimates.
In dollar mode an unpriced turn is refused; in token and turn mode it is written, and the page says the report is
unpriced. A budget that stops the writing keeps the last reviewed draft. `analysis_estimate` answers the budget as
the bound. What each role, round and turn cost is on the stored report, and its made line prints the total. The spend is ledgered
once, under purpose `analysis`, when the job ends, so `scope_out_of_run_spend` reads it; an unpriced share is
ledgered as unpriced, never as `$0`.

**Judge repeats.** A judge repeat (`judge_repeat`) is held to the same cap, every call — parse retries
included — priced and admitted before the first is sent, and ledgered under purpose `judge` with the run's
id. (What a judge repeat is for is in
[Reading reports](reading-reports.md#how-far-a-judged-score-can-be-leaned-on-evidence-tiers).)

**Second judges.** A second judge (`judge_second`, `judge_drift_check`) is held to the same cap, priced and
admitted the same way, and ledgered under purpose `second_judge` with the run's id. It is measurement cost on its
own line: never in a result's `cost_usd`, never in the run's judge spend. `run_get` shows it as
`second_judge_cost_usd`. The pass's own report — what it called and what that cost — is on its record
(`EvalSecondJudgePass`), which `job_poll` reads.

**Judge temperature comparisons.** `judge_temperature` is held to the same cap the same way and ledgered under
purpose `judge`; its record (`EvalJudgeTemperatureCheck`) keeps every answer and its spend.

**A host's own `spend` actions.** A host's own `spend` action is held to one rule the engine checks: its call
makes no completion request, so it prices and refuses in the call and spends in a job (`start_action_job`). How
far it meters what that job spends is the host's handler's; the jobs conformance kit
(`jobs_conformance_cases`) shows the call spends nothing and the job reaches the work.

**Reading it back.** What was spent out of run is read back by `scope_out_of_run_spend` — the
`scope_out_of_run_spend` action, and the CLI's `spend` — narrowed by purpose, launch group or template.

**A ledger write that fails.** The row of a call the store would not take is logged at ERROR — and raised, for a
call that completed — and kept on the budget (`OutOfRunBudget.unrecorded`), so a judge repeat's, second judge's
or temperature comparison's own report still counts that call and its cost rather than a total missing it. What
reads the store alone, `scope_out_of_run_spend`, cannot see it: the log line is where it is.

## How a result's cost is counted

Each completion your client returns names its own `price_source`; the engine stores what it is told and
never assumes a provider. Your kind reports its own calls' spend only as usage rows
(`CandidateTelemetry.usage`), each call's dollars as your client priced them; the engine derives a
result's `cost_usd` from those rows and its background work's (`async_deliveries`, see
[background work](adopting-a-host.md#background-work-payloads-and-spend)).

**An `Eval`'s runner reports its spend by calling a `Model`, or by returning an `Answer`.** Every call a runner
makes through `threetears.evals.Model` lands as the cell's `candidate` usage row, priced as the client priced it.
For any other client the engine sees only what a plain function returns. Return `Answer(value, model=..., input_tokens=..., output_tokens=..., cost_usd=...)`
and the call becomes the cell's `candidate` usage row: `value` is graded as a plain return would be, the
result's `cost_usd` is derived from the row, the summary prints `candidate spend: $... over N call(s)`, and
an eval of several arms tests their spend against the control. A field left `None` is unreported, not zero.
Pass `served_model=` too, the model the provider's response named: without it the run records only the model
asked for, and its summary says which model answered is unconfirmed
([Reading reports](reading-reports.md#which-model-answered)).

**Every surface that states what an arm costs reads `production_replicating_cost`**, the spend of the roles
production runs: the contrasts, each decision-surface cell, its cost column and a frontier's cost axis (which
refuses `cost_usd`); the report heads it `Production cost`. `cost_usd` and `program_cost` also sum what a judge
spent, which is measuring cost: never tested between arms, and labelled `Measuring spend` wherever shown, except in a campaign whose every result is judge-kind (see below), where those dollars are the arm's own spend and read `Spend, all roles`, `Program spend`, `Total spend` and `Mean spend per result`. A judge campaign is the one place the judge is the subject: every call its cells make is the judge under test, metered under the judge role, so there that role is what the arm costs (`production_replicating_cost` reads the result's `candidate_kind`). Money reads
one way per set: a column, an axis or a family of figures is spelled by one rule throughout. A cost per reply reads
per 1,000 replies, on every table, chart and page of a campaign alike, and per 1,000,000 where cents would say too
little: where, per 1,000, any of the amounts is under a cent, or all are under ten cents, or all are under a dollar and
a change between them, or an end of its range, is under a cent. So $0.045 and $0.044 per 1,000 read `$45.00` and
`$44.00` per 1,000,000, $0.03 beside $3.48 stays per 1,000, and a change under a cent beside costs of dollars reads `under $0.01`, since it does not matter there. The heading
says the count (`Cost per 1,000 replies`, `Production cost, per 1,000,000 replies`), and a total is never scaled.
Where a report's prose types the count itself after a figure key (`{...} per 1k calls`), the amount is written on that
count.

**Money reads by one rule everywhere** (owner ruling, 2026-12-24): cents under $100 (`$16.23`, `$5.00`), whole dollars
from $100 (`$4,576`), never one decimal. Each amount is decided by its own size, by what it reads as once rounded, so
$99.996 reads `$100` and `$4.69` can sit beside `$135`. An interval's ends, a difference and a price a month
read by it too, a difference with its sign (`+$0.49`). An amount cents would write as nothing reads `under $0.01`, and only an
exact zero reads `$0`; a cost of something is stated per 1,000,000 of it before it comes to that. What somebody sets
or a call is quoted at, a cap, a budget, the most a turn can cost, keeps two significant figures under ten cents
(`$0.012`), since it is typed back; a price per token or per million tokens is the provider's figure as given.

**What an arm costs and what the program spent count different results.** A comparison cost — the
candidate's own spend, `production_replicating_cost`, and every mean of it (`mean_prod_cost_usd` in a run
summary, a frontier point's cost, an analysis cell's) — reads only the turns the candidate took. It leaves
out a result the harness faulted, since a cell an apparatus fault cut short spent less than a whole one and
would let the rig make an arm look cheaper. It also leaves out a call the candidate's model refused straight
away, which took no turn. Program spend (`cost_usd`, `total_cost_usd`, `mean_cost_usd`, a `cost_usd` pivot,
the `cost_usd` history series, an analysis cell's or bar's `cost_usd`, the budget view) keeps both, because those
dollars were spent. `n_prod_cost_usd` counts what the comparison figure rests on.

**A production-replicating cost names what its run moved off production.** It is what production
would spend only for a run that set nothing: a model the launch named, an overlay set off its default, or
an apparatus setting that strips the candidate's learned state each make it the cost of something
production does not run, and the error has no reliable sign. So every surface that shows it carries the
run's production footing, read off the host's sweepable declarations
(`SweepableRegistry.production_footing`): a bundle's `RunSummary.production_footing`, the
`prod_cost_footing` on each `run_summary` row and in an analysis run index's key metrics. It names the
inputs the run `moved` (with their levels), the levers whose departure nothing records (`unchecked`), and
the inputs `held`; only an empty `moved` and an empty `unchecked` say the cost was measured at production's
configuration. A lever with no `departs_production` reader is read by the engine's rule: unset is the
subject's own setting, a value is unchecked, so a lever you declare reaches the disclosure with nothing
else edited. Declare `departs_production` on a lever to decide its value against production, and on an
apparatus input that moves the candidate off its production footing. A run whose writer recorded no
origin for the candidate model (a run its host assembled without a launch) reads its model as unchecked; a
summary built from a run read without its host payload carries `None`, "nobody checked".

A cost pooled over runs carries every run's footing (`PooledProductionFooting`, run id to footing), and says
where the runs ran at different footings rather than merging them: a frontier point's cost axis and its
verdict (`FrontierPoint.production_footing`, when the frontier is given the host's profile; the bundle's
frontier always is), and each analysis arm (`AnalysisContextBundle.arm_production_footings`), whose cells,
contrasts and bars on `production_replicating_cost` pool its runs. A code-only report says per arm what its
runs set, left unchecked, or that they moved nothing.

**A cost pivot says what its cells pool.** `scope_pivot(metric="cost_usd")` averages measuring spend, so each
cell names the role sets its dollars were summed over (`cost_compositions`, with `cost_compositions_differ` when
they are not one set: a cheaper cell may only have priced fewer things). A cell pooling a replayed run with a
live one is `withheld`, because the mean of the two is neither one's spend; put `cassette_mode` on an axis to
read each alone. A cell whose observations carried a seeded or
replayed delivery counts them (`n_substituted`) and says its dollars leave that spend out; one built only from
such observations says it is no live run's spend.

**Unpriced is a state, never zero.** A call your client could not price (a local model, say), or
background work's paid calls that report no `money` and that a run with declared rates has no rate
for, leaves the result's `cost_usd` as `None`. A reported `money` wins over the run's rate.

- Every cost aggregate leaves such a result out of its dollars and counts it beside them (`n_cost_usd`,
  `n_unpriced`).
- A capped run stops on its first unpriced result, because a cap cannot enforce a ceiling on spend it
  cannot count.
- An uncapped run carries on and counts them.
