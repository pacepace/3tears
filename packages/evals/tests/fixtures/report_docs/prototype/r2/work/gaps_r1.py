import json, sys
new = [
 {"need": "Cost per query from a per-call cost measure: cost_per_1k times calls_per_task, and cost_per_month on that basis",
  "why": "The cost measure is named per 1k calls, the volume carries no unit, and cost_per_month multiplies them as if both counted queries; the editor flagged a possible understatement by the calls per task",
  "workaround": "Method states the basis question and cites the pick's calls per task; the order of the gate passers was checked by hand on both bases, so no derived figure is typed", "claim_ids": ["c3"]},
 {"need": "gate_scatter point labels that stay reader names when every configuration is drawn (names print for a six-arm filter, ids for all eighteen)",
  "why": "The lead two-gate view could not show the whole sweep without internal ids above the appendix",
  "workaround": "The lattice carries all configurations by name; the scatter is filtered to the Brisk-S row, which holds the corner, and the full scatter is in omitted", "claim_ids": ["c1"]},
 {"need": "An interval on p95 latency, and a production-load latency reading beside the harness figure",
  "why": "The pick's latency headroom is one harness p95 with no interval; whether it survives production load can't be read",
  "workaround": "Carried as an open caveat with its material_if, and a next step to measure p95 under load", "claim_ids": ["c2"]},
 {"need": "More than one frozen failure per arm and query type (the examples pool holds at most one per aspect, arm and stratum)",
  "why": "The multi-hop directive in next steps rests on whether the collapsed-chain failure is a pattern, and one card can't show that",
  "workaround": "The next step first reads a sample of the pick's multi-hop failures; the claim says the pattern rests on one frozen failure", "claim_ids": ["c4"]},
]
old = json.load(open(sys.argv[1]))
json.dump(old + [{k: g[k] for k in ("need", "why", "workaround")} for g in new], open(sys.argv[1], "w"), indent=2)
for g in new:
    print(json.dumps({"action": "capability_gap", "snapshot_id": "report-snapshot:63a919af219402797043b284fa0088d7", **g}))
