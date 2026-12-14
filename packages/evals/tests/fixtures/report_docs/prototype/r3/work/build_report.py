import json
OUT = "/opt/3tears/.claude/wt/rk-w2-proto/packages/evals/tests/fixtures/report_docs/prototype/r3/report.json"
E, N, BR, BZ, NR, NZ, AF, AR, AZ = ("{arm:brisk-s.few}", "{arm:nano-xs.few}", "{arm:brisk-s.rubric}", "{arm:brisk-s.zero}",
    "{arm:nano-xs.rubric}", "{arm:nano-xs.zero}", "{arm:atlas-m.few}", "{arm:atlas-m.rubric}", "{arm:atlas-m.zero}")
HW_MAX = "{cells.complex.conv.brisk-s.few.accuracy.half_width|abs|pts}"
HW_E_CN = "{cells.complex.news.brisk-s.few.accuracy.half_width|abs|pts}"
HW_N_CN = "{cells.complex.news.nano-xs.few.accuracy.half_width|abs|pts}"
GAP_E = "{criteria.overall.brisk-s.few.gap|abs|pts}"
PR = "price.brisk-s.few.brisk-s.rubric.balanced_accuracy"
PA = "price.brisk-s.few.atlas-m.few.balanced_accuracy"
doc = {
 "schema": "report-doc/1",
 "story": "decision",
 "headline": f"Use {E}: it is the only configuration of {{n_candidates|int}} that clears every gate, by {GAP_E} points at its narrowest, on overall accuracy.",
 "lede": f"Every configuration more accurate than it misses the p95 latency budget, and the far cheaper {N} misses the Complex × News floor clearly. The narrow overall clearance is still wider than the noise the cell intervals imply, so what would change the call is a fresh sample that fails to reproduce it.",
 "flag": "Balanced accuracy, the overall gate's measure, has no stated interval; the cell accuracies it averages do, and they put the overall clearance outside the noise.",
 "confidence": {"form": "high_if_immaterial", "caveats": [
   {"id": "overall_interval_inferred",
    "material_if": f"only if the cell intervals understate the uncertainty, for example if turns cluster by conversation: balanced accuracy is the plain mean of disjoint cells, each known to within {HW_MAX} points for {E}, so its own interval is far narrower than the clearance, but no tool states it"},
   {"id": "gold_label_agreement",
    "material_if": "only if the gold labels are noisy for medium complexity or Complex × News, where the errors and the binding cell sit: label noise shifts the readings against the absolute gates and can reorder close configurations"}
 ]},
 "decision": [
   {"slot": "recommendation", "text": f"Serve the turn router on {E}. It clears every gate, at {{cost_per_month.brisk-s.few}} a month at current volume."},
   {"slot": "why_not", "text": f"{N} costs {{cost_per_month.nano-xs.few}} a month and is nearly as accurate on the production traffic mix, but its Complex × News accuracy, {{criteria.cell_floor.nano-xs.few.complex.news.value}}, sits below the floor by more than its interval ({HW_N_CN} points)."},
   {"slot": "why_not", "text": f"{BR}, {AF} and {AR} are more accurate, but each misses the p95 budget of {{criteria.p95.threshold}}."},
   {"slot": "why_not", "text": f"{AZ}, {BZ}, {NZ} and {NR} fall below the overall accuracy gate."},
   {"slot": "watch", "text": f"Overall accuracy is the narrowest clearance, {GAP_E} points, and it belongs to the one configuration picked because it passed, which makes its estimate somewhat optimistic."},
   {"slot": "watch", "text": f"Complex × News is its weakest cell, {{criteria.cell_floor.brisk-s.few.complex.news.gap|abs|pts}} points above the floor and known to within {HW_E_CN} points."},
   {"slot": "next", "text": f"Confirm {E} on a fresh sample of production turns: it settles whether the overall clearance survives outside the set it was picked on."}
 ],
 "claims": [
   {"id": "c1", "weight": "lead",
    "text": f"{E} is the only one of {{n_candidates|int}} model and prompt configurations that passes every gate.",
    "evidence": [{"block": "lattice", "query": {"source": "configs", "measures": ["balanced_accuracy"]},
                  "caption": "Each tile: balanced accuracy, cost, p95 latency and gate status, by model and prompt style."}]},
   {"id": "c2", "weight": "support",
    "text": f"{E} clears the overall accuracy gate by {GAP_E} points, its narrowest clearance, yet wider than the noise: balanced accuracy averages disjoint cells, each known to within {HW_MAX} points.",
    "evidence": [{"block": "dot_interval", "query": {"source": "measures", "measures": ["balanced_accuracy"]},
                  "reference": "floor", "emphasis": "brisk-s.few",
                  "caption": "Balanced accuracy per configuration against the overall gate; the snapshot states no interval for it, so the dots are bare."}]},
   {"id": "c3", "weight": "support",
    "text": f"Complex × News is the weakest cell for every configuration, and it decides between the few-shot options of Brisk-S and Nano-XS: {N} falls short of the floor at {{criteria.cell_floor.nano-xs.few.complex.news.value}}, while {E} clears it by {{criteria.cell_floor.brisk-s.few.complex.news.gap|abs|pts}} points, each well beyond its interval.",
    "evidence": [{"block": "heatmap", "query": {"source": "cells", "measures": ["accuracy"], "arms": ["brisk-s.few", "nano-xs.few"]},
                  "reference": "floor",
                  "caption": "Accuracy in each cell for Brisk-S and Nano-XS few-shot, with case counts; the cells' intervals are not drawn by this block."},
                 {"block": "heatmap", "query": {"source": "cells", "measures": ["accuracy"]},
                  "reference": "floor",
                  "caption": "The same cells for every configuration, one panel each; Complex × News is the lowest cell in every panel."}]},
   {"id": "c4", "weight": "support",
    "text": f"Every configuration more accurate than {E} misses the p95 latency budget.",
    "evidence": [{"block": "gate_scatter", "query": {"source": "configs", "measures": ["balanced_accuracy", "latency_ms"]},
                  "caption": "Balanced accuracy against p95 latency on a log axis, with the overall gate and the latency budget; Nano-XS few-shot sits inside both but fails a cell floor, which this chart does not draw."}]},
   {"id": "c5", "weight": "detail",
    "text": f"Moving from few-shot to rubric + reasoning lifts Atlas-M and Brisk-S but drops Nano-XS to {{measure.balanced_accuracy.nano-xs.rubric.mean}}, by a similar amount in every cell, so the rubric's effect depends on the model.",
    "evidence": [{"block": "bars", "query": {"source": "configs", "measures": ["balanced_accuracy"]}, "reference": "floor",
                  "caption": "Balanced accuracy by model, one bar per prompt style, drawn from zero with the overall gate; few-shot beats zero-shot on every model, and only Nano-XS falls from few-shot to rubric + reasoning."},
                 {"block": "diff_heatmap", "query": {"source": "cells", "measures": ["accuracy"], "arms": ["nano-xs.few", "nano-xs.rubric"]},
                  "caption": "Nano-XS rubric + reasoning less Nano-XS few-shot, in points, per cell; the loss is spread across every cell rather than one complexity level."}]}
 ],
 "explore": [
   {"control": "Overall accuracy gate", "binds": "every configuration's balanced accuracy",
    "outcome": f"The call holds at any gate up to {{criteria.overall.brisk-s.few.value}}; above it, nothing passes."},
   {"control": "Cell floor", "binds": "every configuration's accuracy in each cell",
    "outcome": f"Below {{criteria.cell_floor.nano-xs.few.complex.news.value}} the call moves to {N}; above {{criteria.cell_floor.brisk-s.few.complex.news.value}}, nothing passes."},
   {"control": "Latency budget (p95)", "binds": "every configuration's p95 latency",
    "outcome": f"Below {{criteria.p95.brisk-s.few.value}} nothing passes. At {{criteria.p95.atlas-m.few.value}} {AF} enters, {{{PA}.gain|pts}} points for {{{PA}.monthly_cost_gap}} more a month; at {{criteria.p95.brisk-s.rubric.value}} {BR} also enters, {{{PR}.gain|pts}} points for {{{PR}.monthly_cost_gap}} more, the cheaper step up. The gates still pick {E} on cost; whether a point is worth that is the owner's call."}
 ],
 "omitted": [
   {"what": "Traffic-weighted accuracy and macro F1", "why": f"Not gated, and they order the configurations near the decision the same way; on traffic-weighted accuracy {N} is within a fraction of a point of {E}, which the why-not says."},
   {"what": "Domain-axis and complexity-axis confusion", "why": f"Confusion over all turns can't show which axis fails inside Complex × News: both axes' diagonals for {N} sit far above that cell's accuracy, and the per-axis tables don't reconcile with the cell accuracies until the definition of a correct turn is settled (a next step)."},
   {"what": f"{E}'s own confusion matrix", "why": "Its errors are medium complexity read as a neighbour, symmetric on both sides; it describes the error shape and doesn't change the call."},
   {"what": "Scoreboard (lost and failed trials)", "why": "None lost or failed in any configuration; it describes the method."},
   {"what": "Latency distributions", "why": "The snapshot holds only p95 per configuration, so a p50-to-p95 range chart can't be drawn; p95 is what the gate reads."},
   {"what": "A cascade that sends turns Nano-XS labels Complex × News on to Brisk-S", "why": "Nobody ran it, so no figure states its cost, accuracy or latency; and Complex × News is too large a share of turns for a second call to stay out of the p95 tail, so it would probably miss the latency budget (modelled, not measured)."}
 ],
 "next": [
   {"text": f"Confirm {E} on a fresh sample of production turns.",
    "settles": "Whether the overall clearance survives outside the set it was picked on; a shortfall there, not more cases on this set, is what could reverse the call."},
   {"text": "Add Complex × News examples to Nano-XS's few-shot prompt and re-run that configuration.",
    "settles": f"Whether the cheapest near-passing option can clear the cell floor; it costs {{cost_per_month.nano-xs.few}} a month against {{cost_per_month.brisk-s.few}}, but its own overall clearance, {{criteria.overall.nano-xs.few.gap|abs|pts}} points, is inside the noise the cell intervals imply, so it would need to gain overall too."},
   {"text": "Declare whether a correct turn must match on both label axes, and break Complex × News errors down by axis.",
    "settles": "Which axis the binding cell fails on, and so which examples the Nano-XS fix should add."},
   {"text": "Run Brisk-S with the rubric but without the reasoning step.",
    "settles": "Whether the rubric's accuracy gain over few-shot fits inside the latency budget; today the rubric and the reasoning step change together, so neither can be credited."},
   {"text": "Double-label a sample of medium-complexity and Complex × News turns.",
    "settles": "How much of the remaining error, and of the narrow clearances, is label noise."}
 ],
 "method": [
   {"term": "Cases", "text": f"{{scoreboard.brisk-s.few.cases|int}} turns per configuration, the same turns for all {{n_candidates|int}}, spread over every complexity × domain cell; Complex × News holds {{cells.complex.news.n_cases|int}}. No repeats are recorded."},
   {"term": "Configurations", "text": f"Each model crossed with each prompt style: zero-shot, few-shot examples, and a rubric with a reasoning step. There is no control; all {{n_candidates|int}} are new."},
   {"term": "Accuracy", "text": "The share of turns whose predicted class matches the gold label. Balanced accuracy is the plain mean of the cell accuracies; traffic-weighted accuracy weights the cells by traffic. The snapshot does not say whether a turn must match on both axes, and its per-axis confusion tables don't reconcile with the cell accuracies."},
   {"term": "Gates", "text": f"Balanced accuracy at least {{criteria.overall.threshold}} overall; accuracy at least {{criteria.cell_floor.threshold}} in every cell; p95 latency at most {{criteria.p95.threshold}}. All were declared with the campaign; none was set after the results."},
   {"term": "Intervals", "text": "Cell accuracies carry intervals over turns. Balanced accuracy carries none; the page infers its width from the cell intervals, in words only. Latency and cost are single figures."},
   {"term": "Labels", "text": "Gold class labels; no annotator agreement figure is recorded."},
   {"term": "Cost basis", "text": f"Cost per turn, at {{meta.volume_per_month|int}} turns a month."},
   {"term": "Source", "text": f"Synthetic example data, run on {{meta.run_date}}."}
 ]
}
json.dump(doc, open(OUT, "w"), indent=2, ensure_ascii=False)
