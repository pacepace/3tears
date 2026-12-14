import json
P="/opt/3tears/.claude/wt/rk-w2-proto/packages/evals/tests/fixtures/report_docs/prototype/r1-bars-only/gaps.json"
new = [
 {"need": "A figure key for the difference between two candidates within a task (any arm as reference), with an interval, when the campaign named no control.",
  "why": "The editor asked to name Atlas-M's largest gap to Atlas-L; vs_control needs a control, so no key states the 5-point troubleshooting gap or any cheap model's gap to Atlas-M.",
  "workaround": "Cite both means side by side ('88 against 93' as two keys) and read separation off the two dot_interval rows.",
  "claim_ids": ["c1", "c2"]},
 {"need": "The model-level cost's basis: which task weighting cost_per_1k.<arm> blends, as a stated field.",
  "why": "cost_per_1k.<arm> matches neither the equal nor the case-weighted mean of the per-task costs, so the page cannot say what mix the headline cost reflects.",
  "workaround": "Method says the input does not state its weighting and that it is not a production forecast.",
  "claim_ids": []},
 {"need": "A count of judged behaviours on which an arm's interval sits clear of another arm's (a separation tally across dimensions).",
  "why": "'Below Atlas-M on most judged behaviours' had to be tallied by hand from 36 dot_interval rows; the editor's first-round count differed from mine (it named only cites for Open-70B).",
  "workaround": "Hand tally from the dot_interval values tables, stated as 'most' and by name, never as a typed count.",
  "claim_ids": ["c2"]},
]
g = json.load(open(P)); g += [{k: x[k] for k in ("need","why","workaround")} for x in new]
json.dump(g, open(P,"w"), indent=2)
for x in new: print(json.dumps({"action":"capability_gap", **x}))
