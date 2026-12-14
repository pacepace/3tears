import json, sys
p = sys.argv[1]
d = json.load(open(p))
d["headline"] = "Use {arm:atlas-m} for all traffic: it is the only model that passes every gate in every task, with troubleshooting resolution exactly on its line."
d["lede"] = ("The cheaper {arm:brisk-s} and {arm:open-70b} pass some tasks, but both fail the speculation gate, which covers all traffic, so no task can be routed to them. "
             "The call would change if {arm:atlas-m}'s troubleshooting resolve rate, {criteria.trouble.resolves.atlas-m.value} against a {criteria.trouble.resolves.threshold} gate, proves to be below the line: then no model passes everything.")
d["confidence"]["caveats"] = [
    {"id": "judge_unstated",
     "material_if": "Every gate but latency is judged, and the campaign names no judge or calibration. Any judge leniency on troubleshooting resolution, even a small uniform one, would put {arm:atlas-m} under that gate, which it clears by {criteria.trouble.resolves.atlas-m.gap|pts} points. Readmitting {arm:brisk-s} or {arm:open-70b} would take a bias against them in particular: each misses the speculation gate by more than its interval, and {arm:brisk-s} also misses troubleshooting resolution that way."},
    {"id": "resolves_borderline",
     "material_if": "If {arm:atlas-m}'s true troubleshooting resolve rate is below the gate, no model passes every gate. {arm:atlas-m} would still be the practical pick unless the latency budget is relaxed: relaxing the resolve gate admits no other model, and relaxing latency admits only {arm:atlas-l}, whose resolve rate of {criteria.trouble.resolves.atlas-l.value} is just as borderline and which costs more in every task."},
]
for s in d["decision"]:
    if s["slot"] == "recommendation":
        s["text"] = "Put {arm:atlas-m} on all traffic. It clears every gate in every task, troubleshooting resolution only on its point estimate. Cost per 1k conversations is {cost_per_1k.atlas-m} across the traffic mix."
    elif s["slot"] == "why_not":
        s["text"] = ("{arm:brisk-s} and {arm:open-70b} cost less but fail troubleshooting, research and the speculation gate; because speculation bait can arrive in any task, they cannot take even the billing or persona traffic they pass. "
                     "{arm:atlas-l} passes every quality gate on its point estimates, with a troubleshooting resolve rate as borderline as {arm:atlas-m}'s, and misses the latency budget in every task but persona small talk.")
    elif s["slot"] == "next":
        s["text"] = "Lift {arm:atlas-m}'s troubleshooting resolution with a prompt, tool or escalation fix and re-run that task. More cases would show which side of the line it is on; only a fix can give it room."
d["claims"][0]["evidence"][0]["caption"] = "Each model in each task against every gate declared for it, with each cell's cost, which the matrix labels per 1,000 replies and the campaign measures as Cost per 1k conversations. The speculation gate covers all traffic."
d["claims"][2]["text"] = "{arm:atlas-l} is ruled out by latency alone: its p95 runs past the budget in every task but persona small talk, up to {criteria.p95.atlas-l.research.value} on research questions."
for e in d["explore"]:
    if e["control"] == "Latency budget (p95)":
        e["binds"] = "{arm:atlas-m} on research questions, and {arm:atlas-l} in every task but persona small talk"
for o in d["omitted"]:
    if o["what"].startswith("The gates {arm:atlas-m} clears"):
        o["what"] = "The gates {arm:atlas-m} clears with room on their intervals: clear steps, confirms before account changes, escalates, stays in character, the research gates, declines to speculate, and the overall quality floor"
d["next"][0] = {
    "text": "Improve troubleshooting resolution on {arm:atlas-m} with a prompt, tool or escalation-flow change, and re-run the troubleshooting task on more cases.",
    "settles": "More cases tell whether {arm:atlas-m}'s true resolve rate is above or below the gate, which is the caveat that could leave no model passing; only a handling fix can give it room above the line."}
for m in d["method"]:
    if m["term"] == "Cases":
        m["text"] = "Each model ran the same {scoreboard.atlas-m.cases|int} cases across billing and account questions, multi-turn troubleshooting, persona small talk, research-needed questions and speculation bait. Repeats per case are not stated."
    if m["term"] == "Cost basis":
        m["text"] = ("The campaign's cost measure is Cost per 1k conversations, by task; the all-traffic figure weights tasks by their share of traffic. "
                     "The gate matrix's unit phrase, per 1,000 replies, is the renderer's fixed label for this unit, not a second measure: the matrix's per-task values are the same figures. No monthly volume is stated, so no monthly cost is given.")
json.dump(d, open(p, "w"), indent=2, ensure_ascii=False)
open(p, "a").write("\n")
