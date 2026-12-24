# 3tears-evals

Evals for LLM features, from a classifier to a tool-using agent: it runs each version over the same cases and says
what moved, with the uncertainty that says whether the move is real. Python 3.14+.

```bash
pip install 3tears-evals
```

**Rung 0 is one TOML file and no Python.** [`examples/1-triage/triage.toml`](examples/1-triage/triage.toml) triages
30 support emails, each with the triage a person gave it, three times each:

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

`python -m threetears.evals examples/1-triage/triage.toml` replays the recorded model, offline and free, and its
first line says how it went:

```text
triage: triage passed 62 of 90 trials on 30 cases. Cases that failed a trial: refund-after-cancel, export-typo, slow-sync, gdpr-delete, nonprofit, and 9 more.
```

Below it come each field's pass rate, each `category` label's precision and recall, the top misses with why each
missed, and where its report page is. The runner also takes your app's system message, its prompt file, `max_tokens`
and effort: [the keys a TOML file takes](examples/README.md#the-keys-a-toml-file-takes). Then climb
[the ladder](docs/ladder.md), one idea per file:

| Rung | Example | Climb it when |
|---|---|---|
| [1](docs/ladder.md#rung-1-your-own-function) | [`1-triage/triage.py`](examples/1-triage/triage.py) | Point it at your own function: 15 lines of Python. |
| [2](docs/ladder.md#rung-2-a-judge-checked-against-a-person) | [`2-replies/`](examples/2-replies/replies.py) | When no code can grade the answer, let a model judge it, and check that the judge is right. |
| [3a](docs/ladder.md#rung-3a-two-prompts-compared) | [`3-invoices/compare.py`](examples/3-invoices/compare.py) | Changing a prompt? Compare it against the current one, and read the verdict. |
| [3b](docs/ladder.md#rung-3b-a-margin-on-a-reading-the-question-does-not-decide) | [`3-invoices/margin.py`](examples/3-invoices/margin.py) | Is it good enough? Declare a margin, on a reading the question does not decide. |
| [3c](docs/ladder.md#rung-3c-a-guardrail-decided-on-its-own) | [`3-invoices/guardrail.py`](examples/3-invoices/guardrail.py) | Must it not get worse somewhere? A guardrail, decided on its own. |
| [3d](docs/ladder.md#rung-3d-the-gate-in-ci) | [`3-invoices/ci.py`](examples/3-invoices/ci.py) | Gate CI on it, with a report you can hand to a reviewer. |
| [3e](docs/ladder.md#rung-3e-two-levers-at-once) | [`3-invoices/grid.py`](examples/3-invoices/grid.py) | Two levers at once? A grid of factors, read by one lever. |
| [3f](docs/ladder.md#rung-3f-have-a-model-write-the-analysis) | `--write-report` over `compare.py` | Have a model write the analysis. |
| [4a](docs/ladder.md#rung-4a-an-agent-graded-on-the-world-it-leaves) | [`4-booking/agent.py`](examples/4-booking/agent.py) | Is your agent doing the right thing to the world, not only saying it? |
| [4b](docs/ladder.md#rung-4b-serve-it-to-the-team) | [`4-booking/serve.py`](examples/4-booking/serve.py) | Serve your evals, and the reports over them, to the team. |
| [5](docs/ladder.md#rung-5-evaluate-the-evaluator) | [`5-writer/`](examples/5-writer/writer.py) | Is the model that writes your reports writing them well? A writer is a model too: compare two of its skills on frozen campaigns, and let the engine read the promotion. Its Sonnet recording replays offline, free. |

**Where the science lives:**
- [Measuring soundly](docs/measuring-soundly.md): which design answers your question, how many cases, and the traps.
- [Judges and calibration](docs/judges-and-calibration.md): whether to trust a judge, and how far.
- [Reading reports](docs/reading-reports.md): every verdict, interval and disclosure a report prints.

**Wiring it into your app** (your store, your launcher, your world): [Adopting the engine](docs/adopting-a-host.md).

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

## What is different

- **Advice, then a verdict, not a mean.** Every version is run over the same frozen cases and tested case by case
  against a control. The first line says what to do ("Advice: switch to v2"), once the evidence reaches moderate (strong
  where the switch is hard to undo); if v2 is not really better (with a margin: worse by more than it), it says switch
  at most one time in three, however often anyone looks. Then a small test still gets a fair read of what is proven: where the candidate stands, by how
  much, the interval, and how strong the evidence is ("v2 ahead of v1, proof pending ... the evidence that v2 is better
  is moderate"), never "no difference" ([why](docs/design.md#numbers)).
- **Guardrails apart from capability.** What a version must never do is decided on its own, so a gain cannot pay for
  a breach ([why](docs/design.md#guardrails-are-a-pillar-apart-from-capability)).
- **A judge is measured, not trusted.** Every judged reading carries the evidence tier its judge's agreement with
  people and with itself reached ([how](docs/judges-and-calibration.md#step-7-evidence-tiers-and-how-many-ratings-they-take)).
- **An agent is graded on the world it leaves,** a world your app declares, with checks proven to beat doing nothing
  and a conformance kit your app runs against its own world ([what is new](docs/evaluating-agents.md#what-is-new-here)).

## Docs

These links are relative to the package, so on GitHub each opens the page at the ref you are reading; on PyPI, where
this README is the package's description, they do not resolve, so read the docs in the repository at your tag.

**Climb**

- [Building an inventory](docs/building-an-inventory.md): what to test before a line of code, ending in rung 0; then
  which cases a classifier needs, and how many.
- [The ladder](docs/ladder.md): rungs 1 to 5, through the five examples.
- [Concepts](docs/concepts.md): the six concepts, and the glossary of every other word.

**Go deeper**

- [Judges and calibration](docs/judges-and-calibration.md): rubrics, labels, and whether to trust the judge.
- [Reading reports](docs/reading-reports.md): what each part of a comparison and a report means.
- [Measuring soundly](docs/measuring-soundly.md): which design answers a question, how many cases, and the traps
  campaigns have hit.
- [Evaluating a tool-using agent](docs/evaluating-agents.md): a world, seeds, goal checks, the conformance kit, and
  why the world contract is shaped as it is.
- [Cost and budgets](docs/cost-and-budgets.md): who sets the prices, what a launch or a report will cost, and what
  stops it.
- [Serving](docs/serving.md): the command line, keeping and reading runs, the actions an agent calls, and MCP.
- [Adopting the engine](docs/adopting-a-host.md): your own host, store, kind and launcher.

**Background and reference**

- [Design](docs/design.md): the principles the engine keeps, why each concept is shaped as it is, and the prior art.
- [Open problems](docs/open-problems.md): known gaps.
- [The surface](docs/surface.md): the declared names on one page, by role and rung, generated.
- [`llms.txt`](llms.txt): what an AI agent adopting the package reads first, generated from the same names.
- [Reference](docs/reference.md): every declared name, setting, report field, goal-check builtin and action, generated
  from the code.

## For experts

| Capability | API | Doc | Example |
|---|---|---|---|
| World contract | `World(State, tools=[...])`, each case's `world` key, expression graders; on a host, `WorldRegistry` | [Evaluating a tool-using agent](docs/evaluating-agents.md) | [`4-booking/`](examples/4-booking/agent.py) |
| World conformance kit | `check_world_conformance` (`threetears.evals.kernel.host`) | [Step 5](docs/evaluating-agents.md#step-5-run-the-conformance-kit-against-your-world) | |
| Guardrails, decided apart from capability | `grader(fn, guard=...)`, `Judge(guard={dim: ...})`, `Result.guardrails()`; on a host, `MetricDescriptor(guardrail=True)`, `RubricDim(axis="boundary")` | [Reading the guardrails](docs/reading-reports.md#reading-the-guardrails) | [`3-invoices/guardrail.py`](examples/3-invoices/guardrail.py) |
| Equivalence, the only verdict that says "good enough" | `grader("label", margin=0.05)`, `grader(fn, margin=...)`, `grader(rating, range=(1, 5))`; on a host, `MetricDescriptor.materiality_threshold` and `value_range` | [Reading a comparison](docs/reading-reports.md#reading-a-comparison) | [`3-invoices/margin.py`](examples/3-invoices/margin.py) |
| Typed verdicts and a CI gate | `Result.verdicts()`, `Result.gate()`, `python -m threetears.evals gate --fail-on regressed,breached` | [`gate`](docs/serving.md#gate) | [`3-invoices/ci.py`](examples/3-invoices/ci.py) |
| Grids of factors | arms named as `k=v` pairs (`"prompt=v2, effort=low"`), `Result.against` | [Start from the question](docs/measuring-soundly.md#start-from-the-question) | [`3-invoices/grid.py`](examples/3-invoices/grid.py) |
| Campaigns: one question over aspects, with floors that warn | `create_campaign` (`question`, `arms`, `aspects`, `floors`, `aspects_from`), `add_runs_to_campaign`, `set_campaign_control`, `exploratory` | [Declare the campaign](docs/measuring-soundly.md#declare-the-campaign-its-question-arms-and-aspects) | |
| One page per campaign, read by its kind (measurement, choice, change) | `campaign_report`, `Result.page`, `CampaignReport.write`, `campaign_readings` | [The campaign's first screen](docs/reading-reports.md#the-campaigns-first-screen) | [`3-invoices/compare.py`](examples/3-invoices/compare.py) |
| A person's call, recorded against code's readings | `campaign_record` (`floors_overridden`, `bars_overridden`) | [Recording the call](docs/adopting-a-host.md#recording-the-call) | |
| What was decided about each arm, with its evidence flag | `campaign_disposition` (`disposition`, `disposition_reason`) | [Recording what was decided about each arm](docs/adopting-a-host.md#recording-what-was-decided-about-each-arm) | |
| Cost against quality | `Answer`, `max_cost_usd=`, the frontier | [Cost and budgets](docs/cost-and-budgets.md), [the frontier](docs/measuring-soundly.md#the-frontier-passk-against-cost) | |
| Judge calibration and evidence tiers | `Judge(labels=...)`, `rate_result`, `judge_agreement`, `JudgeEvidenceTier` | [Judges and calibration](docs/judges-and-calibration.md) | [`2-replies/`](examples/2-replies/replies.py) |
| A report an analyst model writes over frozen evidence, checked by code and reviewed by an editor | `python -m threetears.evals.harness FILE --write-report MODEL`; on a host, `analysis_generate`, `report_read` and the `evals_analyst` tool | [The analyst's report](docs/reading-reports.md#the-analysts-report-written-over-frozen-evidence) | [`3-invoices/compare.py`](examples/3-invoices/compare.py), with `--write-report` |
| The report writer evaluated as the thing under test: two of its skills on frozen campaigns, promoted on the judge's preference between pages | `WriterEval`, `Writer`, `AnalystSkill` (`threetears.evals.harness`); on a host, the `writer_pairwise` and `writer_promotion` actions | [Pairwise preference for the report writer](docs/judges-and-calibration.md#pairwise-preference-for-the-report-writer) | [`5-writer/`](examples/5-writer/writer.py), replayed offline |
| Cassettes | `World(tools=[...], recording=...)`; on a host, `cassette_mode="capture"` / `"replay"` | [Step 4](docs/evaluating-agents.md#step-4-cassettes-for-tool-results), [on a host](docs/adopting-a-host.md#cassettes-recording-and-replaying-tools) | |
| MCP | `threetears.evals.actions`, `mount_fastmcp` (extra `fastmcp`) | [Serving](docs/serving.md#fastmcp) | [`4-booking/serve.py`](examples/4-booking/serve.py) |
| Keeping runs | `Eval(...).run(store=path)` (by default `.evals/evals.sqlite`); any `DocumentStore`, proven with `STORE_CONFORMANCE_CASES` | [Keep your runs](docs/serving.md#keep-your-runs-and-read-them-back), [the store](docs/adopting-a-host.md#the-store-and-the-conformance-kit-that-proves-it) | |
| A complete host | `EvalHost`, `HostProfile`, `CandidateKind` | [Adopting the engine](docs/adopting-a-host.md#read-the-reference-hosts-in-this-order) | [`courierhost`](tests/fixtures/courierhost/__init__.py), then [`toyhost`](tests/fixtures/toyhost/README.md) |

Import only from the public roots the [reference](docs/reference.md#public-api) lists: a module below a root is
internal and may move. A public name that leaves a root is recorded with its new home in each release's notes
([Upgrading: names that move](docs/adopting-a-host.md#upgrading-names-that-move)).
