import json
OUT = "/opt/3tears/.claude/wt/rk-w2-proto/packages/evals/tests/fixtures/report_docs/prototype/r3/report.json"
E, N, BR, BZ, NR, NZ, AF, AR, AZ = ("{arm:brisk-s.few}", "{arm:nano-xs.few}", "{arm:brisk-s.rubric}", "{arm:brisk-s.zero}",
    "{arm:nano-xs.rubric}", "{arm:nano-xs.zero}", "{arm:atlas-m.few}", "{arm:atlas-m.rubric}", "{arm:atlas-m.zero}")
doc = {
 "schema": "report-doc/1",
 "story": "decision",
 "headline": f"Use {E}: it is the only configuration of {{n_candidates|int}} that clears every gate, though it clears overall accuracy by just {{criteria.overall.brisk-s.few.gap|abs|pts}} points.",
 "lede": f"Every configuration more accurate than it misses the p95 latency budget, and the one cheaper configuration that comes close, {N}, fails the Complex × News floor. No interval is reported on any gate figure, so the open question is whether that thin overall clearance holds.",
 "flag": "No interval is reported on any gate figure: every pass and fail on this page reads a point estimate.",
 "confidence": {"form": "high_if_immaterial", "caveats": [
   {"id": "overall_clearance_point_estimate",
    "material_if": f"only if {E}'s true balanced accuracy is below the overall gate: then no configuration passes every gate, and the choice becomes a trade between accuracy and the latency budget"},
   {"id": "gold_label_agreement",
    "material_if": "only if the gold labels are noisy for medium complexity or Complex × News, where the errors and the binding cell sit; the gates are absolute lines, so label noise moves the readings against them, though it moves every configuration alike"}
 ]},
 "decision": [
   {"slot": "recommendation", "text": f"Serve the turn router on {E}. It clears all three gates, at {{cost_per_month.brisk-s.few}} a month at current volume."},
   {"slot": "why_not", "text": f"{N} is cheaper and faster, but misses the Complex × News floor at {{criteria.cell_floor.nano-xs.few.complex.news.value}}."},
   {"slot": "why_not", "text": f"{BR}, {AF} and {AR} are more accurate, but each misses the p95 budget of {{criteria.p95.threshold}}."},
   {"slot": "why_not", "text": f"{AZ}, {BZ}, {NZ} and {NR} fall below the overall accuracy gate."},
   {"slot": "watch", "text": f"Overall accuracy is the weakest margin: {{criteria.overall.brisk-s.few.gap|abs|pts}} points above the gate, with no interval, on the one configuration picked because it passed, which makes its estimate somewhat optimistic."},
   {"slot": "watch", "text": f"Complex × News is its weakest cell, {{criteria.cell_floor.brisk-s.few.complex.news.gap|abs|pts}} points above the floor, and the weakest cell for every configuration."},
   {"slot": "next", "text": "Compute case-level intervals for overall accuracy and the Complex × News cell on the frozen cases: if the overall interval crosses the gate, nothing passes robustly and the call becomes a trade."}
 ],
 "claims": [
   {"id": "c1", "weight": "lead",
    "text": f"{E} is the only one of {{n_candidates|int}} model and prompt configurations that passes all three gates.",
    "evidence": [{"block": "lattice", "query": {"source": "configs", "measures": ["balanced_accuracy"]},
                  "caption": "Each tile: balanced accuracy, cost, p95 latency and gate status, by model and prompt style; no interval is reported."}]},
   {"id": "c2", "weight": "support",
    "text": f"{E} clears the overall accuracy gate by {{criteria.overall.brisk-s.few.gap|abs|pts}} points, the thinnest of its clearances.",
    "evidence": [{"block": "dot_interval", "query": {"source": "measures", "measures": ["balanced_accuracy"]},
                  "reference": "floor", "emphasis": "brisk-s.few",
                  "caption": "Balanced accuracy per configuration against the overall gate; points only, since no interval is reported."}]},
   {"id": "c3", "weight": "support",
    "text": f"Complex × News is the weakest cell for every configuration: it keeps {N} out at {{criteria.cell_floor.nano-xs.few.complex.news.value}}, and {E} clears it by {{criteria.cell_floor.brisk-s.few.complex.news.gap|abs|pts}} points.",
    "evidence": [{"block": "heatmap", "query": {"source": "cells", "measures": ["accuracy"], "arms": ["brisk-s.few", "nano-xs.few"]},
                  "reference": "floor",
                  "caption": "Accuracy in each cell for the two few-shot configurations a decider would weigh, with case counts; which label axis carries the Complex × News errors is not computed."}]},
   {"id": "c4", "weight": "support",
    "text": f"Every configuration more accurate than {E} misses the p95 latency budget.",
    "evidence": [{"block": "gate_scatter", "query": {"source": "configs", "measures": ["balanced_accuracy", "latency_ms"]},
                  "caption": "Balanced accuracy against p95 latency on a log axis, with the overall gate and the latency budget; Nano-XS few-shot sits inside both but fails a cell floor, which this chart does not draw."}]},
   {"id": "c5", "weight": "detail",
    "text": f"Rubric + reasoning lifts Atlas-M and Brisk-S but drops Nano-XS to {{measure.balanced_accuracy.nano-xs.rubric.mean}}, mostly by misreading medium complexity, so no prompt style's effect holds across models.",
    "evidence": [{"block": "bars", "query": {"source": "configs", "measures": ["balanced_accuracy"]}, "reference": "floor",
                  "caption": "Balanced accuracy by model, one bar per prompt style, drawn from zero with the overall gate; only Nano-XS falls from few-shot to rubric + reasoning."},
                 {"block": "confusion", "query": {"source": "confusion", "arms": ["nano-xs.few", "nano-xs.rubric"], "measures": ["complexity"]},
                  "caption": "Nano-XS complexity labels, few-shot against rubric + reasoning; rows are the true label, columns the predicted one."}]}
 ],
 "explore": [
   {"control": "Overall accuracy gate", "binds": "every configuration's balanced accuracy",
    "outcome": f"The call holds at any gate up to {{criteria.overall.brisk-s.few.value}}; above it, nothing passes."},
   {"control": "Cell floor", "binds": "every configuration's accuracy in each of the nine cells",
    "outcome": f"Below {{criteria.cell_floor.nano-xs.few.complex.news.value}} the call moves to {N}; above {{criteria.cell_floor.brisk-s.few.complex.news.value}}, nothing passes."},
   {"control": "Latency budget (p95)", "binds": "every configuration's p95 latency",
    "outcome": f"Below {{criteria.p95.brisk-s.few.value}} nothing passes. A budget of {{criteria.p95.atlas-m.few.value}} or more admits more accurate, dearer configurations; the gates still pick {E} on cost, but accuracy against cost would then be a trade nobody has priced."}
 ],
 "omitted": [
   {"what": "Traffic-weighted accuracy and macro F1", "why": "Not gated, and they order the configurations near the decision the same way balanced accuracy does; full table only."},
   {"what": "Domain-axis confusion", "why": "Domain errors are small for every configuration near the decision; complexity carries most errors, as the Nano-XS confusion shows."},
   {"what": f"{E}'s own confusion matrix", "why": "Its errors are medium complexity read as a neighbour, symmetric on both sides; it describes the error shape and doesn't change the call."},
   {"what": "Per-cell accuracy for the other seven configurations", "why": "Each is already out on a gate named in why-not; the full heatmap is in the appendix."},
   {"what": "Scoreboard (lost and failed trials)", "why": "None lost or failed in any configuration; it describes the method."},
   {"what": "Latency distributions", "why": "The snapshot holds only p95 per configuration, so a p50-to-p95 range chart can't be drawn; p95 is what the gate reads."},
   {"what": "A routed mix, such as sending Complex × News to Brisk-S and the rest to Nano-XS", "why": "This classifier produces the complexity and domain a router would route on, so the mix is circular as stated, and nobody ran it; no figure states its cost or accuracy."}
 ],
 "next": [
   {"text": "Compute case-level intervals for overall balanced accuracy and for each cell's accuracy on the frozen cases.",
    "settles": f"Whether {E}'s overall and Complex × News clearances are clear of their lines; if the overall interval crosses the gate, nothing passes robustly and the call becomes a trade between accuracy and latency."},
   {"text": f"Confirm {E} on a fresh sample of production turns.",
    "settles": "Whether the overall clearance survives outside the set it was picked on."},
   {"text": "Add Complex × News examples to Nano-XS's few-shot prompt and re-run that configuration.",
    "settles": f"Whether the cheapest near-passing option can clear the cell floor; it costs {{cost_per_month.nano-xs.few}} a month against {{cost_per_month.brisk-s.few}}, and its own overall clearance is only {{criteria.overall.nano-xs.few.gap|abs|pts}} points."},
   {"text": "Run Brisk-S with the rubric but without the reasoning step.",
    "settles": "Whether the rubric's accuracy gain over few-shot fits inside the latency budget; today the rubric and the reasoning step change together, so neither can be credited."},
   {"text": "Double-label a sample of medium-complexity and Complex × News turns.",
    "settles": "How much of the remaining error, and of the thin clearance, is label noise."}
 ],
 "method": [
   {"term": "Cases", "text": f"{{scoreboard.brisk-s.few.cases|int}} turns per configuration, the same turns for all {{n_candidates|int}}, spread over nine cells of complexity by domain; Complex × News holds {{cells.complex.news.n_cases|int}}. No repeats are recorded."},
   {"term": "Configurations", "text": "Three models crossed with three prompt styles: zero-shot, few-shot examples, and a rubric with a reasoning step. There is no control; all nine are new."},
   {"term": "Accuracy", "text": "The share of turns whose predicted class matches the gold label. Balanced accuracy weights the classes equally; traffic-weighted accuracy weights them by traffic. The snapshot does not say whether a turn must match on both axes."},
   {"term": "Gates", "text": f"Balanced accuracy at least {{criteria.overall.threshold}} overall; accuracy at least {{criteria.cell_floor.threshold}} in every cell; p95 latency at most {{criteria.p95.threshold}}. All were declared with the campaign; none was set after the results."},
   {"term": "Intervals", "text": "None reported on any figure. Every comparison reads point estimates."},
   {"term": "Labels", "text": "Gold class labels; no annotator agreement figure is recorded."},
   {"term": "Cost basis", "text": f"Cost per turn, at {{meta.volume_per_month|int}} turns a month."},
   {"term": "Source", "text": f"Synthetic example data, run on {{meta.run_date}}."}
 ]
}
json.dump(doc, open(OUT, "w"), indent=2, ensure_ascii=False)
