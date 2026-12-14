import json
P = "/opt/3tears/.claude/wt/rk-w2-proto/packages/evals/tests/fixtures/report_docs/prototype/r3/gaps.json"
new = [
 {"need": "An interval on balanced accuracy, derived from the cell accuracies it averages (it is their plain mean over disjoint cells)",
  "why": "The overall gate reads balanced accuracy and the pick clears it narrowly; the cell half-widths imply an overall interval far narrower than the clearance, but no key states it, so the page can only say so in words",
  "workaround": "Cite the widest cell half-width and state the inference qualitatively; keep it as an open caveat with a material_if",
  "claim_ids": ["c2"]},
 {"need": "Interval statistics surfaced by default: measure_read returning half_width when it exists, and heatmap or dot_interval drawing a cell's interval",
  "why": "measure_read by cell with no statistics argument returns the mean alone, and the heatmap values table prints mean and n only with an empty level, so the cell intervals were invisible in round one and the report wrongly said none existed",
  "workaround": "Pass statistics=[half_width] to measure_read explicitly and cite the half_width keys in prose",
  "claim_ids": ["c3"]},
 {"need": "A cells-source filter that selects one target-matrix cell (for example Complex x News) across every configuration",
  "why": "query.strata refuses cell ids on the cells source, so a claim about one cell across all configurations needs the full heatmap with every panel",
  "workaround": "Show the full all-configuration heatmap as a second block",
  "claim_ids": ["c3"]},
 {"need": "gate_scatter point labels by display name and letter tag, like every other block",
  "why": "The gate_scatter values table labels points with raw arm ids above the appendix, which the editor flags as an invariant concern",
  "workaround": "Keep the block, since no other kind draws both gates, and note the labelling in the notes",
  "claim_ids": ["c4"]},
 {"need": "A stated definition of a correct turn on a two-axis label, and figures that reconcile per-axis confusion with cell accuracy",
  "why": "Nano-XS rubric's medium-complexity diagonal is below its medium cells' mean accuracy, so the confusion tables and the cell accuracies cannot both be read as the same error; a per-axis cause cannot be credited",
  "workaround": "Drop the per-axis cause, show the per-cell difference instead, and make the definition a next step",
  "claim_ids": ["c5"]},
 {"need": "A way to register an analyst-raised caveat on the snapshot, so confidence.caveats ids resolve",
  "why": "caveats_list is empty, so both open caveats are the analyst's under self-chosen ids that no tool knows",
  "workaround": "Name them in the report with self-chosen ids and say so in the notes",
  "claim_ids": []},
]
old = json.load(open(P))
json.dump(old + [{k: g[k] for k in ("need", "why", "workaround")} for g in new], open(P, "w"), indent=2, ensure_ascii=False)
for g in new: print(json.dumps({"action": "capability_gap", **g}, ensure_ascii=False))
