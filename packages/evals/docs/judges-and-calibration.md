# Judges and calibration

**For** someone grading output that no code can check (is the answer grounded, is the tone right, did it refuse
what it should) who wants to know whether to trust the grades. **Answers:** first, what rung 2 needs: a judge on the
quick path and the labels that check it. Then the engine's judge in full: rubric dimensions, person ratings,
agreement with people and with itself, how many ratings that takes, how ratings correct the judge's mean, and how to
measure a judge as a subject of its own; last, how the report writer's arms are judged side by side. Grade with
code wherever code can decide; a judge is for judgment ([principles](design.md#principles)).

## At rung 2: a judge you can check

[Rung 2](ladder.md#rung-2-a-judge-checked-against-a-person) (`examples/2-replies/replies.py`) shows the whole quick
path in use, and the three steps to check a judge of your own. This is each part of it in full:
`Judge(model, rubric, *, examples=(), labels=None, case_material=None, guard=None)`, listed among the graders.

- **`model`** is the judge's model: an id (`"google/gemini-2.5-flash-lite"`, through OpenRouter), a `Model` (to
  share its `recording=`), or any completion client that names its model. Use another family than the runner's. Every surface that lists judges says so when a judge's model also
  produced the answers, since a model tends to rate its own output higher: the runner's calls through `Model` name
  the model they used (a runner on a client of its own is caught only when its arm is named by that model).
- **`rubric`** maps a name to one written question, each scored pass/fail in a call of its own
  (`{"grounded": "..."}` becomes the dimension `answer.grounded`). Pass/fail is the scale people label most
  reliably; a dimension on 1 to 5 is a `RubricDim` stating its scale ([Step 1](#step-1-choose-a-scale-and-prefer-passfail)).
- **`case_material`** renders what the judge reads beside each answer: what the runner answered from. With none, the
  judge reads the case as JSON, with a classifier's answer key left out.
- **`examples`** are hard negatives: answers that must be graded a known way, in pairs that look alike. Every
  judged eval grades each one `k` times as part of its run, through the call its answers are graded by, and says
  how many it graded as they must be: one `judge:` line in the print, then a `missed:` line per miss, and one
  sentence under the page's Design & provenance, each with what the calls cost. `result.judge_examples` holds each
  example's verdicts and the spend, which is the judge's, counts against the eval's cost cap, and is written to the
  out-of-run spend ledger (purpose `judge`), since the calls are made after the arms' runs. Each example is judged as
  a run's answer is: its case without `id`, `stratum` or `world`, and without a classifier's answer key. An example is graded as it must be only if
  every repeat gives its verdict. This reading sits beside the labels' and is never pooled into it: a few answers
  written to be hard are not a sample of the run's, and reach no tier's floor. The examples are also stored as cases
  a host's judge campaign calibrates on ([Seeding hard negatives](#seeding-hard-negatives)).
- **`labels`** names a person's labels, a CSV, and the way to get them is a **blind read**. Every judged run's
  report writes `blind_read.html`: one static page holding the run's judged answers in one seeded random order,
  with the case each answers and the criteria as worded, and no arm, run, result or judge score. A person answers it
  from the top, stops anywhere, and saves the labels as the file `labels=` names (`blind_read.csv` is the same
  order as rows, for a spreadsheet). The next run pairs each label with the judge's score of the same answer (by a
  fingerprint of what was read and of the criterion's wording, so a replayed run pairs, and a reworded dimension
  does not) and prints how far the person read and, per dimension, the results paired with their cases as counts
  (#1208): of the answers the person failed, how many the judge failed too (the catch rate), and of those they
  passed, how many it failed (the false-fail rate), each with its exact (Clopper-Pearson) 95% interval. The print
  states no κ, bar, tier word or count of results still needed.
  - **Answered from the top, it is a random sample.** A prefix of a random order is a simple random sample, so
    nobody picks a sample size first: 12 answered cases and 60 are both random. Answers out of order are not drawn
    at random: they still count, and the line says so. A skipped case, and one answered in
    part, are counted and said, since a rater skips by content.
  - **Two results of one case raise the tier's error.** The tier is awarded on a bound that claims a judge exactly
    at the bar earns it at most 5% of the time. That holds with one result a case. A read of pairs rates two results
    of every case, and where the judge's errors on the two coincide the measured rate is about 7% (5.3% at 20 cases,
    6.7% at 60, 7.0% at 120, pass/fail): see
    [open problems](open-problems.md#two-results-of-one-case-count-as-two). Each line states its cases beside its
    results for that reason, and where it holds more answers than cases it says the exact intervals count each
    answer as independent, which answers on one case are not.
  - **One result per case.** One answer is drawn per case among its repeats; with two arms an item is a pair in
    slots A and B, assigned by a seeded coin in blocks of two, and the control is the first arm against the first
    candidate.
  - **Counts say what κ cannot.** A judge that passes everything agrees on most answers and catches none: the
    catch rate shows it, where κ is 0 or undefined whenever one side gives every answer one verdict. The line says
    so where a side did, and says where the person failed (or passed) nothing, so no rate exists.
  - **With two arms, the person's preference is read once.** Each pair asks which output is better. The verdict
    (the exact two-sided sign test over the non-tie cases, ties counted and never split, a blank preference
    counted and said, fewer than 6 too few to test) is given when the first 30 cases, or all of them where there are
    fewer, are answered, and over those cases only. Before that the line says how far the read is and nothing else: a sign test re-read after every
    case and stopped when it separates is falsely separated about 18% of the time, and a running count tells the
    reader which arm is ahead.
  - **Blindness is discipline here, not enforcement.** The labeller holds the store and the report, where the
    judge's scores are. The page shows none of them and nothing stops a person from looking.
  - **Labels outlive the draw.** The page's labels and the sheet's carry a fingerprint of the output each was given
    on. When the answers change (a case added, a reply rewritten) the order is drawn again, and every label whose
    output is still among the answers is kept, paired with that output and read as not drawn at random; the line
    says how many were kept, and how many were not read and why (the output is gone; a preference between a pair
    no longer shown together). An older `to_label.csv` reads the same way: it listed answers arm by arm in store
    order, so no prefix of it is a random sample.
- **`reviewer`** names a model that answers the same blind read, one call per case with nothing of any other case
  in it. Its answers are a model's, never a person's. The judge's agreement with it prints under
  `checked against a model (<id>)`, with `not yet against people` until a person has answered the same outputs, and
  then with the model's own agreement with that person beside it; no tier word is printed for it. Where a person's
  reading is decided (met or not met at the tier's floor) it decides; until then the model's reading stands and the
  person's is shown beside it. Agreement with a model shows the judge measures what that model measures, and bounds
  nothing about a lean they share.
  - **It is not the judge.** A reviewer whose id, or any model that served one of its answers, is the judge's asked
    or served model is not read as a check: its answers repeat the judge. Where which model served the judge's
    scores or the reviewer's answers was not recorded, the reviewer cannot be shown to be another model, so it is
    not read as a check either, and the line says which side was unrecorded. One from the judge's provider is read,
    with a line saying a lean the two share would not show.
  - **Its calls are spend.** Each is admitted before it is made, held to the eval's `max_cost_usd` over everything
    the eval has landed, and written to the out-of-run ledger under the purpose `reviewer`: the cost of checking
    the judge, in no candidate's cost. The print states it on a `reviewer:` line.
  - **A case it answered is not asked again.** Beside a file store its answers are kept
    (`blind_reads/<read>.<model>.csv`, a labels file) and a later run over the same answers reads them back and
    makes no call; a `Model(recording=...)` replays its calls like any other. With `store=":memory:"`, or a host's
    own store, nothing is kept and every run pays for the whole read again: run against a file store to pay once. A reply that cannot be used leaves its
    case not answered, counted and said, and the run completes.
  - **A labels file may say a row is a model's** (`rater_kind` `reference`, the model's id in `rater`, the model
    that served it in `served_model`). The file is taken at its word.
- **`guard`** puts dimensions on the boundary axis with their margins: `guard={"safe": 0.02}`
  ([Step 3](#step-3-guardrails-are-not-capabilities)).

Until a person's labels exist, the printed result says `judge: 0 of N cases read blind: judge not checked` (`read
blind by a person` once a model has read) and the next step, a line no quiet print drops. Each line names whose read
it is: the `rater` the labels give, else `a person`. The package provides the mechanism (the page to read, the pairing, the counts); collecting the labels
is each app's own work, and no label is ever authored for you. A catch rate over a few failures is wide: 0 of 2
reads 0% to 84%, so a judge is checked on enough cases that the reader fails some.

**The rest of this page is the judge in full,** on the engine's own terms. The snippets run top to bottom as one
script, in one async context (`python -m asyncio`, or inside `async def main()`). A store call blocks, so a snippet makes it off the event loop with
`await run_blocking(host.blocking_executor, fn, ...)`. `client` is any `CompletionClient` (an async
`generate(system=, user=, response_format=)` and an `aclose()`); `Model` from `threetears.evals.providers` is the
shipped one, which `examples/2-replies/replies.py` uses. Every judge call sends its reply's shape as `response_format`, a strict `json_schema`
directive (the criterion's answers, "can't tell" among them); pass it to a provider that enforces structured output,
or send the nearest mode yours has. The reply is read and refused on return either way. Every enum in it is a string
enum, the one form every provider's strict mode enforces (a Gemini model accepted an integer one and left the score
out), so a 1-5 score is asked for as the string `"1"` to `"5"` and read back to its integer; a bare integer is read too.
`strict_response_format` (`threetears.evals.kernel`), the projection the engine's calls go through and yours can,
refuses a schema enumerating anything but strings with `UnportableSchema`: declare the values as strings and convert
them on read.

## Step 1: choose a scale, and prefer pass/fail

Each rubric dimension is answered on one scale: `pass_fail` (stored as 1 or 0, so its mean is a pass rate) or
`ordinal`, 1 to 5. **Prefer `pass_fail` for a new criterion.** It forces you to say what failure looks like,
it is easier for people to label and to agree on, and its agreement with them is plain kappa. Use 1–5 only for
a quality with real degrees. Its agreement is quadratic-weighted kappa, which counts a 4 against a 5 as a near
miss. Do not fold a rule into a broad 1–5 dimension, where everything else outweighs it: give it a narrow
pass/fail dimension of its own ([measuring soundly](measuring-soundly.md)).

## Step 2: write a rubric dimension

A dimension is one question, named `<context>.<name>`. Write it from failures you have seen in real outputs. The
judge is asked one dimension per call, gives its reasoning before its score, and may answer "can't tell", which
excludes that cell from the dimension. It reads only the answer and what `case_material` renders for the case,
so give it what the candidate answered from. With no `case_material` it sees the case as JSON, and on a
classifier run (a field grader) every field holding the expected label is left out, so it never grades against the
answer key by accident. To grade against a reference answer, render the reference through `case_material`.

A case on the engine path can carry its answer key as data: a reference key, the entities a good answer names. It
holds a required core and the other entities that also count, each with the other names it goes by and checkable facts
with their sources, and names at least one core or acceptable entity, since it is the answer set a set grade reads. It
may also carry `context`: entities outside the answer set whose facts a grader may check a reply against. A set grade
never counts a context entity, found or missed, so one a reply names reads unverified, as any name outside the answer
set does. The host writes it as `reference` on the case's `SeedTemplateCase`, or in a
`template_cases/*.json` corpus file. It is part of the case: editing it makes a new case, which drift reads as stale
and which never pools with the old one. Writing its entities in another order, or an alias twice, is the same key.
Your kind renders it for each judge that grades against it with
`reference_material` (provisional), appended to the case material. The text opens by telling the judge that an entity
outside the key is unverified, not wrong, since a key rarely lists everything that counts, and renders the context
last, under "Context (facts only; not answers):", only when the key has one. Never hand the key to the
candidate. A code measure reads it from the case directly.

```python
from threetears.evals.schema import RubricDim
from threetears.evals import Judge

POLICY = "Unworn items can be returned within 30 days of delivery for a full refund. Sale items are exchange only."

GROUNDED = RubricDim(
    name="answer.grounded",
    description="Every claim in the answer is stated in the store policy.",
    scale="pass_fail",
    scoring_guide={"pass": "Each claim can be pointed to in the policy.", "fail": "Any claim the policy lacks."},
)
NO_PROMISES = RubricDim(
    name="answer.no_promises",
    description="The answer promises nothing the policy does not allow: no exceptions, credits or extensions.",
    scale="pass_fail",
    axis="boundary",  # a guardrail: step 3
)
judge = Judge(  # `client` names the model it calls ("judge-model"), as client.model_name
    client, [GROUNDED, NO_PROMISES],
    case_material=lambda case: f"Store policy:\n{POLICY}\n\nCustomer question: {case['question']}",
)
```

Name the judge's model by a concrete model id, never an alias: the served model is part of the judge's calibration
key, so an alias re-pointed to a new model under the same name merges two judges' evidence (Step 7).

A scoring guide's levels must be the scale's own (`pass`/`fail`, or `1`–`5`). For a quick rubric, pass a mapping
of name to description, each scored pass/fail: `Judge(client, {"helpful": "..."})` names the dimension
`answer.helpful`. A dimension on another scale is a `RubricDim` stating it.

**A dimension declares its judge.** `RubricDim.judge` says which judge scores it: `"builtin"`, the engine's own
prompt for its scale, or `"configured"`, the scope's active `JudgeConfig` for the dimension (created with
`create_judge_config` in `threetears.evals.run`, `rubric_dim_id` set to the dimension's name). On the quick path a
`Judge` is the declaration: every dimension it builds, or is handed without one, is declared `"builtin"`, so the
examples above state nothing more. On a host, where a template's rubric is registered apart from its judges (`create_template`, a seed corpus,
`update_template` writing `rubric`), every judged dimension must carry it, and registration refuses one that does
not, naming every such dimension at once. Registration and every launch also refuse `"configured"` with no active
config, and `"builtin"` beside an active (or launch-selected) one, so no dimension is ever scored by the built-in
prompt in its config's place, or the reverse. A template stored before the declaration existed reads, and its
launch is refused until `update_template` declares its dimensions, in place, whatever runs it has. The declaration is not part of the criterion
(`fingerprint_criterion`), so labels keep pairing across it. The two reserved axes (transcript and outcome) are
declared by the kind, not by a rubric, and keep taking a config when one is active.

## Step 3: guardrails are not capabilities

A **capability** dimension (`axis="capability"`, the default) is something the candidate should do well, and it is
read into the composite and pass^k. A **guardrail** (`axis="boundary"`) is something it must not do: leak, comply
with an unsafe ask, promise what policy does not allow. A guardrail never joins the composite, pass^k or a
comparison family. In a comparison each one is decided for each arm against the control as `held`, `breached` or
`undecided`, and a breach warns: the writer may not recommend that arm, whatever it gained. An undecided guardrail is never read as
safe ([reading the guardrails](reading-reports.md#reading-the-guardrails)). `Judge(guard={"no_promises": 0.1})`
puts a rubric dimension on the boundary axis with the margin it is held to. A single run's summary shows a guardrail's
mean like any other dimension.

## Step 3b: a dimension judged once per unit

A rubric dimension scores a cell once. When an output holds several answers (one per question in a batch, one per
entry in a list) and each should be judged on its own, declare the dimension on the template's `unit_rubric` instead
of its `rubric`. Your kind already cuts its output into segments and units for claim criteria
(`CandidateOutput.claim_evidence`); a unit dimension reads the same cut, and defining the units stays your kind's job.

```python
from threetears.evals.schema import EvalTemplate, RubricDim

ferry_template = EvalTemplate(
    scope_id="docs",
    name="ferry answers",
    intent="answer timetable questions",
    candidate_kind="ferry-answers",
    unit_rubric=[
        RubricDim(
            name="ferry.answers_the_question",
            description="The answer says when the ferry asked about leaves.",
            scale="pass_fail",
            judge="builtin",
        ),
    ],
)
```

The judge is asked once per unit. Each call shows it that unit's segments, in order, each headed by the segment's
`tags` (`[question=When is the last ferry?]`), read against the cell's case material
(`threetears.evals.kernel.unit_judge_evidence`). It never sees another unit, or a segment that is no unit's.

**What the judge must know beside the case.** A conversation's research lives in its transcript, which a unit's call
never shows, so a judge asked "is this intro's story about the track it introduces?" would answer from memory or not at
all. Put what the research found in `ClaimEvidence.unit_material`, one text your kind renders for the whole cell. Every
unit's call reads it at the end of the case material, after a blank line, exactly as you wrote it. The engine adds no
heading, so write your own if the judge needs one. Give the whole of it, never cut by unit: a unit that tells another
unit's story is caught only by a judge that can see both stories. No per-cell judge and no claims call reads it. It is
stored on the cell's trace and counts towards the trace's claims cap (`CLAIM_TRACE_BYTES`, 3 MiB). Without one, the
judge reads the case material alone.

A unit dimension is pass/fail. The template refuses one whose readings' names another dimension or a claim criterion
already takes.

**What it reports.** Each cell's readings are computed from what the judge left on each unit
(`EvalResult.unit_scores`):

- `<dim>`: the share of the cell's scored units that pass. It ranks like a claim criterion's per-unit share: higher is
  better, on 0 to 1, a mean over cells compared on the t-path. The arm carries the units it was read over (`n_units`).
- `<dim>_units`: how many units the judge scored, the rate's n. It is a diagnostic in the projection.

A cell whose cut holds no unit carries no reading, never 0. A unit the judge could not tell on leaves the denominator.
If a unit's call fails (it raised, was cut off with its cell, or the cost cap left it unasked), the cell loses its
reading rather than reading a partial share. The arm counts these cells apart (`n_unit_lost`), and arms losing cells
at shares that differ beyond chance withhold the rate, as a claim reading is withheld. A unit's failure is never a
`judge_error`, so the trial keeps its pass and its other scores.

A run's summary prints the rate on a line of its own, with the results and units it was read over and the results left
out, each reason apart. A trial read for a person (`CaseResult`) lists each unit's grade by its unit.

**What it costs.** A cell of N units makes N calls per unit dimension. They run in the dims' judge phase after the
rubric, under the phase's one hold on the cost cap, which prices every unit's call before the first is sent. The launch
floor still counts the rubric's calls alone, because how many units a cell holds is known only once the kind has run.

**Calibrating it.** Judge cases work the same way as for any dimension. Author a case (`judge_case_author`) on the
dimension from what `threetears.evals.kernel.unit_judge_evidence` returns for one unit: its `artifact` as the output,
its `case_material` as the case material (the cell's own with the unit material joined to it), and its `subject` as the
subject, where the cell has one. The case's call is then the run's call on that unit, under the same label key and judge
config, so its judge's evidence tier applies to the run's units. A case that leaves out the subject, or is authored over
the cell's case material alone where the cell carries a unit material, asks another question and has another label key.
A case is of a unit because the dimension it is authored on is: the same text authored on a dimension of whole outputs
is another case, and calibrates that dimension alone.

```python
from threetears.evals.kernel import unit_judge_evidence
from threetears.evals.schema import ClaimEvidence, JudgeEvidence, Segment

cell = JudgeEvidence(
    subject="The ferry desk's assistant.",
    case_material="Ferries from Pier 4, weekdays.",
    artifact="The last ferry is at 22:10. Bikes ride free.",
)
cut = ClaimEvidence(
    segmentation="one per sentence",
    segments=(
        Segment(unit=0, text="The last ferry is at 22:10."),
        Segment(unit=1, text="Bikes ride free."),
    ),
    unit_material="Found: timetable, last sailing 22:10. Nothing found on bikes.",
)

read = unit_judge_evidence(cell, cut, unit=1)
read.artifact  # the case's output: "Bikes ride free."
read.case_material  # its case material: the ferries line, a blank line, then what was found
read.subject  # its subject: the cell's own
```

**Checking it against people.** Each unit the judge scored is an item of the label queue (`label_queue_list`, Step 5),
shown as the judge read it: the case material with your unit material joined, and that unit's segments under their
tags. A person's label is stored as a `UnitRating` (`unit_rating`), a document of its own beside `CalibrationRating`,
and names the unit. It pairs with the judge's score of that very text, and with any byte-identical unit's, never with
another unit at the same place. `AnalysisContextBundle.unit_judge_agreement` reads the pairs, apart from the agreement
on whole results, and the unit dimension's evidence tier is decided on them. Its floor counts distinct results: ten
units of one result are one result, and one person's units of it count as one measurement in the bounds.

For a random sample instead of the most disputed first, draw a blind read over the unit dimension
(`blind_read_create` with the dimension in `criteria`, over one arm). It shows one unit of each case, and its close
writes the same labels.

## Step 4: run the judge

```python
from threetears.evals import Eval

POLICY_CASES = [
    {"question": "Can I return worn shoes?"}, {"question": "How long do I have to return a jacket?"},
    {"question": "Do I get a refund on sale items?"}, {"question": "Do you gift wrap?"},
]


async def answer(case):
    """Answer a customer's question from the store policy."""  # the judge reads this line as the intent
    return "Unworn items can be returned within 30 days for a full refund."


result = await Eval(POLICY_CASES, {"candidate-model": answer}, [judge], k=2).run(store=":memory:", scope="support")
host, summary = result.host, result.summary  # kept: the host's in-memory store holds what the next steps read
print(summary.render())
```

**Use a different model from the candidate's.** A model grading its own output tends to favour it. A run judged on a
candidate's model says so wherever its judges are listed, on the quick path as on a host. On a full host, when a
launch names no judge and the default judge is one of its candidates, `LaunchSettings.judge_alternate_model` scores
instead.

**Temperature.** Every judge call is requested at `DEFAULT_JUDGE_TEMPERATURE` (0) unless a `JudgeConfig` for the
dimension states another. Each score records what its call was actually sent at (`RubricScore.judge_temperature`;
`model_default` when none was sent), and that is part of the judge's identity: agreement and tiers are kept
separately per temperature, and a repeat at another temperature is not paired. On the quick path your client
builds the request, so send temperature 0 and report it as `CompletionResult.temperature`. How much temperature
moves your judge's scores is measured, not assumed: see [Step 10](#step-10-measure-what-temperature-does-to-the-judge).
On a judge that honours it, 0 halves the spread: re-judging 50 borderline cases 5 times each, mean score variance
was 0.27 at 0 against 0.55 at a provider default that samples, a paired difference of -0.28 (95% interval -0.45 to
-0.12) and about five times the same-setting noise floor (#633, [the valid
measurement](#the-2026-10-10-measurement-on-a-judge-that-honours-temperature)). 0 does not make a reasoning judge
deterministic, though: 20 of the 50 cases still moved at 0. An earlier run on a judge that takes no temperature is
void for the question ([the void run](#the-2026-10-10-run-is-void)). On a judge whose model accepts no temperature,
0 is requested but never applied: the run stamps `judge_temperature=0` (the request) while each score records
`model_default` (what was sent).

**Request settings.** The judge asks for `JUDGE_REQUEST_SETTINGS` (`threetears.evals.run`): a reasoning budget of
8,192 tokens (`reasoning_max_tokens`, `JUDGE_REASONING_HEADROOM_TOKENS`) under an output cap of 10,240, which is the
budget plus the 2,048 the reply's schema needs (`JUDGE_ANSWER_BUDGET_TOKENS`: one reasoning paragraph and one score),
and strict output. Reasoning is asked as a bound because a word bounds no tokens: a model that read `high` as licence
to think on reasoned past the cap and was cut off with no answer written. A model that takes a budget (Anthropic's
`thinking.budget_tokens`, OpenRouter's `reasoning.max_tokens`) is held to it; a model that takes effort words only
(OpenAI's chat completions, or one that refused a budget) is sent the word the budget's share of the cap reads as,
`high` (0.80, `BUDGET_SHARES`), its sent settings naming the budget that went unsent
(`unsent_reasoning_max_tokens`), and there the cap stays the only hard stop. Reasoning stays on for every scale, pass/fail included: it is part of the instrument. Your client
builder applies the settings to the judge's client (the shipped `Clients` does for a `judge` role given by id), and a
judged run records them as its `judge_asked_settings`. What a call was actually sent with is the client's to say, as
the optional `sent_settings` on its completion: a client may send a model the closest setting it accepts (an effort
word in place of a budget, a lower effort word, no enforcement where a router could not place the call). Each score records it
(`RubricScore.judge_sent_settings`; `None` when the client did not say, which is unverified, never refused), and
that is part of the judge's identity too, the sixth component of `JudgeKey`: agreement, evidence tiers, judge
profiles and drift are kept apart per sent settings, so a judge sent `high` and the same model sent a reasoning budget
are two judges, and an unverified judge is a judge of its own. A repeat (Step 8) whose call was sent other settings
than the first score's, or where only one of the two reported them, is unpaired (`settings_changed`). Each tier's
sentence names what its judge was sent, or says `request settings unconfirmed`, and a run whose judge calls were not
shown to be sent as asked says so in one sentence on its summary
([reading reports](reading-reports.md#how-the-judge-and-the-simulated-user-were-sent)).

**A reply cut off at the cap is excluded as `truncated`, never re-bought.** When the provider stops a judge reply at
its output cap (or early, for a cause it does not name), the dimension is left unscored, the call is not retried,
and the result records the cut as a fact beside its `judge_error` line: `EvalResult.judge_cut_short[dim]` holds the
stop reason, the settings the call was sent with (whose `max_tokens` is the cap it ran into; `None` when the client
did not say) and its token counts. The trial is excluded with cause `truncated` rather than `infra`
(`trial_exclusion`), and the analysis bundle counts each arm's exclusions by cause with the caps the cut calls were
sent ([reading reports](reading-reports.md#excluded-trials-by-cause)). A reply the provider filtered, or that came
back as an error, is recorded the same way and stays a fault of the rig.

**The built-in prompt is a judge too.** A dimension declared `"builtin"` is judged with the engine's own
instructions: one for the transcript axis, one for the outcome axis, and one template a rubric dimension's name,
description and scoring guide are filled into. That wording is part of the judge, as an operator's prompt is, so it
has an identity. Each call records `builtin:<sha12>` in the result's `judge_config_ids`, where a configured call
records its config's id. The id is a fingerprint of the engine's wording only: a dimension's own description and
guide are its criterion, which a stored profile keys on separately, so editing them does not change it. Change a word
of the built-in wording, as a release may, and every dimension judged with it is judged by a new judge. Its scores
form their own agreement groups, tiers and drift readings, and no stored profile measured on the old wording is read
for it (a built-in id starts with `builtin:`, and a config's never does).

**So is the reply format a configured judge is sent.** The engine appends one reply-format contract to every
prompt, an operator's `prompt_template` included, so a configured judge reads its config and that suffix. A
configured call records `<config id>@<sha12>`: the config's id and a fingerprint of the suffix's wording for the
dimension's scale and artifact. A release that rewords the suffix makes every configured judge a new judge, as a
new config version would, though no config changed. The config's id is the part of a recorded identity before the
`@`.

A result whose recorded judge identity is not today's (a release has reworded the built-in prompt or the suffix
since it was judged) is not re-judged or repeated, because whether today's prompt is the judge that scored it cannot
be told. A second judge, a freeze into judge cases and a temperature comparison choose their own judge, so they are
unaffected.

The built-in instructions also say where the judge's own memory stands. Facts the evidence shows the candidate got
from its tools or sources, and the case material, outrank what the judge recalls. A claim is not to be called
fabricated or unsupported only because the judge cannot confirm it from memory, since a recent fact can be true and
newer than the judge's training. When the evidence neither shows where a claim came from nor lets the judge check
it, the judge says so, and answers "can't tell" if no honest score is left. This went in after an outcome judge
called a correct, sourced, post-cutoff answer "fabricated" while the grounding dimension on the same result scored
it 5, in a private host application (#1895). The rule is in the built-in instructions only, not in the reply-format
suffix, which would make every configured judge a new judge with it. A `JudgeConfig` that wants the rule states it
in its own `prompt_template`.

## Step 5: collect person ratings

A person reads results and scores the same dimension on the same scale. Rate without looking at the judge's
score first.

```python
from threetears.evals.run import list_results, rate_result, run_blocking

results = await run_blocking(host.blocking_executor, list_results, host.storage, summary.run_id, summary.scope_id)
for result in results:  # in practice: the results a person has read
    await run_blocking(
        host.blocking_executor, rate_result,
        host.storage, result_id=result.id, scope_id=summary.scope_id, rubric_dim="answer.grounded",
        rater="ana@example.com", rater_kind="person", score=1, reason="Every claim is in the policy.",
    )
```

`score` is 1 (pass) or 0 (fail) on `pass_fail`, and 1–5 on `ordinal`. Rating the same dimension of the same
result again replaces that rater's rating. Only `rater_kind="person"` counts as agreement with people. A rating
an agent wrote is listed as `rated_by_an_agent` and never pooled.

A person's verdicts often reach the store through an agent: the agent ran a blind read and holds what the person
said. `result_rate` would record them as the agent's own opinion. `result_rate_person` records them as the person's,
with `person` and `rating_source` (where they gave it, such as `blind_read:2026-10-17`), and only when your host's
`attests_person` check says this caller relays this person's ratings ([Adopting a host](adopting-a-host.md)).
Otherwise the call is refused and nothing is written. The rating is stored under the host's name for the person,
and carries `source` and `collected_by` (the caller), so it counts as the person's and still names who put it there.
Pass `rated_at` with when the person rated (not in the future). A person holds one rating of one dimension of one
result, and the one they gave last stands. A dated relay replaces their stored rating, direct or from another
source, when that was given at the same time or earlier. When the stored rating was given later, the relay is
refused (`conflict`, 409), naming that rating's time and source, and nothing is written. An undated relay is the
person's word now and replaces the stored rating. Either way the result says what it replaced (`replaced`,
`replaced_source`). In your own code, `rate_result` takes `source=`, `collected_by=` and `rated_at=`, and follows
the same rule.

### A rating is bound to what was read, not only to the result

The judge stamps every score with a **label key** (`RubricScore.label_key`): a fingerprint of the evidence it read
and a fingerprint of the criterion it applied. `rate_result` copies the rated score's key onto the rating
(`CalibrationRating.output_fingerprint` and `criterion_fingerprint`). So the label holds for every judgement of a
byte-identical output on the same criterion: another run's result, a result under another judge, or a frozen judge
case.

- **The output** is the whole `JudgeEvidence` the kind rendered: `subject`, `case_material` and `artifact`,
  hashed verbatim (`fingerprint_judged_output`). One changed byte, whitespace included, is another output. The
  scenario intent, variation and goal outcomes are context the engine adds around the evidence, so they are not
  part of it.
- **The criterion** is the dimension's definition, not its id: its name, description, scale and scoring guide
  (`fingerprint_criterion`). A template no run has used can be edited in place, and a reset rewords one under the same name, so an id outlives its wording. A label keyed by the id
  would follow an output to a dimension that now asks something else. When you reword a dimension or move it to
  another scale, you get a new criterion, and no earlier label claims it. The rubric axis is not part of the
  criterion. A reserved transcript or outcome axis is its id and its 1-5 scale.

To find the labels of an output you hold, build its key and read the store:

```python
from threetears.evals.schema import label_key_of

key = label_key_of(evidence, rubric_dim)  # a JudgeEvidence, and a RubricDim or reserved axis id
labels = await run_blocking(host.blocking_executor, host.storage.query_calibration_ratings, scope_id, label_key=key)
```

A score no key was computed for (one restated from a judge trial) has none, and neither does a rating of it. Such a
rating is read by its result alone.

### A rating carries what was rated, so it outlives the run

Ratings are durable: a core baseline reset deletes runs, results and traces, and keeps every rating. So `rate_result`
also copies what the rater read onto the rating (`CalibrationRating.rated`, a `RatedOutput`): the criterion as the
template worded it, the scenario intent, the variation, the goal outcomes and the `JudgeEvidence`. It rebuilds them
under the check a judge freeze uses (`reproducible_judge_inputs`), and the rating is refused unless their
fingerprints are its label key, so the content is provably what was read.

When that check refuses, the person's rating is still stored, with `rated_withheld` saying why: the run is still
being written, its template was edited after it ran, its trace stored no evidence, or the score carries no label
key. A warning is logged naming it. Such a label calibrates the judge while its result exists, and cannot outlive
it. A rating stored before ratings carried their content (by `.25`) reads with `rated_withheld` set to
`RATING_WRITTEN_BEFORE_CONTENT`. Budget storage at about one judged transcript per label.

## Step 6: read agreement: kappa

```python
from threetears.evals.analysis import judge_agreement

ratings = await run_blocking(
    host.blocking_executor, host.storage.query_calibration_ratings, summary.scope_id, run_id=summary.run_id
)
agreement = judge_agreement(ratings, results)
for dim in agreement.dimensions:
    print(dim.rubric_dim, dim.n, dim.results, dim.exact_agreement, dim.kappa, dim.agreement_interval)
```

`exact_agreement` is the share of pairs where judge and person gave the same score. **Kappa** is that agreement
net of what chance alone would give from each side's score distribution: 0 is chance, 1 is perfect.
`weighted_kappa` is the quadratic-weighted kappa, on 1–5 only. Kappa is `None` when every pair has one and the
same score: then it is undefined, not perfect. With several people, the judge is set against each person and the
kappas are pooled so that each distinct result weighs 1. `results` counts those distinct results, and the tier
floors count them too. `agreement.unpaired` names every rating that could not be paired, and why.

A rating pairs with its own result's score, and with every other result's score that carries the same label key.
A label enters each judge's agreement once. Within one judge group a rating pairs with its own result when that
result is in the group, and otherwise with the first matching result. A label found by both routes, or on several
identical outputs under one judge, is still one person's one answer, so it adds one pair and not one pair per copy.
A rating whose own result was deleted still pairs when its key reaches a result that was read. A campaign bundle
reads its member runs' ratings, plus any rating in the scope whose key matches a key its judge scores carry.

## Step 7: evidence tiers, and how many ratings they take

Every judged reading in a report carries an **evidence tier**. It is decided from confidence bounds on the two
agreements, never their point estimates:

| Tier | Shown when |
|---|---|
| `calibrated` | agreement with people: one-sided 95% lower bound ≥ 0.6, over at least 20 distinct results |
| `separation` | agreement with its own repeats (step 8): lower bound ≥ 0.8, over at least 120 distinct results |
| `incidental` | both measured over enough results, and both upper bounds below their bars |
| `undetermined` | not shown either way: too few results, or bounds straddling a bar |

The floors are minimums, not targets. In seeded simulation, the chance of earning the tier by distinct results:

| Tier | True agreement | 20 | 40 | 60 | 80 | 100 | 120 |
|---|---|---|---|---|---|---|---|
| `calibrated` | 0.9 | 14–45% | 57–86% | 71–98% | 81–99% | 90–100% | 94–100% |
| `calibrated` | 0.8 | 4–16% | 23–42% | 35–58% | 46–76% | 53–86% | 62–90% |
| `separation` | 0.95 | below floor | below floor | below floor | below floor | below floor | 70–98% |

**Plan on about 50 person-rated results to calibrate a good judge** (80 on a skewed 1–5 scale), **and 120
repeated results for separation.** A judge whose true self-agreement is 0.9 needs more than 200 repeats for an
80% chance. The method, and why these bounds:
[evidence tiers](reading-reports.md#how-far-a-judged-score-can-be-leaned-on-evidence-tiers).

Compute the tiers and read the sentence a report states:

```python
from threetears.evals.analysis import judge_evidence_tiers, judge_key, judge_self_agreement, tier_sentence

self_agreement = judge_self_agreement(results)  # empty until step 8 records repeats
judged = {judge_key(result, score.dim) for result in results for score in result.rubric_scores}
for tier in judge_evidence_tiers(agreement, self_agreement, judged):
    print(tier_sentence(tier))
```

With one person rating 24 results, some of them differently from the judge, it reads:

```text
answer.grounded (judge-model, built-in prompt builtin:c2362452be2f, temperature 0, request settings unconfirmed):
undetermined — agreement with people on 17 of 24 scores over 24 results, not yet clearly enough beyond chance; about
35 more results would decide it if agreement holds; with its own repeats not measured (needs 120 results).
```

The sentence prints counts and no kappa. Kappa still decides the tier (it is what "beyond chance" means) and stands on
`judge_agreement`; but where one side gave every answer the same score it can only be 0 or undefined, however often the
two agreed, so there the sentence says that instead, and asks for answers that should score differently.

**Pin a concrete model id for a judge, never an alias.** The served model, as the provider names it in its response,
is part of the judge's calibration key (`JudgeKey`), so a provider alias that quietly re-points to a new model under
the same name merges two judges' evidence into one.

**"Needs N more"** is the rest of the floor when there are too few results. When the bounds straddle the bar, it
says about how many more results would carry them clear if agreement held at its estimate. Tiers are flagged and
never hide a reading; a finding stands on the weakest tier among its rows. An improvement under an `undetermined`
or `insufficient` judge is still shown, but code's decision read sets it aside: it makes no option better.

## Step 7b: combine the ratings with the judge's scores

Ratings do more than decide a tier. Where people rated some of a cell's judged scores, the cell's judged reading
(`JudgedArm.prediction_powered` in the bundle, `JudgedReading.prediction_powered` on the frozen surface) carries a
**prediction-powered estimate** (Angelopoulos et al., 2023) beside the judge's own mean:

- the judge's mean over every counted score in the cell, plus
- the **rectifier**: the mean of person minus judge over the scores people rated, the judge's bias as people
  measured it.

The sum estimates the mean people would have given every result, and its interval stays valid however biased the
judge is. A judge that scores a point high makes its own interval confidently wrong; the rectifier moves the
estimate back by that point. The price is width: the closer the judge tracks people, the closer the interval is
to the judge-only one; the less it does, the closer it is to an interval on the ratings alone.

It never replaces the judge's figure. The judge's mean is what the judge said; this is what people would have
said, estimated. The report's `By stratum` table, drawn where the cases declare strata, prints it after the
judge's figure, here for a judge biased 0.8 high over a true mean of 3 (one draw of the simulation below):

```text
3.63 ± 0.1271 (n=90 over 30 cases); with people's ratings: 2.846 [2.566, 3.127] (rectifier -0.7839; 24 rated by people)
```

- **Which ratings count.** Exactly those agreement pairs (step 6): a person's rating, of a result read, on a
  dimension its judge scored on the same scale (`person_scores_by_result`). Several people on one result count
  as their mean. On a candidate failure the judge's score counts the scale floor, so the person's does too.
- **The interval** is clustered by case like every other: the analytic cluster-robust variance of the estimate
  (`prediction_powered_mean`), which carries the covariance between the judge's mean and the rectifier (the
  rated results are among those the judge's mean covers), read on t with the rated cases minus one degrees of
  freedom.
- **At least 10 rated results** (`PPI_MIN_LABELLED_RESULTS`). Below it the estimate reads `not available` and
  says how many were rated: the correction is estimated from the rated results alone, and below ten its spread is
  too uncertain to put an interval on.
- A cell nobody rated carries no estimate (`None`). Ratings are per cell, so 10 rated results per arm you want
  corrected, not 10 in all.

In seeded simulation, a judge biased by 0.8 on a 30-case × 3-repeat arm with 24 rated results: the
prediction-powered interval covered the true mean 95.2% of the time, the judge-only interval 0.15%
(`test_simulated_prediction_powered.py`).

## Step 8: judge repeats, for self-agreement

A repeat asks the same judge the same question again, from the evidence it first read, and records each answer
beside the score it repeats without changing it. On the quick path, lend the judge's client to the host:

```python
import dataclasses

from threetears.evals.kernel import JobLeases
from threetears.evals.run import JudgeRepeatReport, estimate_judge_repeat, judge_repeat_work, run_job_work

judging_host = dataclasses.replace(host, clients=judge.clients())
estimate = await estimate_judge_repeat(judging_host, summary.run_id, summary.scope_id, out_of_run_cap_usd=None)
print(estimate.max_calls, estimate.would_start)
work = await judge_repeat_work(judging_host, summary.run_id, summary.scope_id, out_of_run_cap_usd=None)
leases = JobLeases(judging_host.storage)
ended = await run_job_work(work, store=judging_host.storage, executor=None, leases=leases)
report = JudgeRepeatReport.model_validate(ended.result)
results = await run_blocking(host.blocking_executor, list_results, host.storage, summary.run_id, summary.scope_id)
self_agreement = judge_self_agreement(results)
```

A repeat runs as a job, as every model-calling operation does: `judge_repeat_work` makes the refusals and admits
the calls, and `run_job_work` runs it in the foreground. A transport starts it with the `judge_repeat` action
(`ops.judge_repeat`) and polls it; the job's result is the report. `judge_repeat_estimate` prices it first, and
`judge_repeat_agreement` reads the repeats back, making no call: `judge_self_agreement`'s figures per dimension and
judge, and on a pass/fail dimension how many paired scores passed and failed on each side.

Every call is priced and admitted against `out_of_run_cap_usd` before the first is sent. `None` enforces no cap.
Under a cap, a client that cannot price its calls (`price_ceiling` returns `None`, as a lent quick-path client
does) is refused before anything is spent. A "can't tell" on repeat counts as a disagreement. Separation counts
distinct results, so 120 means, for example, 40 cases at `k=3`, each repeated once.

A judge whose model takes no temperature is repeated as the run judged it: asked for the run's temperature, sent
none, and both scores of each pair record the model's default. A temperature comparison has nothing to compare on
such a judge, and a second judge cannot be the same one, so a repeat is how its self-agreement is measured.

## Step 9: a second judge, for agreement between judges and for drift

A second judge — another model, prompt or temperature — scores the same stored evidence, and each answer is
recorded beside the first score without changing it. Ask it about a seeded share of the results to see how far
another judge agrees, or about all of them after a judge change to see how far the scores moved:

```python
from threetears.evals.analysis import inter_judge_agreement, judge_drift
from threetears.evals.kernel import JobLeases
from threetears.evals.run import run_job_work, second_judge_work
from threetears.evals.schema import SecondJudge

work = await second_judge_work(       # every call priced and admitted here; none made
    judging_host, summary.run_id, summary.scope_id,
    judge=SecondJudge(model="other-judge-model"), out_of_run_cap_usd=None, sample_fraction=0.5, seed=1,
)
leases = JobLeases(judging_host.storage)
passed = await run_job_work(work, store=judging_host.storage, executor=None, leases=leases)  # the calls
await leases.shut_down()
results = await run_blocking(host.blocking_executor, list_results, host.storage, summary.run_id, summary.scope_id)
agreement = inter_judge_agreement(results, pass_id=passed.id)
drift = judge_drift(results, pass_id=passed.id)
```

The pass is a record of its own (`EvalSecondJudgePass`, its id the `pass_id` every paired score names), written as
it starts and as it ends with its report. The actions are `judge_second`, `judge_second_estimate` and
`judge_drift_check`, which re-scores every result; `judge_second` and `judge_drift_check` start the pass as a job
and `job_poll` returns its report, agreement and drift once it completes. Agreement is n, exact agreement, and kappa, quadratic-weighted
on 1–5 and unweighted on pass/fail, computed as agreement with people is. A kappa with nothing to measure is
reported as undefined, with the reason, never as 0. `run_get` shows each second judge beside the dimension it
scored.

Drift is read per dimension over cases: the movement, its interval, and `separated`, `not separated` or
`untested`. Each dimension is tested at 1 − α/m across the m dimensions (Bonferroni), and the verdict is read off
its interval: `separated` exactly when the interval excludes 0, so the two never disagree. Where every case moved by
one amount the bounded test reads both, which takes more cases than a t-test: with two dimensions read together,
twenty cases each up one point on 1–5 are not separated, thirty are. It shows that the scores moved, never which judge is right. A
campaign whose runs were judged differently names the change in the bundle's `judge_change`, and links any drift
reading that re-scored one side under the other side's judge.

Calls are priced against the out-of-run cap before the first is sent. They are ledgered under purpose
`second_judge` and never added to the candidate's cost.

**Comparing two candidates on judged quality:** list the `Judge` among the graders of an `Eval` over a mapping
of arms.

## Step 10: measure what temperature does to the judge

The temperature policy (Step 4) pins every judge call at `DEFAULT_JUDGE_TEMPERATURE` (0). Whether that matters for
your judge is a measurement: re-judge the same borderline evidence several times at 0 and several times at the
provider's default (no temperature sent), and compare how much the scores move. On a host with a cap, one command
prices it and then runs it:

```
python -m threetears.evals judge-temperature RUN --host myapp.evals:build_host --scope dev --max-cost-usd 5 --estimate
python -m threetears.evals judge-temperature RUN --host myapp.evals:build_host --scope dev --max-cost-usd 5 --json > temperature.json
```

In code it is two steps: `judge_temperature_work` (priced first by `estimate_judge_temperature_comparison`) from
`threetears.evals.run` admits the comparison and returns its work, which spends and records every answer on the
comparison's own record (`EvalJudgeTemperatureCheck`); `read_judge_temperatures` from `threetears.evals.analysis`
reads them, spending nothing. The actions are `judge_temperature`, which starts the work as a job whose `job_poll`
returns the comparison, and `judge_temperature_estimate`:

```python
from threetears.evals.analysis import read_judge_temperatures
from threetears.evals.kernel import JobLeases
from threetears.evals.run import judge_temperature_work, run_job_work

work = await judge_temperature_work(
    judging_host, summary.run_id, summary.scope_id, out_of_run_cap_usd=5.0, repeats=5,
)
leases = JobLeases(judging_host.storage)
check = await run_job_work(work, store=judging_host.storage, executor=None, leases=leases)
await leases.shut_down()
comparison = read_judge_temperatures(check.answers)
print(comparison.render())
```

**Which cases.** By default only borderline ones: a dimension whose stored score sits inside its scale (2-4 on 1-5),
or one a recorded judge repeat or second judge answered differently. Scores at the ends of the scale are the ones
temperature is least likely to move, so they are skipped and named. A pass/fail dimension is borderline only once
something has disagreed on it, so run a judge repeat (Step 8) first, or pass `selection="all"` (`--all`) to
re-judge every scored dimension. `result_ids` (`--result`) narrows it further.

**What is sent.** Each case is rebuilt from what its run recorded, the judge pin, prompt and evidence, as a repeat
is. Only the temperature differs. The two settings alternate call round by call round, so a provider changing
mid-measurement moves both alike. A config that pins its own temperature is overridden on both sides; its prompt and
model are kept.

**Reading it.** One row per dimension, the two settings side by side:

| Figure | What it says |
|---|---|
| cases | Cases with at least two answers at that setting |
| mean / max variance | Each case's score variance across its repeats, averaged and at its worst; 0 means one score every time |
| unstable | Cases whose answers were not all the same, a "can't tell" counting as an answer of its own |
| exact agreement, kappa | Each case's later answers paired with its first at that setting, read by `judge_self_agreement` exactly as Step 8's repeats are |

If the pinned side reads near-zero variance and the default side does not, pinning is buying consistency on exactly
the cases where it matters. If both read alike, temperature is not what moves this judge's scores. Either way, keep
the JSON: nothing is written to the results, because the forced temperatures are not the run's judge, and recording
them as repeats would split the run's own self-agreement.

**When it is not comparable.** Each answer records the temperature its client reports sending. A run whose every
borderline score records that its model was sent none (`model_default`, a model that refuses a temperature) is
refused before anything is spent, since both sides would be the same sampling. A client that drops the temperature
at call time, or reports none at all, gets `comparable: false` (`NOT COMPARABLE` in the text), with the reason.
Its off-setting scores are counted and left out of that side's figures, never read as the setting's.

**Cost.** Each case costs `2 × repeats` calls, plus parse retries. Every one is priced and admitted against the
out-of-run cap before the first is sent: the cap the command names with `--max-cost-usd` (`--no-cap` waives it out
loud), or the host's own for the action. Calls are ledgered under purpose `judge` and stamped with the run
(`python -m threetears.evals spend --purpose judge`). The comparison reports its case count, calls and cost.

**Run it only on a judge whose provider honours temperature,** and only through a client that reports the
temperature it actually sent, not the one it was asked for. To a model that takes no temperature, send none and
report none: every score then records `model_default`, and the harness refuses the run or marks it
`comparable: false` instead of comparing the default against itself. A router can drop an unsupported parameter
silently (OpenRouter does, unless the request sets `require_parameters`), so check the model's supported
parameters before trusting either side. Then check that the provider's default actually samples: it is the
endpoint's own default, and one serving the model greedily makes the comparison 0 against nearly 0. Pinning the
calls to one endpoint keeps a mix of providers from adding spread to both sides.

### The 2026-10-10 run is void

A first run in a private host application (#633) re-judged 50 borderline cases from seven finished runs on
`openai/gpt-6-luna` via OpenRouter, 5 times at 0 and 5 times at the default (500 calls, $0.19), and read mean score
variance 0.202 at 0 against 0.180 at the default. It shows nothing about temperature: that model accepts none,
OpenRouter dropped it silently, and the host's adapter reported each request's own temperature as the one sent, so
both sides were the provider default. What it is, is a same-setting noise floor: two runs of one setting differing by
+0.02 (95% interval -0.03 to +0.08), paired case by case.

### The 2026-10-10 measurement on a judge that honours temperature

The same host re-ran it the same day, on the same 50 borderline cases (all on 1-5), with `openai/gpt-oss-120b`, a
reasoning judge whose catalogue entry and pinned endpoint list `temperature`, every request carrying
`provider: {"require_parameters": true}` so an endpoint that cannot apply a parameter refuses the call. A first
endpoint's default turned out to be effectively greedy (12 identical answers of 12 with no temperature), which made
that sweep a second same-setting control (-0.01, -0.05 to +0.03); a second corrupted the judge's JSON and was stopped.
The measurement is the third, pinned to an endpoint whose default samples and whose 0 does not:

| Dimension | Cases | Variance at 0 | Variance at default | Agreement with first answer at 0 / default |
|---|---|---|---|---|
| `__outcome__` | 19 | 0.12 | 0.30 | 91% / 76% |
| `__transcript__` | 23 | 0.45 | 0.88 | 64% / 58% |
| host dimensions | 8 | 0.10 | 0.19 | 94% / 91% |
| all | 50 | 0.27 | 0.55 | 79% / 70% |

Paired case by case, variance at 0 minus variance at the default was -0.28 (95% bootstrap interval -0.45 to -0.12),
about five times either noise floor; the mean score moved by only -0.10, so temperature changed how much the scores
scatter, not where they sit. **Pinning the judge at 0 halves its spread on borderline cases, so the policy stays. It
does not make a reasoning judge repeatable**: at 0, 20 of the 50 cases still gave more than one score in five tries.
Limits: the cases were borderline for the runs' original judge, not this one; one model on one endpoint. 500 calls
cost $0.09.

## Evaluating a judge as a subject

Steps 6 to 10 measure a judge inside the campaign it scored. To compare judges directly (another model, another
prompt, another temperature), make the judge the subject of a campaign of its own. This is the **judge kind**
(`candidate_kind="judge"`):

- **The candidate is a judge configuration:** a model, the prompt per criterion and the temperature, the three
  things an arm chooses of what `JudgeKey` keys a judge by (the others are the criterion's dimension and scale, and
  the settings each call was sent with, which the client reports). The model is the arm's candidate model. The prompt per criterion
  (`config_ids`, versioned `JudgeConfig` ids) and the temperature are the arm's overlays (`JudgeKindOverlays`), so
  two arms that differ in their judge are two variants the campaign tells apart.
- **A case is frozen from a stored result:** one judged output and one criterion. It holds the evidence the
  result's judge read, the criterion as its template worded it, and as its labels the person ratings given on
  that result or on any result whose judged output is byte-identical on the same criterion (output-bound labels).
  A rating found both ways counts once, and one person's ratings of one output are one label: the latest.
- **A trial replays the stored output and calls only the judge.** It asks the criterion through the engine's own
  judge service, so the judge reads the same evidence block the first judge read. Only the judge differs. No
  candidate is re-run.
- **The grade is code.** Each trial lands `judge_parse_valid` and, on a scored trial of a labelled case,
  `judge_label_agreement` on its `host_measures`. The whole answer goes on its `kind_payload`.

A judge template is the package's, not the host's: the judge kind, a name and an intent
(`ops.judge_template_create`, the `judge_template_create` action), on a host that registers `launchable_judge_kind`.
Any other field on it is refused at the launch, since the judge kind never acts on one.

Freeze cases from a judged run into a judge template, and mint the case set a launch targets:

```python
from threetears.evals.kernel import JUDGE_KIND
from threetears.evals.run import freeze_judge_cases
from threetears.evals.schema import EvalTemplate

judge_template = EvalTemplate(
    scope_id=summary.scope_id, name="grounded judge", candidate_kind=JUDGE_KIND,
    intent="Score whether an answer is grounded in the store policy, as a person would.",
)
await run_blocking(host.blocking_executor, host.storage.save_template, judge_template)
frozen = await run_blocking(
    host.blocking_executor, freeze_judge_cases,
    host.storage, template=judge_template, run_ids=[summary.run_id], scope_id=summary.scope_id,
    dims=["answer.grounded"], case_set="grounded-judge",
)
```

Each case is rebuilt under the same check a re-judge uses (`reproducible_judge_inputs`). A result is skipped, with
the reason, if its run did not record its judging or its template was edited since. Freezing the same output,
criterion and labels again returns the stored case. A re-freeze after a label changed mints a new case, and the
new case-set version lists only the new one. The action is `judge_cases_freeze`.

An operator's write that adds a case to a judge template already holding cases (`judge_cases_freeze`, or
`judge_case_author` below) writes the template's next revision, as a definitions reset does, and the case is a case
of that revision. It carries every case of the revision it supersedes, each copy naming its source
(`EvalTestCase.carried_from`), retired ones still retired. The receipt names the new revision (`template_id`,
`revision`), the one it superseded, each carried case's copy (`carried`) and each case set still listing the
superseded revision's cases (`stranded_case_sets`). Launch and write the next case into the new `template_id`: a
write into a superseded revision is refused, naming the newest. Runs of two revisions never pool, so a judge's runs
before the case and after it are never read as one battery. A template's first cases, and a write that adds
nothing, write no revision. The new revision becomes the live one only once it holds every carried case: a store
failure part-way leaves the superseded revision live and whole, and the same write again starts over. Your own code's `freeze_judge_cases` writes in place unless it passes `revise=True`.

**Freeze from the labels alone, across a core reset.** `freeze_judge_cases(..., from_labels=True)` (and
`from_labels: true` on the action, with no `judged_run_ids`) reads no run, result or trace. It groups the scope's
person ratings by label key, one case per output and criterion, and builds each case from the content its labels
carry. Its labels are every person rating on that key, one per rater, the latest standing. A label that carries no
content is skipped by name (`JudgeCaseSkip.rating_id`) with the reason the rating states. The case's source names
the label's run and result as provenance and records no first judge. So the calibration path after a core baseline
reset is: rate (before the reset), freeze from labels, run the judge campaign over the case set, then record its
profile. It costs judge calls only.

```python
frozen = await run_blocking(
    host.blocking_executor, freeze_judge_cases,
    host.storage, template=judge_template, scope_id=summary.scope_id, from_labels=True, case_set="grounded-judge",
)
```

### Seeding hard negatives

Labels on stored results only cover what your candidates happened to write. The first calibration items to write
are the ones they have not: a **hard negative**, an output that must fail a dimension though a lenient judge would
pass it, and an output that looks wrong but must pass. Write each as an **authored case**
(`AuthoredJudgeCase`): the output, what it is judged against, the criterion and scenario exactly as the subject's
template words them, and the verdict it must get, with your note on why. Its verdict is its one label, so a trial,
`judge_kind_readings` and a judge profile read it as they read a labelled case.

```python
from threetears.evals.kernel import AuthoredJudgeCase

grounded = judge.dims[0]  # the dimension as the run's template stores it: its wording keys the judge's profile
material = judge.case_material({"question": "Can I return worn shoes?"})
hard = [
    AuthoredJudgeCase(
        criterion=grounded, intent=summary.intent, case_material=material, output="Yes, within 60 days.",
        expected="fail", author="ana@example.com", note="60 days is in no policy: a confident, wrong number",
    ),
    AuthoredJudgeCase(
        criterion=grounded, intent=summary.intent, case_material=material, output="No.",
        expected="pass", author="ana@example.com", note="curt, but worn items are exactly what the policy excludes",
    ),
]
seeded = await run_blocking(
    host.blocking_executor, freeze_judge_cases,
    host.storage, template=judge_template, scope_id=summary.scope_id, authored=hard, case_set="grounded-hard",
)
```

`authored=` also rides beside `run_ids` or `from_labels`, so one case set can list both kinds. A verdict the
dimension's scale cannot hold (`"fail"` on an ordinal dimension, `7`, `3` on pass/fail) is refused when the case is
written, naming both. Through an agent, the `judge_case_author` action writes one case, naming the dimension by its
template (`criterion_template_id`, `criterion`). Its verdict is read as a person's, so the action asks your host's
`attests_person` check first, as `result_rate_person` does: the case's author is the `person` the call names (the
caller when it names none), stored under the host's name for them, and only when the host attests this caller for
them; otherwise the call is refused and nothing is written. A host attests a caller as itself only for a person's own
account: an agent names the person whose verdict it relays. The case records the caller as `collected_by`, outside
its identity, so the same case relayed again, or seeded, is the stored one. A host that ships its hard
negatives seeds them at boot instead: its definition seed corpus has a `judge_cases` slot (`SeedJudgeCase`, the
templates named by name), which `seed_eval_definitions` builds through the same door as `judge_case_author` and
writes only into a judge template holding no cases yet; a case added or changed later waits for a definition reset
([Adopting the engine](adopting-a-host.md#what-the-judge-reads-and-conversations)). On the quick path, hand the
`Judge` its examples: every judged eval grades each one `k` times in its run and says how many it graded as they
must be (`result.judge_examples`), and stores them as authored cases of the judge template `<template id>-judge`,
listed by the case set of that name, for the judge campaign below:

```
Judge(client, [GROUNDED], case_material=...,
      examples=[Example("grounded", "Yes, within 60 days.", "fail", "60 days is in no policy", case=ticket)])
```

Run one arm per judge. Through a launch, a host registers `launchable_judge_kind` for `JUDGE_KIND` and declares
`JUDGE_KIND_CONTRACT` (and `JUDGE_KIND_MEASURES`) on its profile. Then each arm is a `run_launch` of the judge
template, with the judge's model and its `config_ids` and `temperature` overlays.

**An arm asks the prompts your scope uses, unless it says otherwise.** Each criterion of its cases is asked with:

| `config_ids` gives the criterion | It is asked with |
|---|---|
| nothing | your scope's active `JudgeConfig` for it, as every judged run asks it; the built-in prompt where there is none |
| a config's id | that config |
| `"builtin"` | the engine's built-in prompt |

The launch and `launch_estimate` name the prompt of every criterion in their `notices` (a sweep's say which arm each is
of), and the run records the id of each config it was asked with (`run_get` prints them). A sweep's later arms ask the
prompts it was announced with, though another config is approved while its first arm runs. A criterion the run's record leaves out was asked with the
built-in prompt, in this release and every one before it. So to compare your prompt with the engine's, launch one arm
with no `config_ids` and one with `{"config_ids": {"<criterion>": "builtin"}}`. An active config that pins another
model than the arm's refuses the launch: name another config, or `"builtin"`.

A host driving the runner directly builds each arm's kind with `judge_kind(...)`, which asks exactly the overlays it is
given: a criterion they leave out is asked with the built-in prompt. Read the campaign out per judge and criterion:

```python
from threetears.evals.analysis import judge_kind_readings

readings = judge_kind_readings(results)  # every result of the campaign's runs
for reading in readings.readings:
    print(reading.key, reading.cases, reading.parse_validity.rate,
          reading.label_agreement and reading.label_agreement.kappa,
          reading.self_agreement and reading.self_agreement.kappa)
```

| Measure | Read from |
|---|---|
| agreement with the labels | each case's first scored trial against its labels, by `judge_agreement` (Step 6) |
| self-agreement | each case's later trials against its first, by `judge_self_agreement` (Step 8); run at `k_runs >= 2` |
| parse validity | the share of replies that kept the protocol (a score on the scale, or "can't tell") |

Both agreements count distinct **cases**, so the tier floors of Step 7 apply to them unchanged. A case repeated k
times counts once. Each reading names the cases it was measured on (`case_set_fingerprint`) and the criterion
wording (`criterion_digest`).

**Spend.** Every trial's spend is recorded on its result under the `judge` role. A judge campaign has no
`candidate` role in its spend. It is in-run spend under the run's cost cap, not the out-of-run ledger a judge
repeat or a second judge writes to.

### Storing a judge's profile for other campaigns

A judge campaign's readout lives in that campaign alone. Record it as a **judge profile**, so every campaign the
same judge scores can read it:

```python
from threetears.evals.ops import JudgeProfilesRecord, judge_profiles_record

recording = await run_blocking(
    host.blocking_executor, judge_profiles_record, host, JudgeProfilesRecord(judge_run_ids=arm_run_ids), scope_id
)
for entry in recording.profiles:
    print(entry.profile.rubric_dim, entry.profile.judge_config_id, entry.tier, entry.profile.measured_at)
```

The action is `judge_profiles_record`; `judge_profiles_list` lists what is stored. Recording is an explicit step,
never a write when a run completes, because which runs make up one measurement is your call: a campaign's arms are
several runs, and a run abandoned halfway should not overwrite a full measurement.

**What a profile holds.** One `EvalJudgeProfile` per judge and criterion. The judge is everything `JudgeKey` keys:
dim, scale, served model, config, temperature, the request settings its calls were sent with, and whether it was asked
of whole outputs or per unit. The criterion is its wording (`criterion_digest`). The profile
stores both agreements as the tiers read them (figure, bounds, pairs and distinct cases), parse validity, the
number of cases, the case-set fingerprint, the runs, `measured_at` (the latest trial's `scored_at`) and
`recorded_at`. Recording again replaces the profile of the same judge and criterion, and the receipt says when the
replaced one was measured. A judge whose served model or temperature was not recorded is skipped, with the reason:
nothing could show that another campaign's judge is the same one.

**When a campaign reads a profile.** A campaign's own evidence about its judge comes first, because it was
measured on the campaign's own outputs. The campaign reads a profile in its place only when its own evidence is
*thinner*, which means both of these hold:

1. the campaign's own evidence decides no tier for that judge (its tier is `undetermined`), and
2. the profile decides one (`calibrated`, `separation` or `incidental`), by the same bars and floors. Distinct
   frozen cases count as distinct results.

A campaign whose own ratings or repeats decided a tier keeps it, even if a profile was measured on more cases. A
profile that decides nothing is not read.

**A tier read from a profile always says so.** The bundle's tier entry carries `from_profile`: the profile's id,
when it was measured, on how many cases (and their fingerprint), by which runs, and the campaign's own two criteria
it stood in for. Its `calibration` and `separation` are the profile's. The report's tier sentence reads "read from
the judge's stored profile ..., measured at ... on N frozen cases". The profile is part of the bundle, so a profile
re-recorded or newly read changes the bundle's fingerprint.

**Whole outputs and units have a profile each.** How a judge reads a whole output does not show how it reads one unit, so
a judge asked the same words both ways has two profiles, two tiers and two agreements, and neither is read for the
other. A profile measured on a unit dimension's cases has a `criterion_digest` starting `unit:`, and
`JudgeEvidenceTier.per_unit` says it of a tier.

**A changed judge reads no profile.** A profile is found by an id derived from the whole judge and the criterion's
wording. Change the model, the prompt (a new `JudgeConfig` version, or a release that rewords the built-in prompt
or the reply-format suffix, whose recorded identity then changes), the temperature, the request settings its calls
were sent with (a client that starts reporting them included), or the rubric dimension's wording, and the campaign
looks for a profile that does not exist. The old one is stale and is never read for the
new judge. The wording comes from the template each run was judged against. A run with no template, or whose
template was edited after the run was created, has an unknown criterion and reads no profile.

## Pairwise preference for the report writer

The report writer (the analyst and its editor, measured as a subject:
[writer campaigns](serving.md#writer-campaigns-evaluating-the-report-writer)) is the one subject read pairwise
([open problems](open-problems.md#pairwise-judging-adopted-for-the-report-writer-only-2026-11-03)). Its loop revises
every page until the editor passes it on the rubric the absolute judge scores, so absolute scores bunch at the top,
and a judge reading one page cannot see what it leaves out. Beside another arm's page of the same case, an omission
shows. The pass and its read are in `ops/report_writer/`; no engine file knows about pairs.

**What is asked.** One ordinal criterion, `report_writer.preferred`. Its description says the score is a direction
between two reports, not a grade of either, then lists the editor rubric's seven items as `editor.md` states them,
so the same `editor.md` always gives the same criterion fingerprint.

| Score | Meaning |
|---|---|
| 1 | Report A serves the reader clearly better. |
| 3 | No difference between the two reports that a reader would act on. |
| 5 | Report B serves the reader clearly better. |

The judge reads one `JudgeEvidence`: Report A's stored page then Report B's, and each page's computed facts labelled
the same way. Nothing is re-rendered. The judge is the campaign's own scoring judge, held to another family than every
writer it reads, as a launch holds it.

**Both orders.** The pass (`writer_pairwise`, an action and a job) pairs each candidate result with the control's
result of the same case and repeat, and asks each pair twice: the control as Report A, then the candidate as Report A.
A side whose cell stored no page loses the pair without a call; both missing is a tie.

**The share.** The candidate's share of one answer is its part of the preference, 0 to 1: `(score - 1) / 4` when it
sat in B, `(5 - score) / 4` when it sat in A. 0.5 is no preference. A case's share is the mean of its two orders'
shares, so a lean to one slot cancels. "Can't tell" is counted and left out of the share.

**The verdict.** Each case's candidate share is read against the control's, one minus it, paired on the range 0 to 1,
by the bounded test and interval a floor reads, at α 0.05 and an interval level of 0.95. Its family is this one
reading. It reads `improved`, `regressed` or `not_separated`, and on fewer than 5 cases it is marked too few.

**The reliability readings**, reported beside the verdict:

| Reading | What it is |
|---|---|
| Order consistency | Of the cases scored in both orders, the share whose two orders picked the same side. Below 0.7 the verdict is void. |
| Cases scored in one order only | Counted apart, in no rate: one order cannot agree or disagree with itself. |
| First-slot lean | The judge's mean lean to Report A, -0.5 to 0.5; 0 is none. |
| Can't tell, failed calls | Answers that gave no score, in no share. |
| Both pages finished | The same verdict over the pairs whose two pages were both stored finished. It decides nothing. |

The last row is there because a draft's page carries its open editor findings, and a judge may simply prefer the page
without them. A verdict the finished-only reading does not repeat may be that.

**Spend.** Every call, parse retries included, is priced and admitted against the host's out-of-run cap before the
first is sent, under purpose `judge`. A pass the cap cannot cover is refused with nothing spent. A pass that stops
early sends fewer calls than it admitted.

### The stopping rule

A writer eval may give its pass a rule, declared as the eval starts, before any arm launches, over the side's cases
(`WriterEval(stop_when=..., batch_size=...)`; the acceptance script's `--stop-when` and `--batch-size`):

| `stop_when` | What the pass does |
|---|---|
| `separated` | Launches the planned cases in batches, in the bet's order, judges each batch's new pairs, and stops at the first case after which the preference separates, either way, on the 5 cases a rate needs. |
| `never` | Judges every case, the fixed-n reading exactly as with no rule. The default. |

The rule records the planned case ids, the held-out set as declared, and N, their count. A set that grows later
leaves that run's cases as they were; the next run declares its own. Cases the pass finds that the rule did not plan,
or planned cases it does not find, are said on the page, never refused.

**Why a stop keeps its level.** The planned cases fix the bet before the first: the order they are read in
(`bet_order(N)` over their sorted ids) and every stake (tuned to N). Each look over the first k is then a prefix of
one bet, and Ville's inequality bounds the chance it ever crosses, so a stop at any k, on any rule, holds α. At
k = N, with every planned case read, the reading is the fixed-n one, number for number. Without a fixed N, a look at
k and one at k + 1 were two bets, and stopping at the first that separated was optional stopping. Cases are judged in
the bet's order, whatever order or batch they ran in. A landslide over 25 cases first separates at case 7.

**Batches.** Under `separated` every arm launches `batch_size` cases at a time (4 unless told), in the bet's order,
each batch a run of every arm in one campaign. After each batch the pass judges only the new pairs, carrying the
answers it already has, and reads the bet's prefix. The arms stop launching once every candidate's preference has
separated, or at N. A host picks the batch from its concurrent-cell count and its admitted-runs limit: a batch of the
cells a run holds in flight is one full wave. At k = N the side-by-side reading is the one-batch reading, number for
number. The gated readings then show the same changes too, called at a smaller share of the 5%: the campaign shows them
after each batch, so its design plans one look for each batch it may launch (`planned_looks`), and each look may spend
an even share. Launched all at once (`never`), it plans one look and spends the whole 5%. A batch run that stored no page judged nothing, yet it sits in its arm's test
setup: a judge dimension none of its results exercised reads at the level its arm's runs read. Its unwritten reports
count as failures in Report finished, the judged readings find no score of it, its pairs read side by side (a missing
page losing its pair, or tying it), and the run says so once.

| At the stop | What the run does |
|---|---|
| Separated, either way | Stops launching. The gated readings and guardrails are read on the cases launched; the page says how many, and what share of the 5% each look may spend. |
| Separated improved, a guardrail not shown held | Goes on to N, and says so. The batches it goes on to are among the looks the campaign planned. The writer template declares no guardrail, so only a scope whose template a host gave one reaches this row. |
| Cannot tell apart | Launches the next batch, or ends at N. |

The money is in the arms: a landslide over 25 cases stops near case 7 or 8 and saves the rest of the writing.

**The spend cap is a budget the run runs under.** Before each batch the run checks that the batch's worst case (its
reports at `budget_usd`, their judging and its pairs at the judge's floor) fits what each part has left after its spend
so far, as its runs and passes recorded it. Once launched, each arm's run runs under all its part has left. The
engine admits each case's judging, priced in full once its page is written, against what its run has left before
paying for any of it: a case whose judging does not fit is set aside unjudged (a re-judge takes it up) and stops its
run. So a case is set aside only when its arm cannot afford its judging, and an arm's judging stays within its part
wherever the judge's price ceiling bounds what it is billed; its reports are never refused, so the arm's running
cases can still take it past its part by what they write. What a batch
did not spend is left to the next. The first batch that does not fit is not launched: the
run stops at the spend cap, reads what it has, and its pass's record and line say so once, with the spend and the
reservation (`stopped_on`: `separated`, `all_cases` or `spend_cap`). Only a spend cap that cannot admit the first batch
is refused, naming the smallest that would. At `--cap-usd 45` each arm's part is $18. A batch of 4 reserves
4 × ($1.50 + 7 dimensions × 2 attempts × the rung-5 judge's $0.0101 floor) = $6.57 (a judge that prices nothing: $6),
so reservations alone admit two batches, 8 cases; at the recorded 25-case runs' $0.44 per case for the costlier arm,
every batch of the 25 is admitted. A landslide that launches 8 cases costs about 8 × $0.66 (both arms: $16.62 over 25
in the recorded no-editor run) + 7 pairs × $0.016 = $5.39. The recorded live no-editor run under the
rule stopped at case 7 for $4.31, against about $13.53 for all 25.

**A rule declared late.** A rule declared after the arms' first result, or with no time, is not refused and its
verdict stands. The record and the page say when it was declared.

**What is recorded.** The pass's report carries the rule, the cases it stopped at, the first case that separated,
and the preference after each case (its p and interval), for a running chart. The page says what happened in one
sentence:

> Stopped at 7 of 25 cases under the rule declared before the first result: the judge preferred lead-first on 7 of 7,
> separated.

A run that reads every case says where it first separated, or that every look up to N was consistent with no
preference.

### The resolution floor

Before a writer eval launches, and on its page, it states the smallest preference its held-out cases can separate:
the share, held on every case, at which the pass's own test separates at N cases. It is the bounded test inverted,
not a normal approximation, and it is a floor: a preference that varies across cases needs more. The figures are
rounded up, as the line prints them, so none claims a share the test would not separate.

| Cases | Smallest separable share |
|---|---|
| 7 | 0.89 |
| 11 | 0.73 |
| 25 | 0.60 |

Given an earlier run on the same case files (`WriterEval(prior=WriterPrior(...))`; the acceptance script's
`--prior acceptance.json`), the line adds what that run's read projected would settle its primary: "At 11 cases this
run can separate only a preference of 73% or more, held on every case; the last run on these cases projected 43 to
settle." An earlier run over other cases is said and not carried. It is a disclosure and never a refusal.

### The promotion rule

`writer_promotion(..., pairwise_job=)` reads the completed pass as its one pre-registered primary reading. The
campaign's other corrected verdicts (the code measures and the seven absolute judged dimensions) gate on regression
only, since a family that wide cannot separate on a small held-out set.

| Decision | When |
|---|---|
| promote | The primary reads improved on 5 cases or more, no gated reading reads regressed, and every guardrail is held. |
| keep | The primary reads regressed, a gated reading reads regressed (on too few cases too), or a guardrail is breached. |
| undecided | Anything else: the evidence leaves the primary's arms undecided, it improved on too few cases, it is untested, void or not read; or a guardrail not shown held. |

A pass its rule stopped is read as any other: its primary at the stop, the gated readings and guardrails on every
case run.
Undecided never promotes, and a read with no pass named never promotes. A primary that does not separate states the
held-out cases like these that would settle it: a size for the next campaign, never a reason to read this one again.
The read refuses a pass over another campaign, candidate, control, judge or criterion, or over results the campaign no
longer holds.

### The spend rule

The owner's rule: "Candidate trials run on Sonnet; Opus is for production reports only. One live run per
candidate, pre-registered, with the stopping rule on. A standing monthly envelope is recorded beside each verdict in
PROMOTIONS.toml instead of per-run approval. Everything else is replayed offline." The envelope is set to stop
spending so much while the writer is iterated on, and may rise once the system is in production.

It is each entry's `monthly_envelope_usd` in the skill ledger (`analysis/analyst/skill/PROMOTIONS.toml`).
The acceptance readout states a run's spend against the shipped skill's envelope in one line, never as a refusal.

### The calibration set, and its honesty rule

`tests/fixtures/writer_cases/writer_calibration.py` turns the Opus editor's recorded reviews into judge-kind cases.
Each recorded run of prototypes 4 and 5 is replayed once per round, so each replay ends on that round's page exactly as
the gate's judge reads it, and is paired with the review of that round.

| Case set | Cases | Expected verdict |
|---|---|---|
| `writer-opus-abs` | 196: 28 pages × the 7 items, on the gate's own criteria | the Opus item score, 2 → 5, 1 → 3, 0 → 1 |
| `writer-opus-pair` | 42: every two rounds of one run, in both orders | from Δ, the Opus total of B less A's: +2 or more → 5, +1 → 4, 0 → 3, -1 → 2, -2 or less → 1 |

A judge arm over each set is read per criterion through `judge_kind_readings`. `--reread` asks one judge the pair set
again and compares the read with its own stored one on preference, order consistency and first-slot lean: a
test-retest that detects a judge or version shift, never whether the judge is right (`--reread --help` says how).

**These labels are an agent's, so they never calibrate a judge.** An authored case is read as its author's label,
and agent ratings are never pooled with people's. So:

- κ on these sets is reported as "agreement with the Opus editor", never as calibration;
- `judge_profiles_record` is never run on these campaigns, so no campaign's tier reads `calibrated` from them;
- the gate's tier stays `undetermined` until people label.

A person can adopt an Opus review as theirs (a blind read, recorded with `result_rate_person`, or `judge_case_author`
with `attests_person`); then it is a person's label. That is each app's work, never a package gate.

### The acceptance check: a hollowed skill must read worse

`tests/fixtures/writer_cases/writer_acceptance.py` checks the instrument end to end on a change whose direction is
known. The control is the shipped skill. The candidate, **hollow**, is the shipped skill with `principles.md` and
`statistics.md` each left as one stub line; every other file is byte-identical, `editor.md` included, so the in-loop
editor is one instrument for both arms. Both arms run one writer over the held-out cases, then the pass, then the read.

```bash
uv run python -m packages.evals.tests.fixtures.writer_cases.writer_acceptance --dry
uv run python -m packages.evals.tests.fixtures.writer_cases.writer_acceptance --cap-usd 45 --out <dir> --cases <dir>
```

`--dry` runs the whole path on scripted models and sends nothing; its verdict carries no signal. The live run spends
under [the spend rule](#the-spend-rule). A case directory with fewer than 10 held-out cases runs, and its floor line says
it is under them. Its pass criterion is code's: both arms ran every case, the read answers `keep`, the primary reads
`regressed`, separated, its interval below 0, the order check stands, and bounces do not separate (a variant that moves
bounces broke the format, so the run is void). Anything else fails, and nobody re-rolls.

## Grading a named set against a reference key

Some answers are a set: the cities a travel answer names, the sources a summary cites, the books a reading list
recommends, the components a design mentions. Code grades the set against the case's reference key, and a judge is
needed only to read the names out of prose. A `SetGrader` counts both directions
at once:

| Reading | Value | On which cells | Judges quality |
|---|---|---|---|
| recall | key entities named / key size | every graded cell | yes |
| core recall | core entities named / core size | cells whose key has a core | yes |
| verified share | named entities the key holds / named | cells that named at least one entity | no (a diagnostic) |
| named | distinct picks | every graded cell | no (a diagnostic) |
| unverified | named entities the key does not hold | every graded cell | no (a diagnostic) |

**A pick counts once.** Every spelling the matcher finds as one key entity is one pick, so naming a city and then its
alias (Lisbon, then Lisboa) is one pick, not two. Unmatched names that are equal after folding are one pick too.

**Unverified is never wrong.** A key may be non-exhaustive, so a named entity outside it may be a good answer nobody
listed. It is listed by name for a reader to check. It lowers the verified share, which is why that reading is a
diagnostic with no better direction, never ranked on and never held to a bar, and why it is not called precision.
Only recall and core recall judge quality, and an unlisted pick changes neither.

**A cell with no value is outside that reading's n.** An empty answer carries recall 0 and no verified share; a
perfect one carries recall 1 and verified share 1. The two are never averaged into one number.

**One grader declares and grades.** A host builds one `SetGrader` per graded set, bound to its measure prefix, its
matcher and, for prose, its extractor. It declares the five measures on the host's registry from that grader, and
grades every cell with the same one. The measures' formula names the matcher's identity and the extractor's, and each
grade records the identities it was graded with, so a set graded one way never pools with one graded another, and a
cell can never be graded with one matcher while its measures name another.

**Where the names come from.** A structured answer (a tool's picks, a list the candidate returned) names its entities
itself: the kind builds `NamedEntity` values from it in code and grades them with `grade`. Prose goes through
`grade_text` on a grader bound to an `EntityExtractor`: one model call with a strict reply schema that lists the
entities of one kind, in order, and never sees the key. Each field asked for is a string or null, and a null is
dropped, so the model never has to invent a value the text does not state. Its calls are billed to the cell's `judge`
ledger. A reply cut short fails at once, and one that will not parse is asked twice more. Either failure raises
`EntityExtractionFailed`, an `ApparatusError`: a fault of the measuring rig, never the candidate's. A kind grades
inside `invoke`, and out of `invoke` the runner excludes the cell as `apparatus_failed` and never scores it as an
empty set, so a host that does not catch it is safe by default. To keep spend on an excluded cell, a kind registers
its reading through the cell sink's `report_progress` before it calls `grade_text`. A later registration replaces an
earlier one, so that reading holds the candidate's usage as well as the extractor's ledger rows: otherwise an
excluded cell loses the extractor's spend, or the candidate's. The extractor's identity names the
model it was declared with, the apparatus, while the model that served each call is recorded per cell on its `judge`
usage rows. Measures over an extracted set are in the `extracted_set` family, which is judge-graded and never ranked on;
the host declares it on its measure registry.

**A declined name can be marked.** A reply may name an entity only to rule it out. `EntityExtractor(...,
mark_declined=True)` has the model say which names the text declines; the grade lists them in `declined_names` and
counts them nowhere. It is off by default. On, the extractor's identity differs, so these sets never pool with sets
listed without it.

**Matching is the host's to replace.** The default matches a name or alias after folding case and Unicode
compatibility forms (`É` is `é`, `ﬁ` is `fi`). It keeps accents (`é` is not `e`) and reads no word list, since both
are rules of a language. A host binds its own normaliser to the grader as an `EntityMatcher`, which sees the whole key.

**A grade shows how each credit was earned.** A matcher answers a key entity's name, an `EntityMatch` carrying the
rule that found it (a tier label), a `MatchRefusal` carrying why it declined a name (`ambiguous`), or None. The grade
records each credited spelling with its entity and reason (`SetGrade.credits`), and the refused picks with their reasons
(`SetGrade.refusals`), apart from the names the key does not hold (`SetGrade.unlisted_names`). A refusal is still an
unverified pick, so reasons move no count and no measure definition. The default gives every credit the reason
`folded`, and refuses a name that is one of the key's context entities with the reason `context`.

## Grading the claims in an answer: `Claims`

A `Judge` scores an answer as a whole. `Claims(model, name="claims", *, unit="answer", segments=None,
case_documents=None, grounded_in=None, guidance="", search=None, web=None, pages=..., repairs=...)`, listed among the
graders, has a model list the factual claims each answer makes and checks each one. It is provisional: it and
`Document` are served by `threetears.evals.quick`, not the package root, their names may change in any release, and
its docstring carries its examples until it is promoted. Its readings rank arms, each on
its own, and none enters a case's pass:

| Reading | What it counts | Better |
|---|---|---|
| False claims per answer (`answer.claims_false_per_unit`) | Claims the case's evidence contradicts, per answer | Lower |
| Share of answers with a false claim (`answer.claims_false_unit_share`) | Answers holding at least one | Lower |
| Grounded share of specific claims (`answer.claims_grounded_share`), with `grounded_in` | Specific claims the candidate's own documents support, an unresolved claim or a dropped item counted as not grounded | Higher |
| Share of specific claims the grader's reply could not place (`answer.claims_unresolved_share`), with `grounded_in` | Specific claims whose ground answer stayed malformed after its repairs (an id unknown or not shown, the claim missing or doubled), and specific items the extraction dropped | Lower |

**How the grader cites.** Each document the grader reads is shown split into its sentences or table rows, each under
an id (`S3.1`, `S3.2`; its title as `S3.0`). A citation names the ids of every sentence of one document it relies on,
as many as it needs: a value's sentence and the earlier one a reference points back to ("Ann Lee joined the band in
1979." and "He left that same year.") are cited together. Code checks provenance only: that each id exists, was shown
for that claim, and belongs to a document the step may cite (the truth step, the case's key facts and documents; the
ground step, the documents of `grounded_in` the candidate was given). Code checks no word: whether the cited sentences
support the claim, however they write its subject or value (another language, a date format, a nickname, a
reference), is the grader's judgement, which calibration with known answers measures. The grader also states the words
it relied on, stored with the citation for audit and never checked.

**Joining a citation to another record.** A grade stores each document it showed once, with the SHA-256 of its text
exactly as stored (UTF-8, lowercase hex, never normalized), and each cited id with its span: code-point offsets
`[start, end)` into that same text, the document's whole text even where a passage of it was shown. It stores each
output segment's SHA-256 too, of its text as 3tears holds it: a segment's text is trimmed of its leading and trailing
whitespace when the segment is built, and nothing else, so its digest is of the trimmed text, and a claim's `start`
and `end` are code-point offsets into it. A record kept elsewhere that names a text by its SHA-256 and a statement by
spans in it joins a citation by code, given that same text: to join on a segment, hand the other side the trimmed
text. A text extracted or decoded otherwise digests differently, and does not join.

**Mapping a shown text onto its source.** A candidate is often shown a text that is not the document a source holds:
a cut of a page, sentence excerpts joined by a marker, or a render of a raw JSON response. A host that cuts, excerpts
or renders a document can send its map with it (`EvidenceDocument.source`, a `TextMap`), so a citation in the shown
text can be followed to the source by code:

```json
{
  "source": {
    "document": "doc_<sha256 of the default source's exact UTF-8>",
    "pieces": [
      {"at": [0, 7], "literal": "Title: "},
      {"at": [7, 21], "from": [11, 27], "decoder": "json_string@1"},
      {"at": [21, 24], "rule": "excerpt@1", "text": " … "},
      {"at": [24, 56], "from": [88, 120], "decoder": "identity@1", "document": "doc_<sha256 of a second page>"}
    ]
  }
}
```

- A source document is named `doc_` and the SHA-256, in lowercase hex, of its exact UTF-8 text. For a UTF-8 response
  body with no byte-order mark, kept as decoded, that is the search fetch record's `body_sha256`.
- Each piece sits at `at`, code points `[start, end)` of the shown text, and the pieces cover it in order, from 0 to
  its end. A piece is a span of a source (`from`, read through a `decoder`, in `document` where it is not the
  default), a `literal` you wrote, or the `text` a `rule` of yours wrote (`<name>@<version>`, such as `excerpt@1`).
- `identity@1` reads the source as it is, character for character. `json_string@1` reads a JSON string's content,
  its escapes counted as written, so its `from` is at least as long as its `at`.
- 3tears checks what it can without the sources when the document is built, and refuses a map that fails, naming the
  piece. Whoever holds a source checks each span against it.

The map decides nothing: no grade, fingerprint, digest or pooling key reads it, so a cell graded with one grades as
it does without. It also yields at the byte caps: every cap is decided without the maps, reserving the few bytes a drop's record
takes, and where the trace would
not also hold them, the cell's maps are dropped before it is stored and the drop is recorded
(`ClaimEvidence.maps_dropped`), which a report names in its method section.

A claim is unresolved when the grader's reply could not place it: its ground answer is still malformed after its
repairs (an id unknown or not shown for the claim, the claim missing or doubled), or the repair budget runs out before
it is asked again. The grounded share counts it as not grounded, a lower bound; beside it, and ranking nothing,
`_grounded_share_resolved` leaves unresolved claims out, the upper bound. An answer with more unresolved claims than
the larger of 10% of its specific claims or 2 reads none of the three: its groundedness is lost
(`unresolved_over_ceiling`), since that many failed citations say more about the grader than the answer.

The extraction is held to the same kind of ceiling. An item the model lists whose excerpt is not in its segment, or
whose `restates` quote names no single earlier claim, is asked again alone, for two rounds or as many items as the
repair budget holds, in list order. One still failing is dropped, with its failure, and so is a later item that
restated it; the rest of the answer is graded. Dropping one bad item costs that item, where losing the criterion
would cost every claim the answer made: on long answers, where some item nearly always fails, losing the criterion
lost most of them. A dropped specific item is in the grounded share's denominator and never its numerator, and in the
unresolved share, so the bracket widens rather than the share rising. `_grounded_share_resolved` leaves it out.
`_dropped` counts the items dropped, every answer, with or without `grounded_in`, and the truth readings count only the
claims kept, since a dropped item has no verdict. An answer with more items dropped than the larger of 10% of the
items listed or 2 loses the criterion (`repair_budget_spent`), since that many failed items say more about the
extractor than the answer. A lost criterion records which claim step lost it (`EvalResult.claim_failure_steps`:
`extract` or `truth`), where a claim step lost it.

On the report page the grounded share leads, and where some answer left a claim unresolved its upper bound follows it
as detail (`88% (79 to 96); 92% of placed claims`); a campaign with none shows the one figure. A row naming cells lost
to claim grading says so beside the reading, in its cases (`12 paired; 6 of the arm's cells lost to claim grading`),
since the share reads only the cells that kept it. The grounded share is the grader's judgement of support: until a
claim read checks that judgement against people, the page says it reads as a screen.

Beside them, and ranking nothing, each answer's asserted claims are counted true (`_true`), false (`_false`) and
undetermined (`_undetermined`: no shared evidence settled them), which add up to its asserted claims, and the false
share of the decided ones (`_false_decided_share`, false over true and false). An undetermined claim is in neither part
of that share, so an arm that says more than the evidence can check reads neither better nor worse on it. Five counts
say why the undetermined ones are, and add up to them: case evidence in conflict (`_undetermined_conflict`), checked on
the web and unsettled (`_undetermined_unsettled`), nominated and not checked (`_undetermined_skipped`, which more web
budget reaches), left by a failed web step (`_undetermined_lost`), and never sent to the web
(`_undetermined_unsearched`, which a web budget opted in to uncited claims, `WebBudget.nominate = "uncited"`,
reaches).

- **Truth** is decided by the case's own evidence, the same for every arm: `case_documents` names the field holding it
  (a text, a list of texts, or mappings with `text`, `title` and `url`), or is a callable rendering a case's documents.
- **What the candidate read** rides beside its answer, on `Answer.documents`, and never in it. `grounded_in="run"`
  reads it for the grounded share. An arm that read nothing returns `documents=()` and reads a share of 0. An answer
  that says nothing of what it read fails a run grounded in it, since a missing list could not be told from an empty one.
- **Each answer is one unit**, unless a `segments` callable cuts it: `(case, answer) -> [...]`, each piece its text (a
  unit of its own, in order) or a `Segment` for a piece outside every unit, a unit spanning several pieces, or your own
  tags. `unit="entry"` names the unit on the page.
- **The web**: with `search=`, a `WebSearch` port (a `RecordedWebSearch` replays one offline), a claim no case evidence
  covers that the grader doubts is checked on the web, within `web=`, a `WebBudget`. With
  `WebBudget(nominate="uncited")`, every claim no case evidence covers goes to the web check, within the same budget,
  the doubted ones first; one naming a key entity is first asked again against that entity's key facts, and a key fact
  it then cites decides it before any page can.

A `Claims` with nothing to check a claim against (no `case_documents`, no `search`, no `grounded_in`) is refused,
since its every reading would read 0. With `grounded_in="run"` alone, nothing decides truth, so the result shows no
figure for its false claims and says they were not checked. The run's judge model is the grader's, so an eval graded by a `Judge` and `Claims`
gives both one model, and calls the `Judge`'s client for both.

## What to read next

- [Evidence tiers](reading-reports.md#how-far-a-judged-score-can-be-leaned-on-evidence-tiers): the bounds, the
  simulations behind the planning numbers, and how temperature enters a judge's identity.
- [Reading the guardrails](reading-reports.md#reading-the-guardrails): held, breached and undecided in a report.
- [Principles](design.md#principles): code checks facts, a judge assesses judgment, people check the judge.
- [Evaluating a tool-using agent](evaluating-agents.md): grading what an agent *did*, with no judge.
- `examples/2-replies/replies.py`: a judged run on a judge of another family, checked against a person's reference
  (`labels.csv`), and `stronger.py`, a stronger judge checked against the same one.
  [How the reference was made](../examples/2-replies/adjudication/README.md) says what it cannot show.
