---
artifact: build-plan
version: 1
scope: evals-report-page-names
branch: evals/report-page-names
last_validated: 2026-12-31
---

# Build plan: a report's tables read in words, and the two store sweeps say what they did

## Goals

Discodon wrote its first paid report on `evals/main` 528071a93 and sent what read badly in it. The owner's yes to fixing the four
faults confirmed here: 2026-12-31. Each is a fault with a reproduction, so its success is that the reproduction reads right.

- **The scoreboard table prints field names and an unscaled cost** ("Reply cost usd 0.003693", "Unread pass checks"). Its rows are
  named in words, and its money is written as the page's other tables write it (per 1,000 replies where cents say too little).
- **An example opens on its case's world state as raw JSON, and the line the example is about is missing.** A bundle keeps the first
  500 characters of a case, and the state comes first, so the listener's words were cut before a page was built. What is kept is the
  case's own words first, the state cut to what is left, and a card prints the words, naming the state's parts.
- **`split_stored_documents` counts a document another writer changed as one with nothing to split.** It is read again and split; one
  that keeps changing is named in a warning as left whole.
- **`drop_derived` that fails part-way loses which judge profiles it dropped**, the one kind nothing regenerates. Profiles go last, and
  each one's runs are logged before it is deleted.

Not here: LangChain refusing a setting before the negotiation runs is #965; one OpenRouter host's refusal kept for every host is #1717.

Decided here, each the builder's inference for the review to show the owner:

- **No new name a host reads and no new field.** The two functions of `analysis/asked.py` serve this package alone. Both sweeps keep their signatures and results; what a caller cannot be handed is logged.
- **State is only what reads as JSON under a heading**, or near to it (a Python dict's text, a list its host shortened), whole or as
  far as a cut left it, by one reader the trial records use too.
  Their old rule (a part whose body opens on a bracket) folded a part and lost nothing; a card leaves state out, so the rule must
  not take a speaker's line (`[User] …`), a question after the JSON, or a heading inside a string for it. Everything else is
  printed, the line that introduces a state among it.
- **A stored analysis is not changed.** One frozen before this holds no more of its case than it did: its card names the state's parts
  and drops the JSON; the case's words show once it is generated again. No fingerprint in use reads the kept text.
- **A cut number is left out of a card**, never printed short: `165…` is no figure of the case.

## Chunks

### Chunk 01: the table, the example, the two sweeps

- **Done when:** the scoreboard block names its rows in words with money on the page's scale; an example over a real case (a sentence, a
  `## music` part of JSON, the listener's line) shows the line and no JSON, from the bundle to the card; a split that loses one race
  still splits, and one that loses every race says so; a drop that fails part-way leaves every profile or a record of its runs.
- **Tests:** `test_asked.py` (new), `test_report_render_fixes.py`, `test_bundle_trials.py`, `test_report_parts_resolvers.py`,
  `test_stored_parts.py`, `test_analysis_models.py`; the package's suite and `tests/enforcement` on the pool before landing.
- **Critic mode:** cumulative
