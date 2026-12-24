# Examples

One directory a rung, one idea a file, every one runnable offline and free on a real model's recorded answers.
[The ladder](../docs/ladder.md) walks them in order, with what each printed and how to read it. This page is how to run
them, write one as a TOML file, record them again, and use a client of your own.

## The ladder

| Rung | File | What it answers |
|---|---|---|
| 0 | [`1-triage/triage.toml`](1-triage/triage.toml) | Does my prompt get my cases right? No Python. |
| [1](../docs/ladder.md#rung-1-your-own-function) | [`1-triage/triage.py`](1-triage/triage.py) | Does my own function? 15 lines. |
| [2](../docs/ladder.md#rung-2-a-judge-checked-against-a-person) | [`2-replies/replies.py`](2-replies/replies.py) | No code can grade the answer. Can a model, and does it agree with a person? |
| | [`2-replies/stronger.py`](2-replies/stronger.py) | Would a dearer judge do better? |
| [3a](../docs/ladder.md#rung-3a-two-prompts-compared) | [`3-invoices/compare.py`](3-invoices/compare.py) | Is the new prompt better than the one I run today? |
| [3b](../docs/ladder.md#rung-3b-good-enough-within-a-margin) | [`3-invoices/margin.py`](3-invoices/margin.py) | Is the cheaper setting good enough? |
| [3c](../docs/ladder.md#rung-3c-a-guardrail-decided-on-its-own) | [`3-invoices/guardrail.py`](3-invoices/guardrail.py) | It is better. Is it also no worse at the thing that must never happen? |
| [3d](../docs/ladder.md#rung-3d-the-gate-in-ci) | [`3-invoices/ci.py`](3-invoices/ci.py) | How does a build fail on it? |
| [3e](../docs/ladder.md#rung-3e-two-levers-at-once) | [`3-invoices/grid.py`](3-invoices/grid.py) | I changed two things. Which one did the work? |
| [3f](../docs/ladder.md#rung-3f-have-a-model-write-the-analysis) | `--write-report` over [`compare.py`](3-invoices/compare.py) | Can a model write the report? (live) |
| [4a](../docs/ladder.md#rung-4a-an-agent-graded-on-the-world-it-leaves) | [`4-booking/agent.py`](4-booking/agent.py) | Did my agent do the right thing, or only say it did? |
| [4b](../docs/ladder.md#rung-4b-serve-it-to-the-team) | [`4-booking/serve.py`](4-booking/serve.py) | How does my team read the runs? |
| [5](../docs/ladder.md#rung-5-evaluate-the-evaluator) | [`5-writer/writer.py`](5-writer/writer.py) | Is the model that writes the reports any good? |

## Running them

Every recorded rung replays the recordings beside it when it runs with no key, so it calls nothing and costs nothing,
and its output is a real model's, as of that recording.

**In a checkout**, from `packages/evals/`, after `uv sync`: `uv run python -m threetears.evals
examples/1-triage/triage.py`.

**After a pip install**, the examples are not part of the package. Fetch them from the repository, at the tag of the
version you installed (`threetears.evals.__version__` says which; the tag is `v` and the version):

```bash
git clone --depth 1 --branch <tag> --filter=blob:none --sparse https://github.com/pacepace/3tears
cd 3tears && git sparse-checkout set packages/evals/examples && cd packages/evals/examples
```

Then `python -m threetears.evals 1-triage/triage.py`. Keep each rung's directory together: a file reads its cases and
recordings from beside itself, and imports the modules beside it.

The command runs every eval the file defines. It writes its store (`.evals/evals.sqlite`) and its page
(`.evals/reports/<name>/report.html`) under the directory you run from. Two files are plain scripts instead, run from
their own directory: `cd 3-invoices && python ci.py`, and `cd 4-booking && python serve.py`.

**Exit codes.** The command exits with the worst code of the evals the file declares:

| Code | Meaning |
|---|---|
| 0 | Every run completed and no gate failed |
| 1 | A run did not complete, or an arm had no answer graded |
| 2 | Refused before it ran: the file, or what it declares |
| 3 | An error nothing anticipated, its traceback printed |
| 4 | A comparison's gate or a bar failed, saying why |

4 is an answer, not a crash. `3-invoices/guardrail.py` exits 4 on every replay, because its guardrail is not settled.

## The keys a TOML file takes

Every path is read relative to the TOML file.

| Key | What it holds |
|---|---|
| `cases` | A case file (`.jsonl`, `.json`, `.csv`, `.toml`), or the cases inline as `[[cases]]` |
| `grader` | Field names, expressions, and judges (`{judge = {model = "...", rubric = {...}}}`) |
| `recording` | The runner model's recording; each judge's sits beside it (`triage.judge.jsonl`, `triage.judge2.jsonl`) |
| `name`, `k` | The eval's name (the file's stem if not given) and how many times each case is asked |
| `[runner] model` | The model's id |
| `[runner] prompt` or `prompt_file` | The prompt, or a file holding it; `{field}` is filled from each case |
| `[runner] system` or `system_file` | The system message, or a file holding it, sent as written; optional |
| `[runner] max_tokens` | The output cap, a positive number of tokens; optional |
| `[runner] effort` | The reasoning effort, a word (`none` to `max`) or a token budget below `max_tokens`; optional |
| `[runner.output]` | The answer's fields: a type name (`str`, `int`, `float`, `bool`) or the list of values allowed |

Point `prompt_file` and `system_file` at the files your app sends, and set `max_tokens` and `effort` as your app does, so
rung 0 measures the request your app makes.

## Recording

A `Model` given `recording=` records its answers live the first time, and replays them after. The key it needs is the
provider's: `OPENROUTER_API_KEY` for every rung but the ones on Claude, which take `ANTHROPIC_API_KEY`.

| You | Run with |
|---|---|
| added cases, or edited a prompt | `THREETEARS_EVALS_RECORD=missing`: replays every answer the file holds, records only what it lacks, and adds it to the file |
| want fresh answers to everything | `THREETEARS_EVALS_RECORD=1`: sends every call again and replaces the file |

```bash
THREETEARS_EVALS_RECORD=missing python -m threetears.evals 3-invoices/compare.py
```

With neither set, a call the recording does not hold is never sent: the run stops, exits 1 and names the call. Commit the
recording with the eval, and a build replays it with no key. A recording holds one model at one temperature.

- **Rung 2**: new replies have no label. `labels.csv` pairs with the recorded replies and these criteria only.
- **Rung 5** has [its own command](5-writer/recordings/README.md). Rung 3f is live on every run.

## Your own client

A runner may call any client. You need the package's `Model`, or a client shaped like it, only for `recording=`, for a
judge, and for costs the package counts itself.

**A client the package can call** is anything with an async `generate(*, system, user, response_format=None)` that
returns an object carrying ten attributes: `content`, `input_tokens`, `output_tokens`, `reasoning_tokens`, `cost_usd`,
`price_source`, `model`, `served_model`, `stop_reason` and `temperature`, and optionally `sent_settings`, what the
request carried. Hand one completion to `check_completion_conformance` (from `threetears.evals.testing`), and it names
each attribute missing and a `stop_reason` the engine does not know. An unknown or absent finish reason is `truncated`;
`error` is for a provider that reported a failure in place of an answer. When to keep your own rather than the shipped
client: [Adopting the engine](../docs/adopting-a-host.md#bringing-a-provider).

**The package's `Model` inside your app's client.** The other way round: your app owns a client protocol (a class
its own code calls, handed in through a constructor), and the recording `Model` goes inside it, so every call is
recorded once and replayed after while the app's code stays the app's. An adapter for an app whose client takes a
list of messages, built with the app's own model, `max_tokens` and effort, which the recording is keyed by:

```python
from threetears.evals import Model

model = Model("openai/gpt-5-nano", max_tokens=600, effort="minimal", recording="recordings/router.jsonl")


class RecordedClient:
    """The app's client protocol over the package's Model: each call recorded once, replayed after."""

    async def complete(self, request):  # the app's own call and its own request type
        system = "\n\n".join(m.content for m in request.messages if m.role == "system")
        # The app sends two user messages (the table, then the player's); Model takes one, so they are joined, and
        # the eval measures a request that differs from production by this join.
        user = "\n\n".join(m.content for m in request.messages if m.role == "user")
        reply = await model.generate(system=system, user=user)
        if reply.stop_reason != "end_turn":  # text() and json() refuse anything else; an adapter must too, or a
            raise RuntimeError(f"the reply did not finish: {reply.stop_reason}")  # cut-off reply scores as a wrong answer
        return AppReply(text=reply.content, input_tokens=reply.input_tokens, output_tokens=reply.output_tokens)

    async def aclose(self):
        await model.aclose()


router = Router(MeteredClient(RecordedClient(), ...))  # the app's own code, unchanged, handed this client
```

`recording=` is read relative to the rung file, as every path an eval file hands `Model` is; `THREETEARS_EVALS_RECORD=1` records it
again. `generate` returns the completion with the attributes above, and a structured reply passes the app's
`json_schema` directive as `response_format=`. Where the app wants only the reply's text, or a pydantic object
validated from it, `Model.text(user, system=...)` and `Model.json(user, Schema, system=...)` are the shorter calls.
A call made inside a runner counts as the runner's spend.

The limit: `Model.generate` takes one system message and one user message. An app that sends more joins them, as
above, and says so. A multi-message turn with tool calls is recorded by the harness's turn recording
(`Model(turn_recording=...)` and its `turn_session`, on Anthropic only), not by this adapter.
