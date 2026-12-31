# 3tears-evals

Evals for LLM features, from a classifier to a tool-using agent: it runs each version over the same cases and says
what moved, with the uncertainty that says whether the move is real. Python 3.14+.

```bash
pip install 3tears-evals
```

## Start with your own app

You need three things: some cases, your function, and what counts as right. Pick the one thing your app must never get
wrong, and write ten cases of it, half of them lookalikes that should go the other way.

```python
# my_eval.py
from my_app import triage  # your own function: one case in, one answer out, async or not

from threetears.evals import Eval

CASES = [  # or a .jsonl file, one case a line
    {"id": "locked-out", "email": "I cannot log in and my payroll runs tonight.", "urgent": True},
    {"id": "all-caps", "email": "LOVE THE NEW DASHBOARD!!! WHEN IS DARK MODE COMING?", "urgent": False},
]

triage_eval = Eval(CASES, triage, ["urgent"], name="triage")
```

`["urgent"]` checks that field of the answer, a label or a yes/no, against the case. Anything else, such as a list or a
rule only you know, is a function `(case, answer) -> bool` in the same list. Then:

```bash
python -m threetears.evals my_eval.py
```

It plays each case three times, prints the first few misses, and writes a page with all of them to
`.evals/reports/triage/report.html`. Read the misses first. When you want to change the prompt, give the eval both versions, today's first:
`{"v1": triage, "v2": triage_v2}` in place of `triage`. With these two cases the first line says there are too few to
tell. With enough, it says whether to switch. This one is from
[an example that compares two prompts](docs/ladder.md#rung-3a-two-prompts-compared), over 30 cases:

```text
compare: Advice: switch to v2, though the gap could still be luck. At worst it is 4 points behind v1.
```

It answers that one question. What must never get worse, whatever else improves, is a
[guardrail](docs/ladder.md#rung-3c-a-guardrail-decided-on-its-own) on a line of its own: read both before you switch.
Give each later edit a name of its own (`v3`): what is stored under a name is read again, not run again.
[Building an inventory](docs/building-an-inventory.md) says how to find the cases worth having, and how many.

## Or follow the examples

Five examples, one idea a file. Every one runs offline and free, on a real model's recorded answers. After a pip install,
[fetch them first](examples/README.md#running-them).

**Rung 0 is one TOML file and no Python**, for when the prompt is all you have.
[`triage.toml`](examples/1-triage/triage.toml) triages 30 support emails, each with the triage a person gave it:

```toml
# Rung 0, no Python: python -m threetears.evals triage.toml
cases = "emails.jsonl"
grader = ["category", "urgent", "needs_human"]
recording = "recordings/triage-toml.jsonl"
k = 3

[runner]
model = "deepseek/deepseek-v4-flash"
prompt = "Triage this support email:\n\n{email}"

[runner.output]
category = ["billing", "bug", "account", "sales", "spam"]
urgent = "bool"
needs_human = "bool"
```

`python -m threetears.evals examples/1-triage/triage.toml` replays it, and its first line says how it went:

```text
triage: triage passed 62 of 90 trials on 30 cases. Cases that failed a trial: refund-after-cancel, export-typo, slow-sync, gdpr-delete, nonprofit, and 9 more.
```

Then climb [the ladder](docs/ladder.md):

| Rung | Example | Climb it when |
|---|---|---|
| [1](docs/ladder.md#rung-1-your-own-function) | [`triage.py`](examples/1-triage/triage.py) | You want to test your own function, with a rule of your own. |
| [2](docs/ladder.md#rung-2-a-judge-checked-against-a-person) | [`replies.py`](examples/2-replies/replies.py) | No code can grade the answer, so a model must, and you need to know if it is right. |
| [3a](docs/ladder.md#rung-3a-two-prompts-compared) | [`compare.py`](examples/3-invoices/compare.py) | You changed a prompt. Is it better? |
| [3b](docs/ladder.md#rung-3b-good-enough-within-a-margin) | [`margin.py`](examples/3-invoices/margin.py) | You found something cheaper. Is it good enough? |
| [3c](docs/ladder.md#rung-3c-a-guardrail-decided-on-its-own) | [`guardrail.py`](examples/3-invoices/guardrail.py) | One thing must never get worse, whatever else improves. |
| [3d](docs/ladder.md#rung-3d-the-gate-in-ci) | [`ci.py`](examples/3-invoices/ci.py) | You want a build to fail on it. |
| [3e](docs/ladder.md#rung-3e-two-levers-at-once) | [`grid.py`](examples/3-invoices/grid.py) | You are changing two things at once. |
| [3f](docs/ladder.md#rung-3f-have-a-model-write-the-analysis) | `--write-report` over `compare.py` | Other people will read the result, and you want it written up. |
| [4a](docs/ladder.md#rung-4a-an-agent-graded-on-the-world-it-leaves) | [`agent.py`](examples/4-booking/agent.py) | Your agent uses tools. Did it do the thing, or only say so? |
| [4b](docs/ladder.md#rung-4b-serve-it-to-the-team) | [`serve.py`](examples/4-booking/serve.py) | Your team wants to read the runs. |
| [5](docs/ladder.md#rung-5-evaluate-the-evaluator) | [`writer.py`](examples/5-writer/writer.py) | You change the report writer itself. |

## What is different

- **Advice you can act on, then the proof.** The first line says switch or keep. If the new version is really no better,
  it says switch at most one time in three (one in ten where you say a switch is hard to undo), however often you look.
  The proof is a stricter reading beside it, and "not proven" is never written as "no difference"
  ([why](docs/design.md#numbers)).
- **What must never happen is decided on its own**, so a gain elsewhere cannot pay for it
  ([why](docs/design.md#guardrails-are-a-pillar-apart-from-capability)).
- **A judge is measured, not trusted.** Its scores print beside how many bad answers it caught of those a person failed
  ([how](docs/judges-and-calibration.md)).
- **An agent is graded on the world it leaves**, with each check set against what doing nothing would score
  ([what is new](docs/evaluating-agents.md#what-is-new-here)).

## Install

`pip install 3tears-evals` is the base install. The FastMCP transport, for serving evals to an agent, is the `[fastmcp]` extra:

```bash
pip install "3tears-evals[fastmcp]"
```

To install a pre-release or an unreleased checkout, install from the repository at a tag instead:

```bash
pip install "3tears-evals @ git+https://github.com/pacepace/3tears.git@<tag>#subdirectory=packages/evals"
```

In a checkout of this repo, `uv sync` at the root does it, and the commands above run from `packages/evals` with
`uv run` in front. `threetears.evals.__version__` says which version is installed. The completion client (`Model`) is
on the base install: it speaks each provider's HTTP API over `httpx`, with no SDK and no other 3tears package. The
examples run on cheap models through OpenRouter (`OPENROUTER_API_KEY`); `Model(id, provider="anthropic")`
(`ANTHROPIC_API_KEY`) and `provider="openai"` (`OPENAI_API_KEY`) are options, and `base_url=` takes any
OpenAI-compatible endpoint. Its prices are a default for trying the package: a host hands `Model` its own pricer,
since only the host knows what it pays ([who sets the prices](docs/cost-and-budgets.md#who-sets-the-prices)). After a
pip install, fetch the examples from the repository first
([how](examples/README.md#running-them)).

> **The public API is still changing.** From 0.70.0 only its host contract is promised: a name on it moves only with a
> `MIGRATIONS.toml` record naming its replacement, in a single cut-over, and any other declared name may change in any
> release, recorded there too. The declared
> names are [mapped by role and rung](docs/surface.md); the rest a root exports are provisional
> ([stability tiers](docs/adopting-a-host.md#stability-tiers)).

## Docs

These links open on GitHub at the ref you are reading. On PyPI they do not resolve, so read the docs in the repository at
your tag.

**Learn it**

- [Building an inventory](docs/building-an-inventory.md): what to test, which cases, and how many.
- [The ladder](docs/ladder.md): the examples in order, and how to read what each prints.
- [Concepts](docs/concepts.md): the six words you need, and a glossary of the rest.

**When you need it**

- [Reading reports](docs/reading-reports.md): what each part of a page means.
- [Judges and calibration](docs/judges-and-calibration.md): writing criteria, labelling, and how far to trust a judge.
- [Measuring soundly](docs/measuring-soundly.md): which design answers your question, and the traps.
- [Evaluating a tool-using agent](docs/evaluating-agents.md): your own world, its seeds and its checks.
- [Cost and budgets](docs/cost-and-budgets.md): what a run will cost, and what stops it.
- [Serving](docs/serving.md): the command line, running a comparison again, keeping and reading runs, and MCP.
- [Adopting the engine](docs/adopting-a-host.md): your own store, launcher and pricing, for an app that runs evals itself.

**Reference**

- [The surface](docs/surface.md) maps the public names by role, and [the reference](docs/reference.md) lists every one.
  Import only from the roots it names: a module below a root is internal and may move.
- [`llms.txt`](llms.txt): what a coding agent reads first.
- [Design](docs/design.md) and [open problems](docs/open-problems.md): why it is shaped this way, and its known gaps.
