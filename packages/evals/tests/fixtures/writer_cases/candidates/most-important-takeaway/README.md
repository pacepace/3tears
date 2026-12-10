# Candidate skill: most-important-takeaway

A copy of the shipped analyst skill that frames the headline as the single most important takeaway for the reader's
decision, chosen and worded by the model's judgment, in place of a recipe for what a headline says. It follows
`information-architecture.md` §3.4 and the owner's rulings of 2026-12-10 (night, and night later): the page's truth
lines (T1 to T5) stay hard, and every other writing rule becomes a consideration with its reason, which the writer may
depart from when the reader is clearly better served. It starts from the shipped skill, not from `headline-answers`,
whose fixed headline rule is the recipe the owner ruled against.

## Files changed

| File | Change |
|---|---|
| `README.md` | this record, in place of the shipped skill's notes for its maintainers; no session reads it |
| `SKILL.md` | the opening (pointing to `principles.md` for the purpose), the outline step and the `headline` row: the most important takeaway, by judgment; cost may lead |
| `editor.md` | the review opens on the takeaway question; item 1 renamed "Most important takeaway"; T2 and T4 as must_fix; the undecided-difference fix in plain words; the given-material list tightened |
| `exemplars/kairo-round2.md` | its headline led by cost, with why |
| `exemplars/r1-model-selection.md` | its headline carries why the routed saving is unavailable, with why |
| `exemplars/r2-config-sweep.md` | its headline carries the thin margin that could reverse the call, with why |
| `exemplars/r3-classifier.md` | why the cheaper near-miss does not lead |
| `exemplars/r4-tradeoff.md` | why cost leads the trade |
| `principles.md` | "What a report is for" in §3.4's terms, the purpose's one full statement, with what the judgment weighs; caveat placement stated once here; honest emphasis, elision, gates and confidence tightened, their reasons kept |
| `stories.md` | each form's headline line becomes an example with why it served its reader; a "no difference" takeaway |
| `writing.md` | the truth lines T1 to T5 as "What must hold"; the owner's other rules as considerations, each with one clause of why; the takeaway in place of "Headlines and claims are findings"; "One caveat, one place" folded into `principles.md`; the pre-submit checks cut to what no other line states |

Every other file is the shipped skill's, byte for byte. The five edited modules together are shorter than the shipped ones.

## Rules

| Rule | Source |
|---|---|
| The headline is the single most important takeaway for the reader's decision, chosen and worded by judgment | §3.4 Purpose; ruling 2026-12-10 (night) (2) |
| Cost leads when it is the takeaway | §3.4; ruling 2026-12-10 (night) (3) |
| "No difference" leads when it is the news, worded as the model judges clearest | §3.4; ruling 2026-12-10 (night) (4) |
| T1 to T5 hold without exception; everything else is a consideration the writer may depart from, saying why once | §3.4 |
| The editor's first item is "Most important takeaway"; the 11-of-14 bar stands | ruling 2026-12-10 (night, later) (2) |

## Digests

| Skill | Skill digest | Analyst text digest | Editor text digest |
|---|---|---|---|
| shipped | `be671b837e6622975580536072c94a1de3080401e1403722826c5670857d4843` | `aa5cc516f0ced277b7054819f67b1d679ebc9e94c27770f47be516d0dee32eee` | `5409446fa1296dd9b80669c4ba95a86c4d078e02bf103c4851eef12fd8025a70` |
| most-important-takeaway | printed by the run | `c5d25e0c01a1a6316e7ee2c7b6a856a0f4083f5a4a2f58464123a748906ccec0` | `3f041b1b3d7496c485e9601743a838521bcec868e76b17d79b59f11ddad9362d` |

The candidate's skill digest covers this file, so this file cannot hold it: the acceptance readout prints it, and
`acceptance.json` records it under `candidate_skill`. The analyst's text is read with no note withheld.

## Running it

From the repository root. A dry run reads no key and sends nothing:

```bash
uv run python -m packages.evals.tests.fixtures.writer_cases.writer_acceptance --dry \
  --candidate-skill packages/evals/tests/fixtures/writer_cases/candidates/most-important-takeaway
```

A live run names its cases, its output and the owner's cap:

```bash
uv run python -m packages.evals.tests.fixtures.writer_cases.writer_acceptance \
  --candidate-skill packages/evals/tests/fixtures/writer_cases/candidates/most-important-takeaway \
  --cases <cases dir> --out <out dir> --cap-usd <cap>
```
