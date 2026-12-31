---
artifact: build-plan
version: 1
scope: evals-judge-battery-live-prompts
branch: evals/judge-battery-live-prompts
last_validated: 2026-12-31
---

# Build plan: a judge battery asks the approved prompts, and three smaller asks of Discodon's

## Goals

Discodon asked for four things at `fbb572ad4`, each checked against the code; the owner's yes to all four, and to the first one's
default, is 2026-12-31. The first gives a wrong number nobody is told about, so it leads.

- **A judge campaign measures the judge you use.** An arm that names no config for a criterion asked it with the engine's built-in
  prompt, where every other run asks the scope's approved one, and neither the launch nor the estimate said so. Discodon read 71 and
  72 of 75 as its own wording's agreement; its wording's was 75 of 75. An arm now asks each criterion's approved config, the run
  records which, and `"builtin"` asks for the engine's prompt by name.
- **A page read asks the host for its name only when it met a failure to report**, not once a page: the read marks every test that
  reads a page as one whose result cannot be kept (108 of Discodon's, by its count). Asked once as the module loads, as first built, it
  marked every test of the process: 27,814 of this repo's.
- **A split hands back what it left whole**, by name, where it only logged it.
- **An estimate names a cap that lets the run finish.** A run's cap must hold, beside its spend, the most one trial's judging could be
  billed; an estimate gave the spend alone, so a cap set just above it stopped a run after $0.03 of $0.08.

Not here: tightening what a judging phase reserves (#1588), and any paid run.

Decided here, each the builder's inference for the review to show the owner:

- **What a stored run means does not change.** The launch fills in the approved configs as it plans an arm and the run records them, so
  a criterion its record leaves out was asked with the built-in prompt, as in every run stored before. `"builtin"` is a word of the
  launch, never stored: a run asked by it is the same arm as one asked by the old default. A run taken up again asks what it recorded.
- **`judge_kind(...)` still asks exactly what it is handed.** A host that builds the kind itself records the overlays it passes, and a
  kind that looked further would ask one prompt and record another.
- **An approved config that pins another model than the arm's is refused**, as naming it is: before anything is spent, with what to
  name instead. Asking its words of another model, or the built-in prompt in its place, would be the same silence again.
- **A run waits for held money before it stops.** It stopped before a new cell when what running judge phases hold, spent or not,
  filled the cap. That money comes back when they are billed less, so no cap short of every running cell's ceiling was enough. It now
  waits for a phase to end, and stops only on money spent. This is what makes one phase's ceiling the right figure.
- **The most a phase held is recorded on the run**, since a phase's price needs its transcript, which no estimate has. An estimate reads
  it off the runs it prices from; where none recorded it, the figure is a floor and says so.
- **A cap the estimate names is one the launch takes**: never below the most one call is reserved at, and none for an arm no cap would
  launch (from the review). Above the host's own ceiling, which no launch may pass, it is still named, and the estimate says so.
- **A sweep records each arm's prompts as it announced them**, so an arm launched hours later asks those, though another config was
  approved meanwhile, and its notices say which arm each is of (from the review).

## Chunks

### Chunk 01: the judge battery's prompts

- **Done when:** a `run_launch` of a judge template that names no config asks each criterion's approved config, records its id, and says
  which prompt each criterion is asked with, in the launch and in the estimate; `"builtin"` asks the engine's; a resumed run asks what
  it recorded, one stored before this included.
- **Tests:** `test_judge_kind.py`, `test_call_ceiling_admission.py`, a resume of a run stored with no config.

### Chunk 02: the host's name

- **Done when:** reading a page asks for no host name; a failure absorbed in a worker is still recorded once.
- **Tests:** `packages/search/tests/test_extract_off_the_loop.py`.

### Chunk 03: what a split left whole

- **Done when:** `split_stored_documents` returns its counts and each document it left whole.
- **Tests:** `test_stored_parts.py`.

### Chunk 04: a cap that lets the run finish

- **Done when:** a run judged under the cap its estimate names finishes; a run whose cap is filled by held money alone waits; the run
  records the most a phase held.
- **Tests:** the judging gate's, `test_arm_pricing.py`, the run resume's, the schema pins.
- **Critic mode:** cumulative over all four; the whole suite on the pool before landing (chunk 02 is outside evals).
