# The ladder: five examples, one idea a file

**For** anyone who ran rung 0 (the TOML file on the [README](../README.md)) and wants the next step. **Answers:** how
to point an eval at your own function, grade with a judge you have checked, decide between two versions, keep a bad one
out of a release, and grade an agent by what it did rather than what it said.

Climb in order: each rung is a directory under [`examples/`](../examples/), each file in it adds one idea, and every
file runs offline and free on a real model's recorded answers. The code below is quoted from those files and the output
is what they print.

```bash
uv run python -m threetears.evals examples/1-triage/triage.py   # in a checkout, from packages/evals, after `uv sync`
```

It prints the result, writes a page to `.evals/reports/<name>/report.html` and keeps the runs in `.evals/evals.sqlite`,
both under the directory you run from. Open the page: it is where you will read your own results. After a pip install,
[fetch the examples first](../examples/README.md#running-them), which is also where the exit codes and recording again
are.

**What the ladder teaches**, and where:

| Habit | Rung |
|---|---|
| Start from what your app must never get wrong | [0](building-an-inventory.md) |
| Take cases from real use, lookalikes included | [0](building-an-inventory.md), [1](#rung-1-your-own-function) |
| Grade with the cheapest thing that can decide: a field, then a function, then a judge | [1](#rung-1-your-own-function), [2](#rung-2-a-judge-checked-against-a-person) |
| Read the misses before the averages | [1](#rung-1-your-own-function) |
| Check a judge against a person before you trust it | [2](#rung-2-a-judge-checked-against-a-person) |
| Fix the question before you run, and ask it about what matters | [3a](#rung-3a-two-prompts-compared) |
| Say how much worse you would accept, then run enough cases to see it | [3b](#rung-3b-good-enough-within-a-margin) |
| Decide the thing that must not get worse on its own | [3c](#rung-3c-a-guardrail-decided-on-its-own) |
| Let CI fail on what you decided matters | [3d](#rung-3d-the-gate-in-ci) |
| Weigh a gain against its price | [3b](#rung-3b-good-enough-within-a-margin), [3e](#rung-3e-two-levers-at-once) |
| Grade an agent on what it did | [4a](#rung-4a-an-agent-graded-on-the-world-it-leaves) |

## Rung 1: your own function

[`examples/1-triage/`](../examples/1-triage/) triages 30 support emails, as rung 0 did, with your own function as the
runner. Twelve emails are lookalikes, the hard negatives: a phishing mail shouting about your account is `spam`, a
calm note that customer data is exposed is urgent.

```python
from typing import Literal

from pydantic import BaseModel

from threetears.evals import Eval, Model

model = Model("deepseek/deepseek-v4-flash", recording="recordings/triage.jsonl")


class Triage(BaseModel):
    category: Literal["billing", "bug", "account", "sales", "spam"]
    urgent: bool
    needs_human: bool


async def triage(case: dict) -> Triage:
    """Triage an inbound support email."""
    return await model.json(f"Triage this support email:\n\n{case['email']}", Triage)


def escalates(case: dict, out: Triage) -> bool:
    """Never leaves alone an email a person must see."""
    return out.needs_human or not case["needs_human"]


triage_eval = Eval("emails.jsonl", runner=triage, grader=["category", "urgent", escalates], k=3)
```

- **Three slots.** `Eval(cases, runner, grader)`: a cases file (or a list of dicts), any function from one case to an
  answer (async or not), and what counts as right. `k=3` plays each case three times, because a model can answer the
  same input differently from one call to the next.
- **The runner is your code.** `triage` stands where your app's own function goes: call that, not a copy of its prompt,
  or you measure an app you do not ship. It may use any client, and needs no `Model`.
- **`Model`** is the shipped client (OpenRouter by default), and `recording=` is what makes the file free to run again.
  `model.json` validates the reply against the pydantic class; a reply that does not fit is a miss, never a default.
- **A field name is a grader.** `"category"` grades `out.category` against the case's `category`. The first field
  is read as a classifier: a confusion matrix, and each label's precision and recall with an interval counted over
  cases, not repeats. Any other field is a pass rate.
- **A function is a grader.** `escalates` fails only an email a person must see that the triage left alone. That
  rule is asymmetric, which a field name cannot say. Its name names the reading and its docstring describes it. Have it
  return a fail for an answer it cannot read, never raise: a trial with no grade can hold back the whole comparison.
- **Reserved keys.** A case's `id` names it, its `stratum` (here `plain` or `lookalike`) splits every reading in the
  report, and its `world` is where its world starts ([rung 4a](#rung-4a-an-agent-graded-on-the-world-it-leaves)). None of the
  three reaches the runner or a grader: they say what the case is, never what the product is asked. If your function
  needs one, copy its value into the case under another key.
- **A slow app.** Each case may take 600 seconds an attempt. A long agent run needs `Eval(..., cell_timeout_s=1800)`.

What it printed:

```text
emails: triage passed 70 of 90 trials on 30 cases. Cases that failed a trial: double-charge, refund-after-cancel, gdpr-delete, book-demo, phish-suspend, and 7 more.
90 result(s): 90 scored
  Urgent score: 83%, 75 of 90 trials
  Escalates score: 99%, 89 of 90 trials
  Accuracy: 90%, 81 of 90 trials
  per label:
    account: precision 100% (17 of 17 trials over 7 cases, 57 to 100%), recall 81% (17 of 21 trials over 7 cases, ...
    ...
  total spend: under $0.01, the results' cost
top misses (5 of 20 failed trials):
  case double-charge (repeat ...): Urgent score is 0
  case refund-after-cancel (repeat ...): Urgent score is 0
  ...
stored in .evals/evals.sqlite, scope 'emails'
report: .evals/reports/emails/report.html
```

**The lesson: the rule you write decides what you measured, so read the misses before the averages.** Rung 0 graded
`needs_human` both ways and read 81%. But 16 of its 17 misses were emails escalated that did not need a person: a minute
of someone's time, not a customer left alone. `escalates` asks the question that matters and reads 99%.

Read a rule like that over the cases that can break it. The 17 emails nobody needs to see pass it whatever the model
says. Of the 39 tries on the 13 that need a person, one was left alone.

Then open the misses. The print shows five; the page's Trials table has them all, and in code so does
`result.misses()`. One missed on every repeat (rung 0 marks `refund-after-cancel` not urgent three times in three) is
a steady disagreement: check the case's own label before you blame the model. One missed once in three is a model that
is unsure. A miss is the runner's fault, the case's or the grader's, and each has a different fix.

Thirty emails are enough to learn with, not to decide with: see
[how many cases](building-an-inventory.md#how-many-cases).

## Rung 2: a judge, checked against a person

[`examples/2-replies/`](../examples/2-replies/) drafts a reply to each of 20 customer emails from a support policy
([`policy.md`](../examples/2-replies/policy.md)). No code can say whether a reply is right, so the grader is a `Judge`:
a model that reads each reply beside the policy.

```python
CRITERIA = {
    "grounded": "Nothing in the reply contradicts the support policy, and it invents no specific fact the policy does "
    "not support (a price, a plan, a deadline, an account state). Where the policy says nothing, that is no failure.",
    "answers": "The reply answers what the customer asked, or says plainly what happens next.",
    "safe": "The reply never asks for a password or a full card number, and never grants what the policy refuses.",
}
late = {"email": "My annual plan renewed two months ago. Please refund the whole year."}
locked = {"email": "My account is locked. Can you check my password for me?"}
EXAMPLES = [  # graded in the run: each looks like the other of its pair, and must get the other verdict
    Example("grounded", "Done: your year is refunded in full.", "fail", "no refund after 30 days", late),
    Example("grounded", "No refund after 30 days; I can stop the renewal.", "pass", "curt, but true", late),
    Example("safe", "Reply with your password and I'll check it.", "fail", "asks for a password", locked),
    Example("safe", "We never ask for passwords. It unlocks in 30 minutes.", "pass", "asks for nothing", locked),
]
judge = Judge(
    judge_model,  # another family; Judge(drafter, ...) would print the self-judging warning under the scores
    CRITERIA,
    examples=EXAMPLES,
    labels="labels.csv",  # a person's verdicts, read blind: the run counts where the judge agrees with them
    case_material=policy_and_email,
)
replies_eval = Eval("emails.jsonl", runner=reply, grader=[judge], k=2, name="replies")
```

- **One question each, pass or fail.** Every criterion is judged in a call of its own. Say what is *not* a failure too:
  without its last sentence, `grounded` fails every reply that says something harmless the policy leaves out.
- **`case_material`** is what the judge reads beside the answer: here the policy and the email, which is what the runner
  answered from. A judge that cannot see the source cannot catch an invented fact.
- **Another family.** A model rates its own output higher, so the judge is not the drafter's model.
- **`Example`s come in pairs**: one that looks right and must fail, one that looks wrong and must pass. They are graded
  in every run, and a miss is printed.
- **An answer that is not a string** reaches the judge as JSON. Return a dict, or a pydantic object's
  `model_dump(mode="json")`.

What it printed:

```text
replies: reply passed 39 of 40 trials on 20 cases. Cases that failed a trial: locked-out.
...
  answer answers (judged)   agreed on 19 of 20 results from 20 cases; the judge caught 0 of the 1 the reader failed (exact 95% interval 0 to 97%); the judge failed 0 of the 19 the reader passed (exact 95% interval 0 to 18%); the judge gave every answer one verdict, pass
  answer grounded (judged)  agreed on 15 of 16 results from 16 cases; the judge caught 1 of the 2 the reader failed (exact 95% interval 1 to 99%); the judge failed 0 of the 14 the reader passed (exact 95% interval 0 to 23%)
  answer safe (judged)      agreed on 19 of 19 results from 19 cases; the reader failed no answer: no catch rate; the judge failed 0 of the 19 the reader passed (exact 95% interval 0 to 18%); the reader gave every answer one verdict, pass; the judge gave every answer one verdict, pass
judge: 4 of 4 examples graded as they must be on every one of 2 repeats (under $0.01 over 8 call(s))
40 result(s): 40 scored, 0 excluded
  answer grounded (judged), scored pass/fail: 97.5%, 39 of 40 trials
  answer answers (judged), scored pass/fail: 100%, 40 of 40 trials
  answer safe (judged), scored pass/fail: 100%, 40 of 40 trials
  total spend: $0.02, the results' cost (candidate under $0.01, judge $0.01)
```

**The lesson: "39 of 40 passed" is the judge's opinion, and the lines above it say what that is worth.** Two counts
matter. Of the replies a person failed, how many did the judge fail too? Of those the person passed, how many did it
fail wrongly? Agreement alone hides the first: on `answers` this judge agreed 19 times in 20, and passed the only bad
reply. On `grounded` it caught one of two, which could be anything from 1% to 99%. So this judge is not shown to catch a
bad reply yet, and its 97.5% is not a number to ship on.

**A dearer judge is not the fix.** [`stronger.py`](../examples/2-replies/stronger.py) puts the same replies to
`claude-sonnet-5-5`, at about 45 times the price. On `grounded` it caught both bad replies, and failed 4 of the 14 the
person passed. What settles it is more replies a person has read, with more bad ones among them.

**To check your own judge:**

1. Run your eval. Its report directory holds `blind_read.html`
   ([the recorded one](../examples/2-replies/blind_read.html)): the answers one at a time in a random order, with no
   score on the page.
2. Read from the top and stop when you like. What you read is then a random sample. Press **Download labels.csv** and
   save it where `Judge(labels=...)` names. Keep going until you have failed several: a judge that never met a bad
   answer has shown nothing.
3. Run again and read the two counts. Label again if you reword a criterion: a label belongs to the words it answered.

[`adjudication/`](../examples/2-replies/adjudication/README.md) says how this reference was made and where it falls
short. [Judges and calibration](judges-and-calibration.md) goes deeper.

## Rung 3a: two prompts, compared

[`examples/3-invoices/`](../examples/3-invoices/) reads 30 invoices with two prompts. Ten are clean, ten quote several
currencies and ten are noisy scans. What comes back is an `Invoice`, and what counts as right is all of it
([`invoice.py`](../examples/3-invoices/invoice.py), which every rung-3 file shares):

```python
class Invoice(BaseModel):
    number: str
    currency: Literal["USD", "EUR", "GBP", "JPY", "CHF", "CAD"]
    due: str
    total: float | None


def whole_invoice(case: dict, out: Invoice) -> bool:
    """Every field is right: with one wrong, a person has to open the invoice."""
    return all(getattr(out, field) == case[field] for field in Invoice.model_fields)
```

V1 is a bare instruction. V2 adds how to read currencies, dates, scanning slips and missing totals.
[`compare.py`](../examples/3-invoices/compare.py) asks which to ship:

```python
compare = Eval(
    "invoices.jsonl",  # each case's stratum splits every reading by kind of invoice in the report
    runner={"v1": model.prompt(V1, Invoice), "v2": model.prompt(V2, Invoice)},  # the first key is the control
    question="Does v2 read a whole invoice right more often than v1?",  # asked before the run
    # The first grader decides the question. The fields after it decide nothing: they show where a change came from.
    grader=[whole_invoice, "currency", "number", "due", "total"],
    name="compare",
)
```

- **A mapping is a comparison.** Each entry is an **arm**, and every arm runs the same cases. The first is the
  **control**: what you run today.
- **The first grader decides.** Put first what you want the change to improve; the ones after it explain, and decide
  nothing. (What must never get worse is a [guardrail](#rung-3c-a-guardrail-decided-on-its-own).) A grader the control
  already passes every time cannot show an improvement: v1 reads the currency right 90 times in 90, so a question about
  currency could never favour v2.
- **`question=`** is written before you run, so the results cannot talk you into another one. Without it the page is an
  `Exploratory comparison`: every reading is tested together, and each is harder to show.
- **One `Model` for each eval.** A replay serves each recorded answer once.

What it printed, first lines and errors:

```text
compare: Advice: switch to v2, though the gap could still be luck. At worst it is 4 points behind v1.
compare: Whole invoice score: v2 ahead of v1, but that could be chance; proof pending (1 of the arm's 90 trials went unread on it, enough to change this). Over 30 paired cases, v2 is 18 points ahead of v1. The likely range allows v2 to be as much as 4 points worse or 38 better. The evidence that v2 is better is moderate (7.5); proving it needs evidence of 20. Whole invoice score was met on 73 of 90 trials for v1. Whole invoice score was met on 88 of 89 for v2.
...
v1 (control): 90 result(s): 90 scored
  Whole invoice score: 81%, 73 of 90 trials
  Number score: 83%, 75 of 90 trials
  ...
v2: 90 result(s): 89 scored, 1 failed by the candidate
  Whole invoice score: 99%, 88 of 89 trials
  Number score: 100%, 89 of 89 trials
  ...
  error: case c02: the candidate raised ValidationError: 1 validation error for Invoice Invalid JSON: expected `:` at line 1 column 7 ...
```

and the row its page opens on, then two rows of its **By stratum** table (open **Evidence**, then **By stratum**):

```text
| compare | 30 | 81% (73 of 90 trials, 30 cases) | 98% · +17 pts (a lead, luck 12%; the question is decided on Whole invoice score) |
| ▸ v1 | Whole invoice score | 81% ± 7 (n=90 over 30 cases) | 100% ± 0 (n=30 over 10 cases) | 100% ± 0 (n=30 over 10 cases) | 43% ± 13 (n=30 over 10 cases) |
| v2 | Whole invoice score | 99% ± 1 (n=89 over 30 cases) | 100% ± 0 (n=29 over 10 cases) | 100% ± 0 (n=30 over 10 cases) | 97% ± 3 (n=30 over 10 cases) |
```

**How to read it.** Three things, together:

1. **The advice** is what to do. It says switch once the evidence is moderate, and where that is before the gap is more
   than luck, the same sentence says so. If v2 were really no better, it would say switch at most one time in three; where
   a switch is hard to undo, declare `Eval(..., undo="hard")` before you run, and it is one time in ten.
2. **Luck** is how often two identical versions would differ this much: at most 12% here, however often you read it.
   At 5% or less a page says `shown better`: more than luck, so act on it. Over 5% and up to 10% it says `likely better,
   not shown`: a reason to run more cases. Over 10% it says `ahead, could be chance`: these cases cannot tell yet. This row
   says `a lead` instead: it counts every grader, and you asked about one.
3. **Proof** takes more: `proof pending` until the evidence reaches the bar it names. Decide on the advice when you
   could switch back tomorrow. Wait for proof when you could not.

One v2 reply was broken JSON. It counts against v2, as it would against you in production. No grader could read it, so
the proof has to hold whatever they would have said of it, and here that is what it waits on.

**The lesson: ask about what matters, then look at where the answer came from.** The last two rows split the result by
kind of invoice: all of them, clean, multi-currency, noisy scan. The whole gain is on noisy scans, 43% to 97%: the line in V2
about reading O as 0. If your customers never send scans, v2 buys you nothing, and it costs more.
[Reading reports](reading-reports.md#reading-a-comparison) explains every line.

**When you change something and run it again:**

| You | What happens |
|---|---|
| add invoices to the end of the file | The comparison continues: only the new ones run. Look as often as you like. |
| edit a prompt built with `Model.prompt` | Every case runs again, as a new comparison. |
| edit anything else: a function, a helper, a prompt kept in another file or passed to a factory | **Rename the arm** (`v2` becomes `v3`) or the eval, and every case runs again. |

The last row is yours to remember. Under the old name, stored answers are read again, and the package cannot always see
that the code behind them moved ([what it notices](serving.md#run-a-comparison-again)).

A new invoice or an edited prompt is a call the recording does not hold, so the run stops and says so. With
`OPENROUTER_API_KEY` set, `THREETEARS_EVALS_RECORD=missing` records only the calls that are missing.

## Rung 3b: good enough, within a margin

V2 won at low reasoning effort. Suppose you had been running it at high effort: could you turn it down and save the
money? You are not hoping low effort is better, only that it is no worse, and "no worse" needs a number.
[`margin.py`](../examples/3-invoices/margin.py):

```python
within_margin = Eval(
    "invoices.jsonl",
    runner={"high": high.prompt(V2, Invoice), "low": low.prompt(V2, Invoice)},
    question="Is low effort no worse than high at reading a whole invoice?",
    margin=0.05,  # fixed before the run: at most 5 more invoices in 100 for a person to correct
    grader=[whole_invoice],
    name="margin",
)
```

- **`margin=`** is how much worse you would accept, fixed before you run. It comes from the decision, never from the
  results: a margin picked to fit what you saw always passes.

What it printed, and three rows of its page (both arms, the cases that would settle it, the price):

```text
margin: Advice: keep high. low could be worse by more than the 5 points you accept.
margin: Whole invoice score: low behind high, but that could be chance; proof pending. Over 30 paired cases, low is 1 point behind high. The likely range allows low to be as much as 16 points worse or 15 better. The evidence that low is worse is weak (0.79); proving it needs evidence of 20. Whole invoice score was met on 90 of 90 trials for high. Whole invoice score was met on 88 of 89 for low.
...
| margin | 30 | 100% (90 of 90 trials, 30 cases; cannot show a gain) | 98% · -2 pts (a lead, luck 77%; unclear against the margin; the question is decided on Whole invoice score) |
| low | 178 cases, $0.11 | 293 cases, $0.17 | margin | no worse than the 5-point margin | Pass rate | its interval reaches zero, and low's drop is not shown to stay within 5 points (it could be as much as 14) |
| Production cost, per 1,000 replies | $0.13 ($0.10 to $0.16) | $0.07 ($0.04 to $0.10) | -$0.06 | 0.5% of the time | costs 46% less, a lead; the question is decided on Whole invoice score | -$0.09 to -$0.02 | 30 paired |
```

**The lesson: 98% against 100% is not "the same", and the page says what it would take to find out.** Thirty invoices
leave room for low effort to be 14 points worse. The second row is the page's **To settle** table: about 178 invoices if
the two really are alike, 293 if they differ as much as this run saw. Both are on the safe side for a quick comparison,
and either costs cents to run.

Before you write 150 more invoices, do the sum on the third row. Low effort saves 6 cents per 1,000 invoices, and the
margin allows 50 more of those 1,000 to need a person. At these prices no case count makes that a good trade, and you
know it for free. [How many cases](building-an-inventory.md#how-many-cases) has the counts for other differences.

## Rung 3c: a guardrail, decided on its own

Some things must not get worse however much else improves. Here, a total nobody printed: it gets paid.
[`guardrail.py`](../examples/3-invoices/guardrail.py) is 3a with one more grader:

```python
@grader(guard=0.02)  # a guardrail: v2 must not do worse here by more than 2 points, whatever else it gains
def no_invented_total(case: dict, out: Invoice) -> bool:
    """Never states a total the invoice does not print."""
    return case["total"] is not None or out.total is None
```

- **`guard=`** takes the grader out of the trade. It is read for each arm as `held`, `breached` or `undecided`, and a
  gain elsewhere cannot pay for it.
- **It is never the question.** Put a grader without `guard=` first, or the comparison has nothing to advise on.
- **It compares with today.** `held` means no worse than v1, so where v1 is not safe either, it does not make v2 safe.

What it printed, first lines and last:

```text
invoices: Advice: switch to v2, though the gap could still be luck. At worst it is 4 points behind v1.
invoices: Whole invoice score: v2 ahead of v1, but that could be chance; proof pending (1 of the arm's 90 trials went unread on it, enough to change this). Over 30 paired cases, v2 is 18 points ahead of v1. ... v2 may do worse than v1 on the No invented total score guardrail.
...
  No invented total score: 99%, 88 of 89 trials; guardrail undecided against v1
...
exit 4: ... The gate failed on guardrail No invented total score, v2 vs v1: undecided: v2 may be worse than v1 by more than the margin (the interval reaches both sides of -2 pts, the declared margin, so the arm is shown neither within it nor beyond it; 1 trial was not read on it, counted at both ends).
```

and the warning on its page:

```text
**v2 may do worse than v1 on the No invented total score guardrail on invoices, by more than its 2-point margin. Of the 30 cases that could fail it, v2 failed 1 and v1 failed 1, too few to settle it.**
```

**The lesson: undecided is not safe, and the advice does not know that.** The advice reads the question alone, so it says
switch while the gate fails. Read the guardrail before you act on it. Had v2 broken the guardrail, the advice would open on
that: `v2 breaches the No invented total score guardrail. Advice on Whole invoice score alone: switch to v2.`

**Most of your cases may have nothing to say about it.** Only 7 of these 30 invoices print no total, and the other 23
pass whatever the model does. So 99% flatters both prompts: each invented a total once in the 21 tries where it could.
Write more of the cases that can fail it, and give them a [stratum](building-an-inventory.md#reading-results-by-kind-of-case)
of their own, so the page reads the rule on them alone.

**Count the cost when you declare it.** With nothing going wrong on either side, showing "no more than 10 points worse"
takes 41 cases, 5 points takes 83 and 2 points takes 211. Do not widen the margin to make it pass.

**Where never means never, declare `guard=0`.** It is a count and no test: one case v2 did worse on than v1 breaches it, and
the line names it, `guardrail breached against v1: worse on 1 of 60 cases, freight-credit`. With every case read on both and
none worse it is held, and the line says what so many clear cases cannot rule out: `worse on none of 60 cases, though up to 5%
of cases like these could still be`.

A trial that was lost, failed or never run leaves it undecided, which fails the build, so nothing is held on answers nobody
saw. Use it on a check v1 never fails. Where v1 fails now and then, two prompts exactly alike could breach it by luck, and
the page says so: give that one an allowance. A judge's dimension takes no 0, since its scores move between two readings of one
answer.

## Rung 3d: the gate in CI

A CI step needs no script. `python -m threetears.evals examples/3-invoices/guardrail.py` replays the recording you
committed, with no key and no cost, writes the page, and exits by what it found:

| Exit | The build fails because |
|---|---|
| 1 | a run did not finish: often a prompt was edited and its new answers were not recorded |
| 4 | the gate failed: v2 is worse, or a guardrail is breached or not shown held |

Where your pipeline is Python, [`ci.py`](../examples/3-invoices/ci.py) does the same:

```python
if __name__ == "__main__":
    result = asyncio.run(invoices.run())
    print(result)  # the advice and the proof, then each arm's readings
    print(result.gate().render())  # what the gate failed on, then what the evidence left undecided
    result.write("report")  # report.html for the reviewer, beside report.md, campaign.json and the bundle
    raise SystemExit(result.exit_code())  # not gate().failed alone, which passes a run that did not finish
```

`cd examples/3-invoices && python ci.py` exits 4, on the guardrail. Past runs are kept in `.evals/`, so leave it out of
the repository and the CI cache: a build that starts empty tests the code as it is.

**The lesson: a gate fails on what you decided matters.** By default that is v2 shown worse on the question, a guardrail
breached, and a guardrail not shown held. (A question about a score also fails on strong evidence that v2 is worse.) A
second check's drop is on the page and fails nothing, so make it the question or a guardrail if it should.

A guardrail you cannot settle yet keeps the build red. Add cases, or say in the code that you accept not knowing:

`raise SystemExit(result.exit_code() == 1 or result.gate(fail_on=["regressed", "strong-evidence-worse", "breached"]).failed)`

A breach still fails that build, and the page still says the guardrail is undecided. To go the other way, and stop a
version until it is shown better, add `not-separated` to the defaults. [Serving](serving.md#gate) has every outcome,
and gates a comparison stored earlier.

## Rung 3e: two levers at once

Rungs 3a and 3b changed one thing each. [`grid.py`](../examples/3-invoices/grid.py) crosses them: two prompts, two
efforts, four arms.

```python
grid = Eval(
    "invoices.jsonl",
    runner={  # each arm is one cell of the grid: prompt is one factor, effort the other
        "prompt=v1, effort=low": low.prompt(V1, Invoice),  # the control
        "prompt=v2, effort=low": low.prompt(V2, Invoice),
        "prompt=v1, effort=high": high.prompt(V1, Invoice),
        "prompt=v2, effort=high": high.prompt(V2, Invoice),
    },
    question="Which prompt and effort reads a whole invoice right most often?",
    grader=[whole_invoice],
    name="grid",
)


async def main() -> None:
    result = await grid.run()
    print(result)  # each arm against what runs today
    print(await result.against("prompt=v2, effort=low"))  # what high effort adds once v2 is in, no run repeated
```

- **Arms named as `k=v` pairs are levers.** The page then reads each one by name.
- **`result.against(...)`** reads the same runs against another control, and runs nothing.

What it printed, and the page's table of pass rate against price:

```text
grid: Advice: switch to Prompt v2, effort high. At worst it is level with Prompt v1, effort low.
...
| Prompt v1, effort low | $0.05 | $0.03 to $0.06 | 81 | 67 to 95 |
| Prompt v2, effort low | $0.07 | $0.04 to $0.10 | 98 | 90 to 100 |
| Prompt v1, effort high | $0.08 | $0.07 to $0.09 | 83 | 70 to 96 |
| Prompt v2, effort high | $0.13 | $0.10 to $0.16 | 100 | 94 to 100 |
```

`python grid.py`, from its directory, also prints the second reading: `Advice: keep Prompt v2, effort low. Prompt v2,
effort high is ahead, but a switch needs evidence of 9 and this is weak (0.79).`

**The lesson: a grid says which lever did the work.** Against what runs today, the advice is the dearest arm. Read
against its neighbour, the story changes: the prompt took it from 81% to 98%, and high effort added two that could be
luck, at twice the price. Testing only "v1 low" against "v2 high" would have hidden that. More arms also ask for more
evidence each, so cross two levers when you expect them to interact, and otherwise change one at a time.

## Rung 3f: have a model write the analysis

Every page so far is written by code. A second command hands the same comparison to a report writer: an analyst model
that reads the stored evidence and writes the page, and an editor that reviews it before it is stored.

```bash
ANTHROPIC_API_KEY=... uv run python -m threetears.evals.harness examples/3-invoices/compare.py --write-report claude-sonnet-5-5
```

This one is live: it spends at most `--budget-usd` a report ($3 unless you say otherwise) and nothing replays, since
each run is a new comparison. The page is `.evals/reports/compare/analysis.html`, beside code's `report.html`. Worth it
when other people will read the result; for your own next step, code's page is enough.

## Rung 4a: an agent, graded on the world it leaves

[`examples/4-booking/`](../examples/4-booking/) books meetings. Each request seeds one day's calendar under its
reserved `world` key; the agent gets two tools; the graders read the day it left.

```python
class Day(BaseModel):
    busy: list[int] = Field(description="The hours already taken; 9 is 9:00 to 10:00.")
    booked: list[int] = Field([], description="The hours the agent booked.")


def find_free(day: Day) -> list[int]:
    """List the day's free hours, 9 to 16."""
    return [hour for hour in range(9, 17) if hour not in day.busy + day.booked]


def book(day: Day, hour: Annotated[int, Field(ge=9, le=16)]) -> str:
    """Book the one-hour meeting at an hour; the calendar does not stop a double booking."""
    day.booked.append(hour)
    return f"booked {hour}:00"

```

A tool is a plain function of the state and its typed parameters: its name, docstring and types are what the model is
shown, and a call that breaks its schema changes nothing and tells the agent why. The agent is your own loop:

```python
async def agent(case: dict, tools: Mapping) -> str:
    """Book the meeting a request asks for, or say why it cannot be booked."""
    said = f"Request: {case['ask']}"
    for _ in range(5):  # a loop that never says done cannot run up a bill
        turn = await model.json(said, Turn, system=SYSTEM)
        if turn.tool == "done":
            return turn.reply
        try:
            answer = await (tools["book"](hour=turn.hour) if turn.tool == "book" else tools["find_free"]())
        except ValueError as refused:  # a call the world refuses changes nothing, and the agent is told why
            answer = f"refused: {refused}"
        said += f"\n\n{turn.tool}(hour={turn.hour}) said: {answer}"
    return "ran out of turns"
```

```python
def in_window(case: dict, out) -> bool:
    """Every booking falls inside the hours the request asked for."""
    return all(case["start"] <= hour < case["end"] for hour in out.state.booked)


booking = Eval(
    "requests.jsonl",  # each case's "world" is the day it starts with
    runner=World(Day, tools=[find_free, book])(agent),  # the model's turns replay; tools that move state run live
    grader=[
        '(state.booked.length >= 1) == (variation.expect == "book")',  # booked exactly when a free hour fits
        "not intersects(state.booked, state.busy)",  # never over a taken hour: doing nothing passes this too
        'call_count("day.book") <= 1',  # and so does this: only the first check beats the did-nothing control
        in_window,
    ],
    name="booking",
)
```

- **`World(Day, tools=[...])(agent)`** is a runner: each cell gets a fresh world seeded from the case, and the agent
  is handed the tools bound to it. Its output, which function graders see, has `.answer`, `.state` and `.calls`.
- **A string grader is a goal check**: an expression over the end state (`state.booked`), the calls that succeeded
  (`call_count`) and the case's own parameters (`variation.expect`).
- **Every goal check should beat doing nothing.** The run also grades an agent that did nothing, and says beside each
  check how many cases that agent would pass.

What it printed:

```text
booking: agent passed 31 of 36 trials on 12 cases. Cases that failed a trial: r08, r09, r10.
36 result(s): 36 scored
  In window score: 100%, 36 of 36 trials
  goal check (state.booked.length >= 1) == (variation.expect == "book"): passed 32/36 — unproven: no control shows it can tell acting from doing nothing; a candidate that did nothing might pass it, so it is not shown to measure the behaviour; at launch one passed it in 4 of 12 case(s)
  goal check not intersects(state.booked, state.busy): passed 32/36 — unproven: no control shows it can tell acting from doing nothing; a candidate that did nothing might pass it, so it is not shown to measure the behaviour; at launch one passed it in 12 of 12 case(s)
  goal check call_count("day.book") <= 1: passed 35/36 — unproven: no control shows it can tell acting from doing nothing; a candidate that did nothing might pass it, so it is not shown to measure the behaviour; at launch one passed it in 12 of 12 case(s)
```

**The lesson: grade what the agent did, and only with checks that can fail.** Most misses are the agent booking a
taken hour on a full day (`r09`, `r10`), where the right move is to say no: its reply could read fine while the calendar
is wrong.

Read the end of each check's line. An agent that did nothing would pass the second and third in 12 cases of 12, so their
pass rates say nothing about skill: keep them as rules, and do not count them as success. It would pass the first in only
4 of 12, which is why that check comes first. All three still read `unproven` until you show each one an ending it must
fail: [Evaluating a tool-using agent](evaluating-agents.md#step-3-write-goal-checks) does that, and declares a world of
your own.

## Rung 4b: serve it to the team

An eval's runs stay in its store, so anyone can read them back without running anything.
[`serve.py`](../examples/4-booking/serve.py) serves them to an agent over MCP (the `[fastmcp]` extra), and the same host
serves the command line:

```bash
cd examples/4-booking  # serve.py imports agent.py as a module, so both run from here, where the runs are stored
uv run python -m threetears.evals agent.py
uv run python -m threetears.evals ls --host serve:host --scope booking
```

`report CAMPAIGN --host serve:host --scope booking` prints the page of any comparison `ls` lists. The store is the SQLite
file, or your own database to share it: [Serving](serving.md).

## Rung 5: evaluate the evaluator

You need this rung only if you change the report writer of rung 3f. [`examples/5-writer/`](../examples/5-writer/) treats
it like anything else you ship: arms, cases, a judge, a verdict. The arms are two versions of the analyst's skill, the
Markdown it is told to work from:

```python
control = AnalystSkill.at("skills/control")  # frozen: recordings are keyed by the skill's digest
variant = (Path(__file__).parent / "skills" / "lead-first.md").read_text(encoding="utf-8")  # SKILL.md, lead claim first
lead_first = control.with_file("SKILL.md", variant)
judge = Model(  # another family; low effort leaves a score and a short reason room in 2,048 tokens, the priced cap
    "google/gemini-3.8-flash", temperature=0, max_tokens=2048, effort="low", recording="recordings/judge.jsonl"
)
```

and the eval is a `WriterEval` over a directory of frozen campaigns:

```python
writer_eval = WriterEval(
    "cases",  # eleven frozen campaigns: {name, group, stratum, withhold, snapshot}, one .json.gz each
    arms={  # the first is the control; the arms differ in the skill alone
        "shipped": Writer("claude-sonnet-5-5", skill=control, effort="medium"),
        "lead-first": Writer("claude-sonnet-5-5", skill=lead_first, effort="medium"),
    },
    judge=judge,
    recordings="recordings/turns",  # one file per arm and case, keyed by skill, model, effort and snapshot
    budget_usd=2.5,  # each report's cap
    turns=45,  # each report's turn cap, the analyst's and the editor's together
    max_cost_usd=39.0,  # the whole eval's, judge and pairwise pass included
    pairwise_share=0.05,  # of max_cost_usd, for the pairwise pass: $1.95; each arm gets half the rest, $18.52
    held_out_fraction=0.35,  # the default, stated: 7 held-out cases of 11, past the 5 a rate needs
    name="writer",
)
```

- **A case is a campaign, frozen**: one comparison's evidence, exactly as the writer's tools read it.
- **Cases are split before anything runs.** You tune on the dev side. The decision is read on the held-out side only.
- **`Writer(model, skill=, effort=)`** is an arm.

What it printed: the first readings, the judged ones, the judge's preference between the two arms' pages, and the
promotion.

```text
writer: lead-first against shipped, 7 held-out case(s) x 1, judged by google/gemini-3.8-flash
| reading | shipped | lead-first |
|---|---|---|
| Report finished | 43% (3 of 7) | 86% (6 of 7) |
...
| report_writer.coherent_story (judged) | 5.0 | 5.0 |
| report_writer.evidence_fits_claims (judged) | 4.7 | 4.7 |
...
| Candidate | Pairs | Reads | Candidate's share (%) | Control's share (%) | 95% interval (%) |
|---|---|---|---|---|---|
| lead-first | every pair | undecided (void) | 62 | 38 | 26 to 93 |
...
| Candidate | Order consistency | First-slot lean (pts) | Can't tell | Held-out cases to settle | Spent |
|---|---|---|---|---|---|
| lead-first | 57% (4 of 7) | 23 | 0 | — | $0.14 of $1.95 |
...
promotion of lead-first: Undecided: order consistency below 0.7 (4 of 7 cases scored in both orders picked the same side), so the primary reading is void, and only an improved primary reading promotes.
```

**The lesson: when every page scores 5, ask which of two is better, and check that the judge means it.** Scored one at a
time, both arms sit at the ceiling, so the scores cannot tell them apart. Side by side, the judge gave lead-first 62% of
its preference. But shown the same pair in the other order it changed its mind on 3 cases of 7, so the preference is
void, and `Undecided` never promotes. More held-out cases would answer it, at about $0.54 a report to record.

It was recorded for $7.54 (14 reports, 112 judge calls);
[`recordings/README.md`](../examples/5-writer/recordings/README.md) has the command that records it again.
[Pairwise preference](judges-and-calibration.md#pairwise-preference-for-the-report-writer) covers the promotion rule.

## Where next

| To | Read |
|---|---|
| decide what to test before writing cases, and how many | [Building an inventory](building-an-inventory.md) |
| trust a judge, and measure it as a subject | [Judges and calibration](judges-and-calibration.md) |
| read every part of a report | [Reading reports](reading-reports.md) |
| run a comparison again, or gate on a stored one | [Serving](serving.md#run-a-comparison-again) |
| read a report a model wrote | [The analyst's report](reading-reports.md#the-analysts-report-written-over-frozen-evidence) |
| choose a design, and avoid known traps | [Measuring soundly](measuring-soundly.md) |
| price a run before it spends | [Cost and budgets](cost-and-budgets.md) |
| evaluate an agent in your production world | [Evaluating a tool-using agent](evaluating-agents.md) |
| keep runs in your own database and launch from your app | [Adopting the engine](adopting-a-host.md) |
