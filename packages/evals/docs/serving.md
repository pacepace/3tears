# Serving: the command line, the actions and MCP

**For** anyone at rung 4b who wants the team to read an eval's runs, run evals from CI, or let an agent launch and
read them, and anyone mounting the same commands under their own app. **Answers:** how a file runs from the command
line, how runs are kept and read back, how [`examples/4-booking/serve.py`](../examples/4-booking/serve.py) serves
them, what each host command does and exits with, and how operations, the action catalogue and the FastMCP
transport fit together. Evals are administrative: these surfaces are for the people and agents who build and judge
your app, never its end users. The terms are those of [Concepts](concepts.md).

## Running a file

`python -m threetears.evals FILE` runs every eval a `.py` or `.toml` file declares:

- **A TOML file** declares one eval ([rung 0](building-an-inventory.md#7-write-it-down-and-run-it-15-min)).
- **A Python file** is imported, and every `Eval` it defines at module level runs, in the order it defines them. No
  `asyncio.run` is needed in it ([the ladder](ladder.md)).

Each eval runs into its default store (`.evals/evals.sqlite` under the directory you run from, in a scope named after
the eval), prints its result quietly (`FILE --verbose` prints it whole), and writes its report to `.evals/reports/<name>/`.
The exit code is the worst of the evals' (the [table below](#exit-codes)): `4` when a comparison's gate failed or one
arm missed a bar registered for it, so a CI step that runs an eval file fails on a regression, a breach, a guardrail
not shown held, or a missed bar, or because the code changed since the cases it reads ran ([`gate`](#gate)). Any other
first
argument is a host command ([below](#the-host-commands)).

## Keep your runs, and read them back

A kept run is found again by its scope (`scope=`, the eval's name when you name none), and kept runs have a history:
how a reading moved from one run to the next. This script keeps its runs in a file of its own and reads that history:

```python
import asyncio

from threetears.evals import Eval
from threetears.evals.ops import scope_history
from threetears.evals.quick import as_host
from threetears.evals.run import run_blocking
from threetears.evals.storage import SqliteDocumentStore

CASES = [
    {"id": "double-charge", "ticket": "I was charged twice for March.", "queue": "billing"},
    {"id": "export", "ticket": "The export button does nothing.", "queue": "bug"},
    {"id": "locked", "ticket": "I'm locked out after too many login attempts.", "queue": "account"},
]


async def route(case: dict) -> str:
    """Route a support ticket to billing, bug or account."""
    text = case["ticket"].lower()  # your prompt and model call go here; a keyword script stands in
    return "billing" if "charged" in text else "bug" if "button" in text else "account"


def correct(case: dict, answer: str) -> bool:
    """Whether the ticket went to its queue."""
    return answer == case["queue"]


async def main() -> None:
    store = SqliteDocumentStore("triage.sqlite")
    ev = Eval(CASES, route, [correct], k=2)
    await ev.run(store=store, scope="tickets")
    host = as_host([ev], store=store)
    history = await run_blocking(host.blocking_executor, scope_history, host, "tickets", metric="correct")
    for series in history.series:
        for point in series.points:
            step = f", {point.regression.label} from the run before" if point.regression else ""
            print(f"{point.created_at} {series.model}: correct {point.value:.2f} over {point.n} result(s){step}")


asyncio.run(main())
```

Run it twice. The second run reads the first run's results from the file, because they are stored there:

```
2026-10-14T18:28:17.246834+00:00 route: correct 1.00 over 6 result(s)
2026-10-14T18:28:19.915241+00:00 route: correct 1.00 over 6 result(s), not_separated from the run before
```

- **`as_host([ev], store=store)`** is the host the eval built for its run. Any later program reads the runs through
  it: the same graders, over a store opened on the same file.
- **`scope_history`** follows one reading over time, one series per runner, oldest run first; name a grader as
  `metric=`. It reads the store, which blocks, so async code calls it through `run_blocking` on the host's executor:
  no store call is ever made on the event loop. Each run is tested against the run before it, over the cases both
  ran. `regressed` is the step to act on; `not_separated`, as here, means the two runs could not be told apart, never
  that nothing changed.
- **A comparison's `run(store=store)`** keeps its arms and their campaign the same way, and a later program reads the
  comparison on the margins, ranges and guardrails it ran under, whatever its own host declares.
- **Keep the file across releases.** Runs, results and cases are the evidence core: a later release reads them as
  stored. A comparison's campaign and analysis are not kept that way: when their format changes, a release refuses
  them, and you make them again over the kept runs ([what is kept](adopting-a-host.md#stored-data-what-is-kept)).

## Run a comparison again

Run a comparison again under its name, into the same store, and it continues: the cases it holds are read as they ran, and
only what is missing runs. So when a reading is undecided, add cases to the end of the file and run it again, as often as
you like, with nothing declared first. Each comparison of the arms on a pass rate, or on a score within its declared
range, keeps its error rate however often you look: the order the cases are read in is fixed before any answer, and the
bet that reads them needs no count declared ahead. More cases find a gain of ten points or so, seldom one of two or three
([what a few cases can do](reading-reports.md#a-small-comparison-on-the-quick-path)). Guardrails, floors, each arm's own rate, cost and latency are read at the cases run so far, and looking at those
again is not covered.

**After an edit, give the arm or the eval a new name** (`v2` becomes `v3`), and every case runs again. Two kinds of change
need no renaming, because the package compares what they declare: every case runs again by itself, and the print says why
(`A new comparison: v2's prompt changed ...`):

- an arm built with `Model.prompt`: its prompt, system message, answer schema, model or settings;
- the design: an arm's name or levers, the control, the question, its margin or `undo`, the repeats, a grader's name or
  what it declares, a judge's model, settings, criteria or `case_material`, a `Log`'s outputs, or a case already run that
  was edited, moved or removed. `cell_timeout_s=` is no part of it.

The control runs again too: you edited v2 after seeing v1's answers, and against those same answers a lucky edit looks
better than it is.

**An edit to a plain function starts nothing**, a runner's or a grader's, because its code is not all it depends on. The
first line says what the package can tell:

| It says | When | The gate |
|---|---|---|
| `v2's code (PROMPT) changed after these 24 cases ran` | You edited the function, or a constant, helper or class of its own file that it uses; or a tool was added or removed. | Fails, exit 4: the figures are about the code as it was, or about both together once cases are added. |
| `Not known whether v2 changed: prompts.py was edited after these 24 cases ran` | You edited another file of yours that it may depend on, or what its file, or the file its eval is written in, sets up as it starts (`lib.configure(...)`, `os.environ[...] = ...`). For an arm built by a call (a factory, `functools.partial`, an object), any edit to its own file, the eval's or those they import, so an edited argument, and a case added beside it. | The verdicts decide, as they would have. |
| nothing | A comment, or an edit that cannot reach the function: a case added beside a plain function, or another arm. | The verdicts decide. |

**It cannot see** an edit to a file your code opens (a prompt read from `prompt.txt`), to an environment setting, to an
installed package, to a module imported by a name worked out as the program runs or only for what importing it does, to a
text under a credential's name (`api_key="..."`, and so a prompt filed under `"reset_password"`), or to a file the program
had already imported. That is why the name is the habit and the notice is the backstop.

- **A run that stopped** (its cost cap, a call its recording lacks, Ctrl+C) keeps every answer it recorded. Run it again
  and it finishes what is missing. The first Ctrl+C lets the cases in flight finish; a second stops at once, and the ones
  it cut run again. If the comparison could not be filed, stderr says so (`the comparison was not filed`), and the next
  run may run cases you have already seen.
- **Where a page asks for a new comparison**, as when its cases disagree or too many trials were not graded, give the eval
  a new name. Continued under its old one, it plays none of the trials it holds again.
- **`store=":memory:"`** keeps nothing, so each run there is a new comparison, and the print says so.
- **A comparison an earlier version stored** recorded none of this, or read code by other rules. A `Model.prompt` arm, a
  log or a judge that recorded nothing starts a new comparison once; a function's continues, and is not known.

## Serving the runs to the team

[`serve.py`](../examples/4-booking/serve.py), rung 4b, beside rung 4a's agent, is the whole server. Its `host()` is
`as_host([booking], store=".evals/evals.sqlite")`, the store every run of `agent.py` fills; hand `as_host` any
`DocumentStore` instead (your own database) to share the runs. It serves them two ways:

- **Over MCP** (`python serve.py`, the `[fastmcp]` extra): `mount_fastmcp` is handed that host, builds the operations
  host with its defaults, and mounts the read-only tools, so an agent can list the runs, read them and gate a
  comparison. Nothing is launched over it.
- **On the command line**, the same host by name: `python -m threetears.evals ls --host serve:host --scope booking`,
  and `report`, `bundle` and `gate` beside it ([the host commands](#the-host-commands)).

A REST transport is not built yet. A host of your own serves the same catalogue with your own launch path and tenancy
([FastMCP](#fastmcp), [Adopting the engine](adopting-a-host.md)).

## The host commands

Past a file, the command line works in a host you name as `module:factory`: a zero-argument callable returning an
`EvalHost`, or a `LaunchHost` for `run`.

```
python -m threetears.evals run    --host myapp.evals:build_host --scope dev --template T --subject S [--model M ...]
                                  [--k N] [--max-cost-usd DOLLARS] [--judge-model MODEL] [--simulator-model MODEL]
                                  [--n-variations N] [--variation-model MODEL] [--apparatus-settings JSON]
                                  [--measure-latency]
python -m threetears.evals ls     --host myapp.evals:build_host --scope dev
python -m threetears.evals report CAMPAIGN --host myapp.evals:build_host --scope dev [--format markdown|html|json] [--trials table|all] [--out DIR]
python -m threetears.evals bundle CAMPAIGN --host myapp.evals:build_host --scope dev
python -m threetears.evals spend  --host myapp.evals:build_host --scope dev [--purpose P] [--launch-group ID] [--template ID]
python -m threetears.evals frontier --host myapp.evals:build_host --scope dev [--bar B] [--subject S] [--json]
python -m threetears.evals gate   CAMPAIGN --host myapp.evals:build_host --scope dev [--fail-on OUTCOMES] [--reading MEASURE ...]
python -m threetears.evals judge-temperature RUN --host myapp.evals:build_host --scope dev (--max-cost-usd DOLLARS | --no-cap)
                                  [--repeats N] [--all] [--result ID ...] [--estimate] [--json]
```

**Runs you made with an `Eval`** are read the same way: the factory returns the host the evals run in, over the
store you kept them in ([Keep your runs](#keep-your-runs-and-read-them-back)), with the same graders:

```python
# myapp/evals.py
from threetears.evals import Eval
from threetears.evals.quick import as_host
from threetears.evals.storage import SqliteDocumentStore

from myapp.triage import CASES, correct, triage

TRIAGE = Eval(CASES, triage, [correct])


def build_host():
    return as_host([TRIAGE], store=SqliteDocumentStore("triage.sqlite"))
```

`ls`, `report`, `bundle`, `spend`, `frontier` and `gate` then read those runs. `run` needs a launch host, and
`judge-temperature` a host with completion clients (`as_host(..., clients=...)`).

### `run`

`run` launches, waits and prints each run's summary.

- Each `--model` is one arm and one run; with no `--model` the kind runs one arm on its own default
  model, and a kind with no default refuses the launch.
- `--k` is the repeats per case (the launch default, 3, when omitted).
- `--max-cost-usd` caps each run at or below the host's ceiling (a launch may only lower that ceiling; a
  value above it is refused).
- `--judge-model` and `--simulator-model` pin the judge and the simulated user (omitted, the kind's
  defaults apply).
- `--n-variations` and `--variation-model` generate that many cases first (priced against the host's
  out-of-run cap, outside the runs' caps; see [Cost and budgets](cost-and-budgets.md#spend-outside-any-run)).
- `--apparatus-settings` sets host-declared apparatus values as a JSON object.
- `--measure-latency` says latency is under test, so each run's cells run one at a time.

Each flag passes to one `start_run` argument: `--model` to `models`, `--k` to `k_runs`, `--template` to
`template_id`, `--subject` to `subject_id`, `--scope` to `scope_id`, and the rest to the argument of the same name.

### `report` and `bundle`

`report` prints the campaign's page (see [Reading reports](reading-reports.md#the-report-one-page-result-first)) —
its analysis, or, when it has none, a code-only page of its evidence; `--format json` prints
[its JSON](#the-campaign-json). `bundle` prints, as JSON, the analysis
bundle a generation would read inside a wrapper (`BundleInspection`) that adds its campaign, scope and
fingerprint; the bundle itself is the wrapper's `bundle` field. Neither command calls a model.

### `spend`

`spend` prints what the engine spent outside any run in the scope — case generations, rubric proposals,
campaign reports, judge repeats and judge temperature comparisons
(`--purpose variation|proposer|analysis|judge|second_judge`) — narrowed by its flags.

### `frontier`

`frontier` prints each subject's variants ranked on pass^k, cost and latency, and, with `--bar`, the cheapest
that clears it ([The frontier](measuring-soundly.md#the-frontier-passk-against-cost)). `--subject` narrows it to
one subject, and `--json` prints the `FrontierResult` the `scope_frontier` action returns.

### `judge-temperature`

`judge-temperature` measures what temperature does to a run's judge: it re-judges the run's borderline cases
`--repeats` times (default 5) at the pinned judge temperature and as many times at the provider's default, and
prints each dimension's score variance, unstable cases and self-agreement at the two side by side
([Step 10](judges-and-calibration.md#step-10-measure-what-temperature-does-to-the-judge)). It is the one command
here besides `run` that spends: name the out-of-run cap with `--max-cost-usd`, or waive it with `--no-cap`. Every
call is priced against it before the first is sent and ledgered under purpose `judge`. `--estimate` prices it and
calls nothing. `--all` re-judges every scored dimension, `--result` narrows it to those results, and `--json` prints
the `JudgeTemperatureComparison` (or estimate). Nothing is written to the results; every answer is kept on the
comparison's own record (`EvalJudgeTemperatureCheck`) in the host's store, which the command writes and holds as the
`judge_temperature` action's job does, awaiting it in the foreground. A comparison
whose client did not send the temperature a side names prints `NOT COMPARABLE` with the reason and still exits `0`.

### `gate`

`gate` is the CI gate. It reads the campaign's typed verdicts as code reaches them on its evidence now (never an
analysis's words), prints the outcome and every verdict that failed or was not decided, and exits `4` when an
outcome `--fail-on` names occurred:

| Outcome | Fails on |
|---|---|
| `regressed` | a contrast shown worse than the control |
| `strong-evidence-worse` | a score the advice rests on, not decided, where the advice is to keep the control and the page calls the evidence that the arm is worse strong: 10 or more for each comparison tested together, 20 on a score with no question or one set after the results |
| `not-separated`, `untested` | a contrast the evidence could not decide |
| `breached` | a guardrail shown worse than the control by more than its margin; one declared at 0, worse on any case |
| `undecided-guardrail` | a guardrail neither shown held nor breached; one declared at 0, with something not read |
| `missed`, `undecided-bar` | a bar a cell is shown to miss, or not shown to clear or miss |

The default is `--fail-on regressed,strong-evidence-worse,breached,undecided-guardrail`: a regression and a breach must
not ship, and a guardrail not shown held is not known to be safe. A pass or fail question needs no
`strong-evidence-worse`, since the test that reads it finds a drop as readily as a gain. A score's leans toward the gain
([why](reading-reports.md#a-small-comparison-on-the-quick-path)), so strong evidence of a drop fails the build before the
drop is shown. Advice to keep the control on weaker evidence never fails a build. Nor does a drop that is shown and is
also shown to be inside the margin the campaign accepts: the gate prints it as accepted, `v2 shown worse than v1,
within the margin`. A smaller drop, shown inside the margin and not shown worse, passes too, whatever `--fail-on` names.
Either way the gate says so where that margin was set after the results or the version breaks a floor.

**How often a build of two identical versions fails.** On a pass or fail question, at most 2.5% of the time over all the
candidates, however often it is read. On a score, whose worst case is a value at one end of its range or the other (8 to 100
cases, each run once):

| Read | 1 candidate | 2 candidates | 3 candidates |
|---|---|---|---|
| once | up to 1.3% | up to 1.2% | up to 1.0% |
| again after every 4 cases | up to 5.5% | up to 5.1% | up to 4.4% |
| again after every case | up to 6.7% | up to 6.5% | up to 5.6% |

However often it is read, that stays under one time in ten. To fail on the proof alone, leave `strong-evidence-worse` out of
`--fail-on`.

A verdict left undecided that `--fail-on` does not name exits `0`, and the gate prints it as undecided, never as
passed. To require every arm be shown improved or equivalent,
add `not-separated,untested`. `--reading` gates only the readings it names. A campaign with no verdict at all
(no control, no bar, no guardrail) is refused. In code, `Result.gate()` and `gate_verdicts()` do the same. They read
verdicts, and a run that did not finish has none to fail, so a build of your own exits by `Result.exit_code()`, which
fails that too ([rung 3d](ladder.md#rung-3d-the-gate-in-ci)).

**A spent plan of looks calls nothing.** Read more often than its design plans, an aspect calls nothing better or worse, so a
gate that failed at the planned look may read undecided after more cases are added. It exits `0`, as any undecided verdict
`--fail-on` does not name, says that the plan is spent, and says to ask the question again of a new campaign. Where not
every look could be counted, as when a run was deleted before its look was recorded, the gate says how many there were at
least.

**Results about code known to have changed never pass**, whatever the verdicts are and whatever `--fail-on` names: the
gate exits `4` and leads with what changed. Every door agrees: `Result.gate()`, `Result.exit_code()`, an eval file's exit,
and `gate` over the campaign that run filed. Where it is only not known, the verdicts decide and the gate prints `Not
known whether v2 changed:` and the file. In code, `Result.code_since` says which it is (`state` is `changed` or
`not_known`), and `gate_verdicts()` takes a stored campaign's as `code_since=campaign.code_since`.
[Run a comparison again](#run-a-comparison-again) says which edit is which. In CI, a store that starts empty on each build
always tests the code as it is.

## Exit codes

| Code | Name | Meaning |
|---|---|---|
| `0` | `EXIT_OK` | done |
| `1` | `EXIT_RUN_DID_NOT_COMPLETE` | a launched run did not complete; from an eval file, also an eval with an arm that had no answer graded (its runner raised on every case, or every trial was lost), whether or not another arm answered |
| `2` | `EXIT_REFUSED` | refused: a host that cannot be loaded, a template that is not there, a launch the engine refuses, a malformed command line |
| `3` | `EXIT_FAILED` | failed on an error nothing anticipated — a host factory, launcher or host command raising — with its traceback on stderr |
| `4` | `EXIT_GATE_FAILED` | `gate` read an outcome `--fail-on` names; from an eval file, a comparison's gate failed or one arm missed a bar registered for it; from either, the code tested is known to have changed since its cases ran |

The names are in `threetears.evals.quick`.

## Mounting it under your own CLI

Mount the same commands under your own CLI with `run_cli(argv, host_factory=build_host, prog="myapp
evals")`; your users then never name the host.

## Operations, actions and transports: three layers

- An **operation** is one Python function per thing an operator does (launch a run, read a report, poll a
  job). Every surface calls the same ones, so the CLI, an MCP tool and a REST route cannot disagree.
- The **action catalogue** describes each operation once for an agent: a name, a permission class, flat
  parameters with descriptions, and how to render the result.
- A **transport** mounts the catalogue on a server. The package ships one for FastMCP.

## Operations and jobs

The operations (`threetears.evals.ops`) run over an `OpsHost`: the `LaunchHost`, plus `AnalysisGeneration`
(the report budget and the time bounds a campaign report is written under). Each returns a typed model.

**No transport call waits on a model.** Every operation whose work calls one is a **job**: `run_launch`,
`sweep_launch`, `analysis_generate`, `judge_second`, `judge_repeat`, `judge_drift_check` and `judge_temperature` return
`JobsStarted`, and `job_poll` / `job_cancel` take any job id they returned; `job_resume` takes up a run's, a
sweep's or a launch's job that ended before its work did (below). The call does what it can
refuse cheaply before money is spent — the refusals it can name from a few store reads, and the admission
ceiling — and refuses there with nothing spent; the job does the spending. A report does less in its call:
freezing its evidence reads every member run's results, so its job freezes it, builds the client and admits each turn
against the report budget before sending it, and a refusal before the first turn ends the job `failed` with
`refused before any call: <why>` for `job_poll` to read, with nothing spent. That preparation is bounded: one
that has not finished in `AnalysisGeneration.preparation_budget_s` (default `ANALYSIS_PREPARATION_BUDGET_S`, 900 s) ends the same way.
So a call is a few store round-trips, and a transport holds every call to one fixed timeout (`mount_fastmcp(..., call_timeout_s=...)`, 60s by default)
rather than one sized to what a call might spend. The timeout may be a function in place of the number, read once
as each call starts, so an operator retunes it from live configuration without remounting.

Each job writes its own record, and polling reads it:

| Job id | Started by | Its record | What `job_poll` returns once it completes |
|---|---|---|---|
| `launch:<id>` | `run_launch`; `job_resume` takes it up again | `EvalLaunch`: the case generation and every arm's preparation, then the runs to their end | `run_ids`, in arm order (from the moment they start), and each run's status in `progress` |
| `run:<id>` | one run of a launch; `job_resume` takes it up again | the `EvalRun` | the run's status; read it with `run_get` |
| `sweep:<id>` | `sweep_launch`; `job_resume` takes it up again | `EvalSweep` | the arms launched and finished |
| `analysis:<campaign>:<attempt>` | `analysis_generate` | `EvalAnalysisAttempt` | how the writing ended and the stored analysis's id; read it with `report_read` |
| `second-judge:<id>` | `judge_second`, `judge_drift_check` | `EvalSecondJudgePass`, its id the pass id every paired score names | `result`: the pass's report, agreement and drift |
| `judge-temperature:<id>` | `judge_temperature` | `EvalJudgeTemperatureCheck`, every answer kept | `result`: the comparison |
| `action:<id>` | `judge_repeat`; a host action ([Adopting the engine](adopting-a-host.md)) | `EvalActionJob` | `result`: the action's typed result (a repeat's `JudgeRepeatReport`) |

A launch is one job, not one per arm: its arms are prepared inside it — where a generating launch
(`n_variations`) calls its variation writer — and its record names its runs once they start, so an agent polls
the launch and reads each run with `run_get`. A `job_cancel` of a launch stops every run it started, as the
[interrupt rule](#a-cancel-drains-then-cuts) says: the first lets the cells running finish, a second cuts them.

<a id="a-cancel-drains-then-cuts"></a>**A cancel drains, then cuts.** The first `job_cancel` of a run, or of the
launch or sweep holding it, starts no further cell and lets the cells already running finish and record; the run
then ends `cancelled` where it left a cell unstarted, and `completed` where every cell had started. Each cell is
bounded by its own deadline (the run's `cell_timeout_s`, 600 s by default), so the job ends within
one renewal interval plus the longest deadline of a cell in flight: size a cancel's poll, or the wait a UI shows, by
that, not by the renewal interval alone. A second `job_cancel`, from this process or any other, cuts the cells still
running at once (each is recorded `cancelled` and a take-up runs it again); so does a second Ctrl+C on a run awaited in
the foreground.

Only a job that runs cells drains. Every other job stops on its first cancel, wherever it is waiting, and ends
`cancelled` with what it had already recorded; a second cancel changes nothing:

| Job | First `job_cancel` | Second |
|---|---|---|
| `run:`, `launch:`, `sweep:` | drains: the cells running finish and record. One with no cell running yet (a run waiting for its slot, a launch still preparing its arms) stops at once | cuts the cells still running |
| `analysis:` | stops; the attempt keeps what its turns cost | nothing more |
| `second-judge:`, `judge-temperature:` | stops; every result or answer already recorded is kept | nothing more |
| `action:`: a judge or claim repeat, a claims re-grade or re-check, a blind-read review, and every host action (a drafted rubric, drafted classifier cases) | stops | nothing more |

**A second cancel is a further one only once the first has been heard.** Two count as one, and the job drains, when:

- both are written from other processes before the process running the job reads either, at its next lease renewal or
  its own next write of the record;
- both are of a launch or a sweep, in the process running it, before its job has had a turn to hear the first;
- both carry the same store time, since a request is known by when it was made: two within one tick of a coarse
  `StoreClock` ([Adopting the engine](adopting-a-host.md)).

**To show that a cancel landed, read `cancel_requested_at` on `job_poll`** (and on what `job_cancel` returns). It is when
the latest cancel was recorded, and it is left out when none has been asked. With `state` still `running`, the job is
stopping. The process running it has heard the request one renewal interval later at the latest, unless a renewal
failed, so a control that offers to cut should wait that long after it before it sends a second cancel.

A job id names the durable record its work writes, so
every process sharing the store answers it alike, and it is still answerable after a restart. Whether a job is
still running is its record's answer: the process running it holds a **lease** on the record and renews it
(every `JOB_LEASE_RENEWAL_FRACTION`, a third, of `LaunchHost.job_lease_s`, `DEFAULT_JOB_LEASE_S` (60s) by default;
all held leases at once, on a pool of its own, `LEASE_POOL_WORKERS` threads, that cell work never queues behind;
each in `threetears.evals.schema`), and each of the job's own writes of its record that lands extends it as a renewal
does, so a job busy writing its record keeps its lease though its renewals lose the race. A job whose record has not
ended and whose lease has
lapsed reads `lost`, and the first read to see that writes it on the record: not only `job_poll`, but every read
of the record — `run_get`, `runs_list`, a campaign's or a report's read of its runs, a sweep's, an analysis
attempt's — so a job whose process died reads `lost` everywhere once its lease lapses, and nothing counts it as
still running. A lapsed lease is never revived: the lost holder's renewals and its writes of the record are refused,
and so are its cell writes, so a cell in flight at the loss lands nothing in the run. What the run stored before the
loss stays. A run whose stored document this build's model refuses cannot be written lost: the boot reclaim counts
it `unreadable` and leaves it, and `runs_unreadable` names each such run of the scope with why. `runs_list` leaves
such a run out and says how many it left out (`unreadable`). Every other read that reaches one (`run_get`,
`job_poll`, a comparison, a campaign's report, a launch's pricing) refuses with `UnreadableRunError` (status 500),
whose remedy names `runs_unreadable`: an answer over the runs that happened to read would be a wrong one.
`run_delete` removes such a run from its stored row, with what a readable run's delete removes. A `job_poll` of
another job whose record this build cannot read (a sweep's, a launch's, an analysis attempt's) refuses with
`UnreadableRecordError` (status 500), naming the record and why. A launch or a sweep
written lost settles the runs it names with it. A cancel is written on the record
too, so `job_cancel` works from any process: the job hears it within one renewal interval, and drains or stops as
[a cancel drains, then cuts](#a-cancel-drains-then-cuts) says. A graceful
shutdown writes every job its process holds `lost` at once. A job is answered only in the caller's scope:
another scope's job reads not found, on poll and on cancel.

**A run your host records itself is held the same way.** A run the engine did not launch, a witnessed session's say,
is read and written lost by the same rule, so a host that keeps one open while it records its cells holds it under a
lease too: the run's first write carries one from the host's `JobLeases`, `JobLeases.hold` renews it until the
ending, and the ending is written through `JobRecorder.save`. A plain `save_eval_run` of the ending would write over a
run another reader already wrote lost; `JobRecorder.save` raises `JobFenced` instead, and that ending stands.

```python
import asyncio

from threetears.evals.kernel import RUN_JOB, JobFenced
from threetears.evals.run import JobRecorder, run_blocking


async def record_open_run(host, leases, executor, run, record_cells, ending):
    lease = await run_blocking(executor, leases.grant)  # reads the store's clock
    run = run.model_copy(update={"lease": lease})
    await run_blocking(executor, host.storage.save_eval_run, run)  # the first write carries the lease
    job = asyncio.current_task()
    leases.hold(RUN_JOB, run.id, run.scope_id, cancel=lambda reason: job.cancel(), stop=job.cancel)
    recorder = JobRecorder(host.storage, executor, RUN_JOB, run, leases=leases)
    try:
        cells = await record_cells(run)
        await recorder.save(ending(run, "completed", cells))
    except JobFenced:
        raise  # the run ended elsewhere first; nothing is written over that ending
    finally:
        leases.release(run.id)
        leases.forget(run.id)
```

Write a cancelled or failed ending through the same `recorder.save` where the cells stop early; each raises `JobFenced`
where the run has already ended.

**The one way back is a resume.** `job_resume` takes a run's, a sweep's or a launch's job up again as the same job,
under its lease's next **epoch**. Every lease carries an epoch, and every result row records the epoch it was
written under, so a holding the job has passed from writes nothing more into it. A run continues as itself: only
the cells it has not measured run, in its own order, and a cell a cancel cut short, or one its provider account
refused, runs again over its row. Its spend so far counts toward its cost cap, its metered calls so far toward its
metered-call ceiling, and it ends as an uninterrupted run would have, `completed` with pass^k over its whole case
set. Nothing resumes on its own. `jobs_resumable` lists what `job_resume` would take up, for a
host to offer at boot ([Adopting the engine](adopting-a-host.md#at-boot-settle-then-offer-resumes)).

| A run that ended | Resumable? |
|---|---|
| lost, or `cancelled` by an operator (to ship a fix, say) | yes |
| `budget_stopped`, or `exhausted` (its provider account) | yes; a stop at its cost cap needs `max_cost_usd` above what it spent, and one at its metered-call ceiling a higher ceiling, which `job_resume` cannot name ([Cost and budgets](cost-and-budgets.md#caps)) |
| `completed` | no: nothing is left to run |
| `failed` | no: it failed on a defect, which a resume would run again |
| still live | no: cancel it or wait for it to end |

**A resume refuses only what would change the result.** In the call, before anything is spent, the run's launch is
replayed from what it recorded, through its kind's launcher, and compared with the stored run. Any difference in
what is measured refuses the resume, and the refusal names every one: a context component (the subject's state
included), a variant lever, a judge or simulator pin, the apparatus, or what the run froze of its template. The
candidate kind and the deadlines its cells and turns run under (`cell_timeout_s`, `turn_budget_s`) are wired as a
launch would wire them now: a deadline the launch named is replayed, one it inherited is inherited again. For a
sweep or a launch, it names every arm's every difference. A different measurement pooled under one run would be two
measurements reported as one, so this refusal stays. An edit to the template's `variation_axes`, `tools_required`
or `universal` refuses too, since it changes what the run measures. Three things do not refuse, because they change
nothing measured, and each is disclosed instead:

- **The host's labels** (`SubjectSnapshot.labels`, the run's own labels): a deploy changes them, and a deploy is
  the usual reason to resume.
- **A template edit that changes nothing measured**, such as its name or description. A run freezes a digest of
  its template's measured content at launch (`EvalRun.template_digest`), and only a moved digest refuses. A run
  stored before that digest existed can't tell the two apart, so it resumes only while its template is unedited
  since the run started.
- **A change of goal-check proof rules** (`GOAL_CHECK_PROOF_RULES`) that proves the run's own goal checks as its
  launch did. The resume re-proves them under the rules in force, and only a check proved otherwise refuses. The run
  then reads as proved under the current rules.

What is disclosed sits on the run's `lifetimes`. The first resume writes the original holding's entry, closed as it
ended, and opens one per resume: its holder and epoch, when it began and how it ended, the cells stored when it
ended, the labels it began under, the cost cap it ran under, the goal-check proof rules its checks were proved
under (`goal_check_proof_rules`: the launch's on the first entry, the resume's re-proof on each later one), and
`template_edited_at` when the template was edited in nothing measured. A run never resumed has no entries; once resumed, `len(lifetimes)` is the number of process
lifetimes it has spanned. A sweep records its own holdings the same way.

**In the foreground.** A caller that is not a transport — a script, a test, a host's own batch — may await
what it started instead of polling: `await_job(host, started, scope_id)` waits for the jobs to end and returns
each one's final `JobStatus`, result included (cancelling the wait cancels the jobs). Below the operations,
`Eval.run` and the command line await the same work directly (`start_run`, and
`run_job_work(judge_temperature_work(...))` for `judge-temperature`), so a short-lived consumer loses nothing.

**A sweep** (`sweep_launch`) is for arms that differ in more than the model: each arm names its own model,
overlays and apparatus settings, and every arm shares the template, subject, `k` and the other settings.
Every arm is refused up front if its launch would be. How the arms share time is `arm_schedule`, the launch's own
argument (below). By default they are interleaved: every arm is prepared, then all start as one launch. `sequential`
launches one arm after another and `concurrent` launches them all at once, each its own launch. To compare latency,
also declare `measure_latency`, which every arm's launch takes and which runs the arms sequential. Launched one after
another or all at once, each run joins the named campaign as it is created; interleaved, every run joins once all
the arms are prepared and started. That campaign is created exploratory, since a sweep takes no design, so its pass rates decide it and every other reading is a lead: to ask a
question of what it found, `campaign_create` an aspect over the sweep's runs (`run_ids` from `job_poll`) with its arms
named by `from_run_ids`; its readings read as any others do, and the page names each criterion it sets after the runs' results were stored. Its one job's progress counts the arms launched and finished, and a `job_cancel` stops
the arms in flight and launches none after them ([the first drains, a second cuts](#a-cancel-drains-then-cuts)). An arm refused at its launch, or whose run ends `failed`, ends
the sweep `failed`, except an arm whose run failed because it measured nothing (every cell excluded, as for a model
no allowed provider serves): that arm fails alone and the sweep goes on to the others. The judge and simulator are the sweep's. Where it names none, the role's default is resolved
once for every arm (by the one interleaved launch, or from the first arm's run when they launch one by one), so a
role default that moves mid-sweep cannot split the arms.

**A sweep resumes as a whole.** `job_resume sweep:<id>` takes up a sweep that was lost, cancelled, or stopped by its
own time budget (`timed_out`). The sweep stores each arm's launch arguments, and its job launches every arm from that
record, so a resumed sweep runs as a fresh one would. An arm whose run completed or failed is left alone. Each lost,
cancelled or budget-stopped arm resumes as its own run, and an arm that never launched launches from the stored
arguments. The arm schedule is kept: interleaved arms resume as one group under the sweep's original launch group,
so they take their remaining cells in turn in the order they always had, and sequential arms resume one after
another, in order. One arm's refusal refuses the whole sweep, naming every arm's every difference, before anything is
written. A sweep stored before sweeps recorded their arms' arguments can't launch an arm it never launched, so
`job_resume sweep:<id>` refuses the whole sweep, naming that arm; `jobs_resumable` names it too. Launch that arm with
`run_launch`, and resume each other arm by its run's job id (`job_resume run:<id>`). An interleaved sweep launches
every arm together, so a lost interleaved sweep has no such arm.
`job_resume launch:<id>` does the same for a multi-arm launch: its unfinished runs resume as one group under its
original id. `jobs_resumable` lists each sweep and launch once, under `groups`, with each arm's state; their runs are
not listed again among `jobs`.

On a host that enforces its ceilings (`LaunchSettings.enforcement_enabled`), every spend operation is bounded
in dollars before it spends: a launch by the per-run ceiling and its case generation by the host's out-of-run
cap, and the judge actions by the host's out-of-run cap. A report is held to its own report budget, which the host
sets in dollars or in tokens and turns. With enforcement off, no run or out-of-run call is capped. The full rules are in [Cost and budgets](cost-and-budgets.md).

## The action catalogue

The catalogue (`threetears.evals.actions`) names each action `noun_verb`, with a permission class (`read`,
`spend`, `write`, `destructive`). A host adds its own actions and cuts tools by class:

```python
from fastmcp import FastMCP
from threetears.evals.actions import Caller, eval_catalogue, standard_tools
from threetears.evals.ops import OpsHost
from threetears.evals.transports.fastmcp import mount_fastmcp

server = FastMCP("myapp")
mount_fastmcp(
    server,
    eval_catalogue(my_actions),               # the engine's actions, then the host's
    host=OpsHost(launch=launch_host, generation=my_generation),
    caller=lambda: Caller(scope_id=current_scope(), identity=current_user()),
    tools=standard_tools("evals"),            # `evals` (read, spend, write) and `evals_admin` (destructive)
)
```

Every `spend` action — the engine's and a host's — declares a `happy_path`: the parameters (and what it arranges
first) that reach its work. One without is refused when it is declared. The jobs conformance kit
(`threetears.evals.testing.jobs_conformance_cases`) runs every action of a catalogue under a guarded client
factory: each call must make no completion request, and each spend action's happy path must return
`JobsStarted` and its job make at least one. See [Adopting the engine](adopting-a-host.md).

An agent calls `action='help'` for the actions grouped by workflow and `action='help', topic=<action>` for
one action's parameters and an example. A parameter the action does not declare is refused, naming the
ones it accepts. `read_only_tools(prefix)` mounts a tool an agent can only read through.

**A campaign is declared or exploratory, and the caller says which.** `campaign_create` takes a `design` on at
least one of its `aspects`, or `exploratory: true` — exactly one; neither is refused naming both, and both are
refused as a contradiction. `exploratory` is checked, never stored: a campaign is exploratory exactly while none of
its aspects declares a design. A declared campaign also takes its one `question`, its `campaign_arms` (`{label,
role}` with `coordinates` or `from_run_ids`, the control first), each aspect's `margin`, and its `floors` (`{aspect, clause}`); an
exploratory one takes none of them.

**Everything a campaign needs is an action:**

1. `campaign_create`, before any run, with the question, each aspect's template, margin and design, and the
   `campaign_arms`, each by its `coordinates` (one level of every declared axis: `{"label": "today", "role":
   "control", "coordinates": {"model": "model-a"}}`); `campaign_update` may still amend the question, aspects, arms
   and floors while no aspect holds a run;
2. `run_launch` the arms;
3. `campaign_runs_add` each run to its aspect (by its template, or the `aspect` you name; `campaign_runs_remove`
   takes one out, and its results stay). Each run joins the arm at its levels, and the arm's first run fixes its
   stack. Upgrade every process that adds runs before declaring arms ahead: an older one adds a run to its aspect and
   to no arm, the page says so, and adding the run again puts it on its arm
   ([the flow, worked through](measuring-soundly.md#declare-the-campaign-its-question-arms-and-aspects)).

A campaign that declared no control can still name one from a member run (`campaign_update` with
`control_from_run_id`), once; named after an aspect's first result, it is reported as set after its readings were
visible.

To ask again after the runs, `campaign_create` with `aspects_from` adopts the aspects it keeps, each with its times,
so it reads as the campaign declared before the runs did; what it adds (`margins` for an adopted aspect, a floor, an
arm) is dated now and named on the page where that is later than its aspect's first result.

4. `analysis_generate` writes the campaign's report (a job; `analysis_estimate` answers its budget), and
   `report_read` reads the campaign's page, the analyst's once one is stored and the code-only page before (a `plan` analysis, or a document this version no longer reads, reads code-only with one line to regenerate it; `trials="all"` adds each failed or lost trial's evidence record after a document's page);
5. `campaign_record` the person's call: the arm, `call_reason`, and each broken floor (`floors_overridden`, by key,
   `billing/rate_drop/*`) and missed bar (`bars_overridden`, `tone/cost_usd`) it overrides. It is refused while the
   arm leaves one unnamed, or names one the arm did not raise, and on a measurement
   ([what it refuses](adopting-a-host.md#recording-the-call)).

### The campaign JSON

`report_read(format="json")`, `report --format json` and the `campaign.json` a written page holds are one object:

| Key | Holds |
|---|---|
| `kind`, `shape` | `"campaign"` and the shape's version (`CAMPAIGN_JSON_SHAPE`) |
| `campaign_id`, `basis`, `analysis_id` | the campaign; whether an analysis wrote the page's words or code alone did; the analysis the page renders or stands in for, or null |
| `needs_regeneration` | the one regenerate line and why, on a page standing in for an analysis this version no longer reads; null otherwise |
| `readings` | code's readings (`CampaignReadings`): the `kind`, `alpha`, the control, and `readings` (a change's rows), `pairs` (a choice's), `measures` (a measurement's), `floors` and `bars`, each row with its interval and reason. Every float is to twelve significant figures (a declared one, like `alpha`, a bar or a margin, has fewer and is unchanged), so one campaign serves the same JSON across Python builds, except, rarely, a value that falls exactly on a 12th-figure rounding boundary |
| `report_doc` | the stored report document, its id, and how it was written (its ending, models and cost), without its session transcripts, when the campaign's analysis is one |
| `call` | the recorded call (`CampaignCall`), or null |
| `aspects` | each aspect's `aspect`, `bundle_fingerprint` (`v3:` and a digest of the evidence the bundle was assembled from; `v2:` on an analysis stored before fingerprints read the evidence alone), `bundle_schema_version` and `late_criteria`: each criterion set after the aspect's readings were visible (`criterion`: `aspect`, `control`, `margin`, `bar` or `floor`; `name`; `set_at`, null with no orderable time), empty where none. Its readings read the same either way; this says when, for a reader to judge; and `aa`: the aspect's A/A checks of the rig (an arm set up twice, read against its first set-up), one per reading, each with its `result` (`met`, `undecided`, `not_met`, `insufficient`), `reason`, `reading`, `covers_arms`, difference and interval, empty where no arm was set up twice. Shape 7 |

Each aspect's bundle is not inlined: it is written beside the page as `bundle-<aspect>.json` (the label in lower case, hyphenated),
and the fingerprint names it. Branch on the typed fields, never on a row's `reason`, which is words.

`judge_configs_list` names the judge configs a second judge's `second_judge_config_ids` can map a dimension to.

## Reading one result

`run_get` says how a run came out; it does not say what one cell did. Its structured result (an `EvalSummary`)
carries the words its text prints beside the numbers, so a client shows them rather than re-spelling them:
`headline`, `results_text`, `stopped_text` (beside `stopped_because`), `spend_cap_text`, `measure_lines` (each
measure's `state` — `measured`, `not_a_number`, `in_confusion_matrix`, `no_successful_results`, `all_excluded`
or `not_carried` — and its line), `confusion_lines`, `label_lines`, `stratum_lines`, `intent_text`,
`dimension_lines`, `self_judging_warning`, `model_identity_warning` (beside `unconfirmed_models`),
`request_settings_warning` (beside `request_settings`, each role's asked and sent settings), `spend_lines`,
`total_spend_text`, `goal_check_lines`, and `text`, the whole of it
as `render()` prints it. A field with nothing to say is null or empty, and the summary prints no line for it.

Two read actions do say what one cell did:

- `results_list` pages one run's results as light rows (ordered by case, then repeat): each row's case,
  repeat, model, variant, condition (`ok`, `candidate_fail` or `infra_exclude`), cost, `total_ms`, goal checks as every
  rate counts them, judge scores and host measures. `condition_filter` narrows to one condition; `total`,
  `next_offset` and `limit` (default 50, at most 200) page it.
- `result_get` reads one result back as stored, with one `part` of its trace:
  - `record`, the default: the result record with its per-role usage rows and every error field, and its
    condition with the sentence every surface shows for it. Its latency follows: the five stored components
    (an unmeasured one reads `absent`, never zero) and the `orchestration_ms` remainder of `total_ms`, or the
    sentence saying why that split is withheld. Each goal check is shown as evaluated, and
    also as counted when the two differ: a candidate failure counts every check failed, and a harness
    fault counts none. Then come the output documents exactly as the kind stored them, the call ledger
    and the world's end state.
  - `judge`: what the judge was sent.
  - `spans`: the stored spans.

  Every part carries the result record and its condition. The default leaves the judge's evidence and the
  spans out, since either can outweigh everything else, and says how to ask for them. A refused call shows
  in the output documents only if the kind records failures; the call ledger holds only succeeded calls. A
  trace the record says was written but whose document is missing reads as missing, not as none stored.

A run or a result outside the caller's scope is not found, and so is an id of another type, such as a run's
id passed to `result_get`. A listing never comes back empty in place of not found.

## Refusals as data

Every refused call has two forms. The text teaches an agent what was wrong and what would be right. The
`refusal` on the `ActionOutcome` is the same refusal for your code: a `Refusal` with a `kind` and a `status`.
Branch on the kind, never on the text.

| `kind` | Raised as | `status` |
|---|---|---|
| `not_found` | `NotFoundError` | 404 |
| `conflict` | `ConflictError` | 409 |
| `validation_failed` | `ValidationFailedError`, and every call the catalogue turns away itself | 422 |
| `admission_refused` | `AdmissionRefusedError` | 429 |
| `provider_refused` | `ProviderRefusedError` | 502 |
| `storage_failed` | `StorageError` | 503 |
| `refused` | `EvalServiceError` itself | whatever it was raised with (400 by default) |

The set is closed: one kind per public error class in `threetears.evals.kernel`, listed in
`REFUSAL_KINDS`. An error class your own actions derive refuses as its nearest public ancestor's kind, and
keeps the status it was raised with. The catalogue's own refusals (no action, an unknown one, an undeclared
parameter, a value that does not validate, a help topic that is no action) are the call failing the tool's
declared input, so they are `validation_failed`. A call that succeeded, and help, carry no refusal.

**Refused or raised.** A refusal at a 5xx status (`provider_refused`, `storage_failed`, a host's own error raised
with one, a host that is still booting) is not the call turned away: the engine or the host failed to carry it out.
`ActionOutcome.ending` says which, `ok`, `refused` or `raised` (and `Refusal.raised` on the data), the text is headed
`raised:` in place of `refused:`, and the MCP transport's structured content carries it as `ending` beside the
`refusal`. A host recording an agent's refused calls on its ledger (`CallLedger.record_refusal`) records an outcome
whose `ending` is `refused` and no other: a raised call is the rig's fault, never the agent's.

A handler that raises anything else has a bug. It is not a refusal, and it propagates to the transport.

A job can be refused too, after its call returned the job's id: a provider refusing the account its work calls on,
a store failing, a cap refusing a call. The job ends `failed`, and its record keeps the refusal as data
(`schema.JobRefusal`: the same `kind` and `status` as above), which `job_poll` serves as `JobStatus.refusal` —
`{"refusal": {"kind": "provider_refused", "status": 502}}` in its JSON, and a `refusal:` line in its text. Branch on
that kind, never on `detail`'s words. A job broken by a defect carries none; a run's `status` is its own ending's
word (`exhausted` when its provider account refused it).

## FastMCP

The FastMCP transport (`threetears.evals.transports.fastmcp`) needs the extra; the core does not:

```bash
pip install "3tears-evals[fastmcp]"
```

To install the extra from a pre-release or an unreleased checkout, use the repository form at a tag
[the README shows](../README.md#install):
`pip install "3tears-evals[fastmcp] @ git+https://github.com/pacepace/3tears.git@<tag>#subdirectory=packages/evals"`.

A result carries its text and, as structured content, the result model's JSON whole. The structured content is the
result and the text block its rendering for a client that reads only text; a client that shows structured content in
place of the text still sees everything. `report_read`'s report is in both: the text block is the body, and the
structured content carries it as `body` beside the report's other fields (`campaign_id`, `basis`, `analysis_id`,
`format` and the rest). A refused call is an MCP error result (`isError`) carrying the teaching text, with how it
ended and the refusal as structured content, plus `recovery` where the call has a corrected form:

```json
{"ending": "refused", "refusal": {"kind": "not_found", "status": 404}}
```

### Serving several tenants

`mount_fastmcp` (and `CatalogueTool.over`, for one tool) takes the hooks a multi-tenant server needs, so you
never rebuild the tool yourself:

```python
from collections.abc import AsyncGenerator
from threetears.evals.actions import ActionOutcome, Caller, eval_catalogue
from threetears.evals.transports.fastmcp import ToolCall, mount_fastmcp

async def around(call: ToolCall) -> AsyncGenerator[None, ActionOutcome]:
    with tracer.start_as_current_span(f"{call.tool}.{call.action}"):
        outcome = yield                       # the call runs here
        calls.add(1, {"action": outcome.action, "refusal": outcome.refusal.kind if outcome.refusal else "none"})

def annotate(call: ToolCall, outcome: ActionOutcome) -> str | None:
    if outcome.refusal is not None and call.action == "run_launch" and pricing.stale:
        return "the pricing catalogue is stale, so every model is unpriced"
    return None

mount_fastmcp(
    server,
    eval_catalogue(my_actions),
    host_resolver=lambda: tenant_hosts[current_tenant()],   # in place of host=
    caller=lambda: Caller(scope_id=current_tenant(), identity=current_user()),
    around=around,
    annotate=annotate,
    call_timeout_s=lambda: settings.eval_call_timeout_s,    # read as each call starts
)
```

- **`host_resolver`** answers which `OpsHost` this call works in, per call, from the same request context as
  the caller. It may be sync or async, and is asked after the caller. Pass `host` for a server with one host,
  or `host_resolver`: exactly one of the two, or the mount is refused before any tool is added.
- **The host resolver can hand state to the hooks.** Answer a `HostResolution(host, context=...)` in place of the
  bare `OpsHost`, and its `context` reaches both `around` and `annotate` as `call.context`, beside the resolved host
  as `call.host`: the tenant you resolved, an audit record you started, for this call alone. No context variable to
  set and reset. A resolver answering a bare `OpsHost` gives `call.context` `None`, as does a mount with `host=`.

  ```python
  from threetears.evals.transports.fastmcp import HostResolution

  def host_resolver() -> HostResolution:
      tenant = current_tenant()
      return HostResolution(tenant_hosts[tenant], context=AuditRecord(tenant=tenant))

  async def around(call: ToolCall) -> AsyncGenerator[None, ActionOutcome]:
      outcome = yield
      audit.write(call.context, call.action, outcome)  # call.context is None if the host resolver refused
  ```
- **A resolver that refuses answers the call as a refusal.** A caller or host resolver that raises an
  `EvalServiceError` (your own subclass among them, say a 503 for a host still booting, with a remedy telling the
  agent when to come back) is answered exactly as an action's refusal is: the `refused:` text with its `remedy:`
  line, and `{"ending": ..., "refusal": {"kind": ..., "status": ...}}` with the error flag. No action runs. A host
  resolver's refusal still enters the `around` hook, because the caller is known: the hook runs to its yield and is
  handed the refusal as its outcome, so your audit log records "no host could serve this call" from the same hook as
  every other call. Its `ToolCall` has `host` and `context` both `None`, and `call.refused` is the very `EvalServiceError`
  the resolver raised, so both `around` and `annotate` can read your subclass's own attributes. The outcome carries
  only the kind and status, which two cases of one error class share; `call.refused` tells them apart with no
  context variable set before the raise:

  ```python
  async def around(call: ToolCall) -> AsyncGenerator[None, ActionOutcome]:
      outcome = yield
      if isinstance(call.refused, HostUnavailable):
          log.log(logging.INFO if call.refused.booting else logging.ERROR, "no host: %s", call.refused)
  ```

  `call.refused` is `None` in every other case: a call that ran, a mount with `host=`, and a resolver that answered.
  A caller resolver's refusal enters no hook, since there is no `ToolCall` without a caller.
- **A resolver that raises anything else fails the call before anything runs.** No action runs and the hook is
  not entered. The client sees the transport's error result, not a refusal. A resolver that answers with
  something other than a `Caller`, or an `OpsHost` or a `HostResolution` holding one, fails the same way, with a `TypeError` naming what it
  answered.
- **`around`** wraps every call to every tool, for tracing, metrics or an audit log. It is an async generator
  function. It receives a `ToolCall` (the tool, the `action` argument as given, the caller, the resolved host, the
  timeout the call read, the host resolver's `context`, and the error it raised if it refused), yields once,
  and receives the `ActionOutcome` at the yield. Anything it opens before the yield is current while the
  action runs, so a span it starts is the parent of the action's own; a `ContextVar` it sets, or a `with` it
  enters, before the yield is what the action sees, and its code after the yield undoes it in the call's own
  task. A call that raises a defect, rather
  than refusing, is thrown in at the yield, so a `with` or `finally` closes. The defect still propagates,
  whatever the hook does.
- **`annotate`** adds your own word to what a call returns. It receives the `ToolCall` and the `ActionOutcome`
  once the outcome exists, sync or async, and a non-empty string it answers is appended as a text block of its
  own, after the outcome's. The outcome's text, structured content and error flag are untouched, so a client
  branching on the refusal's kind is never misled by your note. It sees every outcome reached once the caller is
  known (a host resolver's refusal among them), never a call refused while the caller was being resolved, nor one
  that raised or timed out. One that raises, answers something other than a string, or overruns
  `HOOK_TAIL_TIMEOUT_S` is logged, and the call returns as if there were no note.
- **The one call timeout holds the whole call**, the caller and host resolvers and the hook with it. A call it
  stops has `CallTimedOut` thrown in at the hook's yield, so the hook's `except CallTimedOut` and `finally` run and
  it can tell a timeout from a cancel: a call cancelled from outside (the client gave up, the process is stopping)
  closes the hook with nothing thrown. `call.timeout_s` is the timeout this call read. The client gets the timeout's
  error result, naming the timeout that call read and saying the action may have completed, or begun a
  write, before it was stopped: read before calling again (`job_poll` for a job it may have started, or the list
  for what it was writing), or a retried launch is paid for twice. `call_timeout_s` takes a number, checked positive at mount,
  or a function, read once as each call starts: one answering anything but a positive number fails that call
  with a `ValueError` naming the value, before anything runs.

**The hook cannot change the outcome.** What it yields is discarded, the outcome is frozen, and the client
gets exactly what the catalogue returned.

**A hook that raises is logged and otherwise ignored.** If it fails before its yield, the call runs
unobserved. If it fails after, or yields a second time, the outcome stands. This is deliberate. A hook
observes. If its failure could fail the call, an exporter outage would refuse every eval call. Worse, a
failure after the action ran would report an error for work that was done (a launch that spent, a write
that landed), and an agent would repeat it. An audit that must hold *before* an action runs belongs in the
host or the action, which can refuse. A hook is not a gate.

## The analyst's tool

The report writer investigates a campaign through one domain tool, `evals_analyst`, and a host can mount the same
tool beside `evals` for its own agents (`analyst_tools`, from `threetears.evals.actions`, through `mount_fastmcp`).
It reads a frozen [snapshot](concepts.md#report-snapshot): freeze one with `report_snapshot_freeze`, its one write,
then call any read action by its id. The actions answer what an analyst asks: the campaign's overview, readings and
contrasts, a measure by arm or slice, examples with the judge's reasons, the caveats code assigns, where a call
flips, where a difference is concentrated, which options dominate, the price of a point, two arms compared, what one
setting buys, the cases that would settle an open reading, and a block's values as the page would draw it.
`report_check` returns a draft report's every mechanical verdict and its page as text, and stores nothing. Every
figure an action returns carries its figure key; `help` lists the actions and the figure-key grammar. Mount it
read-only (`writes=False`) for an agent that should only read snapshots frozen another way.

**Gaps.** `capability_gap` records what the analyst or the editor worked around (`missing`) or a result that looks
wrong (`suspect`, with the keys and calls that reproduce it). `analyst_gaps_list`, a read action on `evals`, returns
the gaps since a date, grouped by kind and need, suspect ones first, each group as text ready to file as an issue.

**Reading a report's transcripts.** `report_read` takes a report's id (`report_doc_id`) to read any stored version,
and `include_sessions` (JSON only) to return its full session transcripts: what the analyst and each editor round were sent and
did.

## Reporter runs are retired

The analysis reporter kind, its cases and its three actions (`reporter_case_freeze`, `reporter_cases_list` and
`reporter_case_archive`, all retired) went with the memo writer and the report planner they measured. The report writer
is measured by a writer campaign (below, and rung 5, `examples/5-writer/`), judged pairwise
([Judges and calibration](judges-and-calibration.md#pairwise-preference-for-the-report-writer)).

## Writer campaigns: evaluating the report writer

A writer campaign (the `report_writer` kind) measures the analyst that writes a campaign's report: its skill, its
reasoning effort, its revisions or its model. A host enables it by registering `launchable_report_writer_kind` on its
launch registry and declaring `WRITER_KIND_CONTRACT` in its profile's kinds and `WRITER_KIND_MEASURES` on its measure
registry. It builds its case bank from its own campaigns through four actions, and launches the arms between them:

- `writer_template_create` (write) writes a template of the writer kind. Its scoring rubric is the editor rubric this
  build ships, copied in when the template is written. Refused on a host that does not launch the writer kind.
- `writer_case_mint` (write) freezes one campaign, stored analysis or snapshot into a writer case, with the exemplar
  notes its analyst is never given, and lists it in its side's set (`writer-dev` or `writer-held-out` unless named).
  A group keeps one side. Minting the same source again returns the stored case.
- `writer_case_archive` (write) retires a case or restores it. Retire a case whose campaign's evidence moved, then mint
  the campaign again.
- Then `run_launch` the writer template once per arm, over the held-out set: `case_set_name` naming it
  (`writer-held-out` unless the mint named another) and `case_set_version` naming one of its versions (the latest
  mint's), so every arm runs the same held-out cases. Name the same
  `judge_model` for every arm, of another model family than the writer's. An arm whose editor runs on a model of its
  own (`editor_model`) holds that model to the same rule: a judge of the editor's family is refused too, and the run
  records both checks. A launch with no judge is refused, and one
  with no case set runs the template's live cases on both sides of the split, which the promotion read refuses to
  decide on: that campaign is paid for and never decided.
- `writer_pairwise` (spend, a job) shows the scoring judge each case's two stored pages, candidate and control, once
  in each order, and reads the preference on `report_writer.preferred`: the promotion's primary reading.
- `writer_promotion` (read) reads that pass (its job as `pairwise_job`) and the campaign's corrected verdicts for one
  candidate arm, and answers promote, keep or undecided: promote only on a primary improved with no other reading
  regressed and every guardrail held, keep on any regression (too few cases included) or a breached guardrail. The
  judge's order consistency below 0.7 voids the primary. It reports the reading over the pairs whose pages were both
  finished beside the primary, and for a primary that does not separate, the held-out cases that would settle it.
  With no pass named it never promotes. It records nothing; a person records the call with `campaign_record`.

### Exporting a campaign for the mint

The engine exports a campaign's closure as the three files the mint reads, read-only, so no host writes a closure of
its own. From the host's environment:

```
python -m threetears.evals.harness export --host module:callable --scope SCOPE --campaign CAMPAIGN --out DIR \
    [--built-by module:callable]
```

`--host` names the zero-argument callable that returns the host's `EvalHost`, whose store holds the campaign.
`--built-by` names the factory the profile came from, written into `profile.json` as `built_by`: provenance, which the
mint never imports. Omitted, it is `--host`, which the mint's operator can pass as the mint's own `--host` too, since
the mint reads only the profile of the host a factory returns. It must be `module:callable`; an export naming
anything else is refused. The command writes
`documents.json`, `profile.json` and `manifest.json` as the directory `DIR`, which must not exist yet or be empty: it
writes them into a new sibling directory and renames that to `DIR`, so either all three are there or none is, and a
run that fails part-way can simply run again. It exits 0 when the files are written, 2 when the export is refused (a
campaign the scope does not hold, a `DIR` holding files, a factory that does not load or returns no host, a stored
judge value in a form its document's type does not record), and 3 when the factory raises.

A host whose code serves the engine's actions exports with no code of its own: `campaign_export` (read) takes
`campaign_id` and, optionally, `built_by` (provenance the profile records; the mint never imports it), reads the caller's scope, and returns `documents`, `profile` and `manifest`
as its JSON. A closure past one page is paged by whole documents, under `page.byte_ceiling` bytes of them a page, each
page carrying the profile and the manifest whole; its text names the next call (`export_after_doc_type` with
`export_after_document_id`). Join the pages' documents in order.

Each page call walks the closure holding every document's key and the links the walk follows alone (the store
leaves out every other field the type's model declares), so the manifest's counts, names and `closure_keys_digest`
are the whole closure's on every page. It then reads the page's documents whole, a few at a time by id from the
cursor on, and sizes each as canonical JSON (sorted keys, no whitespace, ASCII) until the next would take the page
past its ceiling. A page call holds the closure's links and one page of documents, never the whole closure, so a
campaign of any size pages through the action.

The host's ceiling bounds a page. `page.byte_ceiling` is the package's page size (1,000,000) or the host's
`campaign_export_max_bytes`, whichever is less, and a document past the host's ceiling alone is refused, naming its
size. The ceiling counts JSON, not heap: decoded, a document takes about 3 to 5 times its JSON on the heap. Set
`OpsHost(campaign_export_max_bytes=...)`, or `OpsHost.reading(eval_host, campaign_export_max_bytes=...)` for a host
serving a reading host. A campaign holding a document past it is exported in a process of its own with
`python -m threetears.evals.harness export`, or `campaign_export(...)` in code; neither holds a ceiling. A field a
stored document carries that its model does not declare is not left out of the walk.

Pages are not a snapshot either. A write between two page calls can drop a document from the join or leave the
manifest disagreeing with the joined documents. Every page's manifest carries `closure_documents` and
`closure_keys_digest` (the sha256 of the closure's sorted `(doc_type, id)` keys): compare each page's with the first
page's, and when they differ, read the export again from the first page. In code, `campaign_export(host, scope_id, campaign_id,
built_by=...)` (`threetears.evals.ops`) returns the whole `CampaignExport`, and `CampaignExport.files()` its three
files' bytes, for a host serving them from a route of its own.

What the closure holds:

- the campaign, the runs its aspects name, and each run's template, test cases, case set, cassettes and sweep;
- each run's results and traces, calibration ratings and unit ratings, second judge passes, temperature checks and
  out-of-run spend;
- the campaign's blind reads and claim reads, and its own out-of-run spend, sweeps, analysis attempts and generation
  slot;
- the judge configs its runs and results record, a deleted config's tombstone, and each config's rubric dim. A run
  records the bare config id it committed to at launch; a result records the configured judge's identity,
  `<config id>@<sha12>`: the config's id before the `@`, and after it a fingerprint of the reply format it was
  sent. A value in the other type's form refuses the export. A built-in judge's identity, `builtin:<sha12>`, is
  listed in the manifest's `builtin_judge_config_ids` and names no document;
- the campaign's analyses, report snapshots, report documents and their sessions and analyst gaps;
- every insight on the campaign's subject in the scope, whichever campaign minted it;
- the launches and judge profiles naming its runs.

The closure follows stored links, never the scope: a sibling campaign's runs and results are not in it. Each document
is exported verbatim, each `(doc_type, id)` once, in `(doc_type, id)` order. The manifest counts every document type
the engine stores, names the two no link reaches (`eval_action_job`, `rubric_dim_tombstone`), lists each link the
scope does not hold under `unresolved`, and states its rules in `closure_rules`. It names each analysis, report
document and insight under `reasoned_on`, which the mint reads to withhold notes: a report document as
`report <id>: <campaign name>`, never by its headline. Nothing in an export records when it was made, so exporting
an unchanged campaign again writes the same bytes.

### Minting a case from a production export

A host whose production store may only be read mints its writer cases from an export: the three files `export`
writes (above), from which the command freezes the campaign into one case file (`format: writer-case/1`), writing
nothing to the host's store:

```
python -m threetears.evals.harness mint --documents documents.json [--profile profile.json] [--manifest manifest.json] \
    --campaign CAMPAIGN --name NAME [--group GROUP] [--stratum STRATUM] [--withhold NOTE ...] [--skill DIR] \
    [--as-of INSTANT] [--scope SCOPE] --host module:callable [--created-by WHO] --out NAME.json.gz
```

It runs in the host's own environment: the freeze calls the profile's readers, which only the host's code holds.
`--host` names the profile's factory, and it is the only module the mint imports. Without `--profile` the
declarations digest is not checked, and `--group` defaults to the case's name. The mint never imports the
`built_by` an export names: a host's chat agent can call `campaign_export` and choose it, and the mint runs in the
operator's environment, so the operator names the code. The mint runs where the `--host` module imports; if the host's
package is not installed in that environment, put its source on `PYTHONPATH` for the command. The three files and the export are checked before the profile's factory is imported, so an export is dry-checked anywhere:
a refusal of the documents, the manifest or the declaration comes first. `--scope` reads only the documents of that
scope; omitted, the campaign is read in the scope its document carries, and an export holding it in two is refused.

**`documents.json`** is one JSON list of the campaign's closure, each document verbatim as stored, with its
`doc_type`, `id` and `scope_id`. The freeze reads these and ignores every other document, so a host may export every
eval document reachable from the campaign:

| Document type | What it holds | Without it |
|---|---|---|
| `eval_campaign` | the campaign named | refused |
| `eval_run` | every run the campaign names | refused, naming the runs missing |
| `eval_template` | the template every run names (a quick eval's run names none) | refused, naming the templates missing |
| `eval_result` | the runs' results | refused |
| `eval_trace` | the results' traces, where a judge's evidence is read | refused, naming each trace a result records and the export lacks |
| `eval_test_case` | the cases the runs ran, read for their strata | read when present |
| `eval_insight` | every insight on the campaign's subject in its scope, from any campaign | read when present |
| `eval_analysis` | the analyses that minted those insights, read for whether each still stands | read when present |

The insight ledger is the subject's, not the campaign's: an insight a sibling campaign minted on the same subject is in
the bundle an analysis of this campaign reads, so the export carries it. Nothing else of a sibling campaign is read.

**`profile.json`** is the host's declaration of its profile, a JSON object. The mint reads two keys:

| Key | What it is |
|---|---|
| `built_by` | provenance: the factory, `module:callable`, the exporter says the profile came from. The mint checks it is text and never imports it |
| `host_declarations_digest` | the digest of the declarations that partition observations (each sweepable's name, role, blank rule and rig dimension, and the world's names), as every analysis bundle records it (`AnalysisContextBundle.host_declarations_digest`), and as `campaign_export` writes it; required, and a declaration without it is refused, naming any key that looks like it |

The rest of the declaration (measures, bars, kinds, release label) is the host's record. The freeze calls each
sweepable's reader, the host's lever reader and each kind contract's levels on every run, so the profile is built
live from `--host`: a zero-argument `module:callable` returning the `HostProfile` the runs were measured under, or
the `EvalHost` carrying it (only its profile is read). A live profile whose digest is not the declared one is
refused, naming both: the campaign was measured under other sweepables or another world.

**`manifest.json`** names the documents that reasoned on the campaign; any other key is the host's:

```json
{"campaign_id": "CAMPAIGN",
 "reasoned_on": [{"doc_type": "eval_insight", "id": "...", "name": "the insight's statement"},
                 {"doc_type": "eval_report_doc", "id": "...", "name": "the report's title"}]}
```

A case withholds notes of the analyst skill (the shipped one, or `--skill DIR`), by file name. Every note holding a
listed document's id or name, read case- and whitespace-blind, is withheld, and so is a note naming the campaign's id;
an id or a name under 12 characters matches nothing. The case file records which document led to each note and
which documents no note holds (`minted`), so a reader checks those by hand. `--withhold` adds notes by name, and a note
the skill does not hold is refused. A manifest of another campaign is refused.

**The blindness rule.** A case's analyst must not have read about its campaign. List every analysis, report and
insight that reasoned on it, and mint one campaign as one case: two cases of one campaign are one case counted twice,
unless they share a group and withhold the same notes.

**The same evidence mints the same bytes.** The snapshot's id is derived from the campaign's id and its report input,
and the case is frozen at one instant: `--as-of`, or, omitted, the moment the campaign's evidence was complete (the
latest of the campaign's creation and its runs' completions). An exported insight observed at or after that instant
is left out, so an insight a later analysis of this campaign minted never reaches its case; whether an insight kept is
retracted is read from the export as it stands. Re-minting the same export writes the same
file. The command exits 0 when the case is written, 2 when the mint is refused, and 3 when the profile factory raises.

## Judge campaigns: evaluating a judge itself

A judge campaign (the `judge` kind) makes a judge configuration the subject: its model, its prompt per criterion and
its temperature. It starts from frozen cases, never generated ones.

- `judge_template_create` (write) writes the judge template (`template_name`, `intent`): the judge kind and an intent,
  nothing else, since its cases carry everything a trial reads. Refused on a host that launches no judge kind.
- `judge_cases_freeze` (write) freezes judged runs (`judged_run_ids`)'s stored outputs into cases of a judge template: per judged dim of
  each result, the evidence its judge read and the person ratings given on it as labels. With `into_case_set`, it mints
  the set a launch targets. It answers with each case and every result it skipped, with why.
- `judge_cases_list` (read) lists the template's stored cases (`template_id`), in stored order: each case's id, its
  criterion, its author and expected verdict when it was written by hand, how many labels it carries, and whether it is
  live (not retired). It is how an operator finds the ids `case_set_mint` takes to list all of them. A case this build
  cannot read is listed apart. A case's name is stored with it but not listed here; `cases_rename` changes it.
- Then `run_launch` the judge template, one arm per judge: the arm's model, and its `config_ids` and `temperature`
  as overlays. A criterion `config_ids` leaves out is asked with your scope's active judge config, `"builtin"` asks the
  engine's prompt, and the launch's `notices` say which prompt asks each. The trials call only the judge, and their spend is recorded under the `judge` role.
  See [judges and calibration](judges-and-calibration.md#evaluating-a-judge-as-a-subject).
- `judge_profiles_record` (write) stores, from the campaign's finished runs (`judge_run_ids`), one profile per judge
  and criterion: both agreements, parse validity, the cases and runs it was measured on, and when. Any campaign that
  judge scores then reads its evidence tier from the profile where its own evidence decides none, and says so.
  `judge_profiles_list` (read) lists them. See
  [storing a judge's profile](judges-and-calibration.md#storing-a-judges-profile-for-other-campaigns).
