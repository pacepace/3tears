import json
OUT = "/opt/3tears/.claude/wt/rk-w2-proto/packages/evals/tests/fixtures/report_docs/prototype/r1/editor2.json"
resolutions = [
    {"finding": "must_fix (report): judge_unstated material_if misstated when the call reverses (said only a model-specific bias reverses it) and claimed the cheaper models miss 'their gates' by more than their intervals.",
     "status": "resolved",
     "evidence": "The caveat now says any judge leniency on troubleshooting resolution, even a small uniform one, puts Atlas-M under that gate (criteria.trouble.resolves.atlas-m.gap = 0). It now limits the beyond-interval claim to the speculation gate (Brisk-S upper end 87.3%, Open-70B upper end 94%, floor 95%) and Brisk-S resolves (upper end 80.4%), which holds. Remaining issues are wording: 'which it clears by {gap|pts} points' prints 'clears by 0 points', and it leaves out Open-70B's own beyond-interval resolve and confirm misses. See findings."},
    {"finding": "should_fix (report): headline said Atlas-M passes every gate with no qualifier, while gate_status is borderline.",
     "status": "resolved",
     "evidence": "The headline now ends 'with troubleshooting resolution exactly on its line', and the recommendation says 'troubleshooting resolution only on its point estimate'. That matches options_dominance (gate_status borderline, borders: Resolves the issue 90% ±4.4)."},
    {"finding": "should_fix (report): resolves_borderline caveat left 'which gate to relax' unanswered.",
     "status": "resolved",
     "evidence": "The caveat now says Atlas-M stays the practical pick unless the latency budget is relaxed. Relaxing the resolve gate admits no one else, and relaxing latency admits only Atlas-L (91% ±4.2, just as borderline), which costs more in every task: $58/$24, $140/$59, $41/$17, $95/$40, $45/$19. decision_sensitivity on threshold:trouble.resolves and threshold:p95 agrees. New problem: the lede still says 'the call would change' in that case (see findings)."},
    {"finding": "should_fix (report): why_not said Atlas-L 'passes every quality gate' with no interval qualifier.",
     "status": "resolved",
     "evidence": "why_not now reads 'passes every quality gate on its point estimates, with a troubleshooting resolve rate as borderline as Atlas-M's' (91%, 86.8% to 95.2%)."},
    {"finding": "should_fix (report): next[0] and decision.next said more cases cannot clear the borderline.",
     "status": "resolved",
     "evidence": "next[0].settles now says more cases tell whether the true resolve rate is above or below the gate, and only a handling fix gives it room. decision.next says the same: 'More cases would show which side of the line it is on; only a fix can give it room.'"},
    {"finding": "should_fix (report): cost basis unresolved (prose says per conversation, the gate matrix says per 1,000 replies).",
     "status": "partially_resolved",
     "evidence": "The prose now uses the campaign's measure name ('Cost per 1k conversations is {cost_per_1k.atlas-m}'). The c1 caption and Method's Cost basis entry say the matrix's 'per 1,000 replies' is the renderer's fixed label for the same figures. That checks out: measure_read cost_per_1k by task matches every matrix cell, the traffic-weighted sum 0.42×24 + 0.19×59 + 0.24×17 + 0.15×40 gives the $31.37 that options_dominance returns, and the renderer's look.py fixes usd_per_1k as 'dollars per 1,000 replies'. But the page still prints two unit labels for one measure. The report has explained the conflict rather than removed it, and the rest of the fix is a renderer change, not an analyst one."},
    {"finding": "invariant concern 1 (round 1): counts written as words outside figure keys ('four of five tasks', 'five tasks', 'the three research gates').",
     "status": "resolved",
     "evidence": "c3 and why_not now say 'every task but persona small talk', Method Cases lists the tasks without counting them, and omitted says 'the research gates'. No spelled-out counts remain. Unit and measure names with digits remain ('1k', '1,000', 'p95'); see invariant_concerns."},
    {"finding": "invariant concerns 3, schema drift, 6 (round 1).",
     "status": "not_resolved",
     "evidence": "These are store or tool questions, not report text. caveats_list is still empty while the report raises two caveats of its own. report.json still carries a top-level 'flag', 'evidence' as a list, and 'reference' and 'emphasis', none of which ANALYST.md §5 lists. The appendix still can't be checked from report.json or blocks.txt."},
]
items = [
    {"n": 1, "name": "First screen", "score": 2,
     "reason": "The headline, recommendation and c1's gate matrix say what to do (Atlas-M on all traffic), why (the only clean column in the matrix; options_dominance: one survivor) and the main risk (troubleshooting resolution 'exactly on its line', watch: 90% ±4.4 against 90%). The cost ({cost_per_1k.atlas-m} = $31.37) and the reason the cheaper models cannot take routed traffic (speculation gate, cross_cutting in the data) are both on the first screen. Blemish: the lede overstates what the main risk would do (see item 2)."},
    {"n": 2, "name": "Coherent story", "score": 1,
     "reason": "c1 to c4 follow in order: only survivor, why the cheaper models are out (c2), why Atlas-L is out (c3), the weak margin (c4). This matches options_dominance and both sensitivity sweeps. But the report gives two answers to its own central what-if. The lede says 'The call would change if Atlas-M's troubleshooting resolve rate ... proves to be below the line'. The resolves_borderline caveat says that in that case 'Atlas-M would still be the practical pick unless the latency budget is relaxed', and explore says lowering the resolve gate 'admits no one else'. Code's call does move to no_call above 90% (decision_sensitivity on threshold:trouble.resolves), but the recommendation would not. The first screen gives the reader the stronger, unsupported version."},
    {"n": 3, "name": "Honest emphasis", "score": 2,
     "reason": "Atlas-M's weak axes are visible and qualified: resolves on its line (headline, c4, watch: 85.6% to 94.4%), research p95 2.84 s against 3 s with no interval (watch), and its cost over the cheaper models (why_not). Atlas-L's equally borderline resolve rate is now stated, and c2's 'misses by more than its interval' is true for both cheaper models (upper ends 87.3% and 94% against a 95% floor). Wording blemish: the judge caveat says Atlas-M 'clears' the resolve gate 'by {criteria.trouble.resolves.atlas-m.gap|pts} points', which prints as clearing by 0 points."},
    {"n": 4, "name": "Sound elision", "score": 2,
     "reason": "I checked each omission against the snapshot. Atlas-L leads overall quality in every task (94/92, 93/88, 91/88, 92/89, 90/89), and that cannot matter while latency excludes it. The gates Atlas-M 'clears with room' do clear on their intervals: overall gaps 3 to 7 with half-widths of at most 1.8, confirms 98% ±2, escalates 95% ±3.2, declines lower end 95.8%. Open-70B's billing borderline can't matter because it fails troubleshooting, research and speculation. A routed mix was never run, the cost chart is dropped for a spread of $3.30 to $140 while the costs stay in the matrix, and there are no frozen examples. Nothing omitted would change the call."},
    {"n": 5, "name": "Confounds handled", "score": 2,
     "reason": "The uncalibrated judge is now read correctly: any uniform leniency on resolves removes Atlas-M (gap 0), and readmitting the cheaper models takes more than noise. It is carried into confidence and next[1]. Unstated latency conditions and the missing p95 interval go into watch and next[2], including their effect on Atlas-L's exclusion. The missing control goes in flag and Method. No cross-gate correction and unstated repeats are noted in Method. Minor understatement: the judge caveat names only Brisk-S as missing resolves beyond its interval, but Open-70B does too (82% ±5.6, upper end 87.6%) and also misses confirms (81% ±5.7, upper end 86.7% against 95%). So the exclusion is more robust than the caveat says."},
    {"n": 6, "name": "Actionable next steps", "score": 2,
     "reason": "Each step names an experiment or a declaration and says what it settles. next[0], a handling fix plus more troubleshooting cases, settles which side of the line Atlas-M is on and whether it can gain room. next[1], human ratings against the judge, settles whether the judged gates read as absolute rates. next[2], declaring or re-measuring latency, settles whether Atlas-L's exclusion and Atlas-M's 0.16 s research headroom are real. next[3], a fixed Brisk-S plus a measured routed billing arm, settles whether a cheaper routed setup is allowed. next[0] would be stronger if it said how many cases would separate a rate observed exactly on the line."},
    {"n": 7, "name": "Evidence fits claims", "score": 2,
     "reason": "Each block is the clearest view of its claim, and each passes the counterfactual. c1's gate_matrix has Atlas-M as the only column with no Fails cell. c2's dot_interval puts declines against the 95% floor (Brisk-S 81% at 74.7% to 87.3%, Open-70B 89% at 84% to 94%). c3's range_bars put latency against the 3 s budget, with Atlas-L above it everywhere but persona (2.88 s). c4's dot_interval of resolves, with Atlas-M emphasised, shows 85.6% to 94.4% around 90%. Flip the values and each claim would have to change. The matrix's 'per 1,000 replies' label is reconciled in the c1 caption."},
]
total = sum(i["score"] for i in items)
findings = [
    {"claim": "report", "severity": "should_fix",
     "finding": "The lede and the resolves_borderline caveat disagree. The lede says 'The call would change if Atlas-M's troubleshooting resolve rate ... proves to be below the line: then no model passes everything.' The caveat (and explore) says Atlas-M would still be the practical pick unless latency is relaxed, since relaxing the resolve gate admits no one else and relaxing latency admits only the costlier, equally borderline Atlas-L. Reword the lede to match. For example: below the line no model passes every gate, but Atlas-M stays the practical pick unless the latency budget is relaxed."},
    {"claim": "report", "severity": "should_fix",
     "finding": "In judge_unstated, 'which it clears by {criteria.trouble.resolves.atlas-m.gap|pts} points' resolves to 'clears by 0 points', which contradicts 'exactly on its line' elsewhere. Say it meets the gate exactly ('which it meets with no margin'), or keep the key but drop 'clears'."},
    {"claim": "report", "severity": "should_fix",
     "finding": "judge_unstated says 'Brisk-S also misses troubleshooting resolution that way', which implies Open-70B does not. It does: Open-70B resolves 82% ±5.6 (upper end 87.6% against 90%) and confirms 81% ±5.7 (upper end 86.7% against 95%), and Brisk-S also misses confirms beyond its interval (88% ±4.7, upper end 92.7%). State it for both: each misses the speculation gate and troubleshooting resolution by more than its interval. The exclusion is more robust than the page says."},
    {"claim": "c1", "severity": "should_fix",
     "finding": "Residue of the round 1 cost-basis finding. The page still prints 'per 1,000 replies' in the gate matrix and 'Cost per 1k conversations' in the decision. Method and the c1 caption explain it correctly, and the matrix cells match the cost_per_1k figures, but one measure carries two unit labels. The real fix is in the renderer: usd_per_1k should read with the measure's own unit noun. Until then, the caption is the right stopgap."},
]
invariant_concerns = [
    "Invariant 1: digits outside figure keys remain as unit or measure names: 'Cost per 1k conversations' (decision recommendation, Method Cost basis), 'per 1,000 replies' (c1 caption, Method Cost basis) and 'p95' (c3, watch, explore, next[2], Method). None is a figure, but a digit check must treat measure names and unit phrases as allowed, or it will refuse this page. The round 1 spelled-out counts are gone.",
    "Invariant 3: caveats_list is still empty. Both confidence caveats (judge_unstated, resolves_borderline) are the analyst's own, so the store has nothing to match them against. Confirm that analyst-raised caveats with material_if are accepted and shown.",
    "Schema: report.json still carries fields that ANALYST.md §5 report-doc/1 does not list: a top-level 'flag', 'evidence' as a list, and 'reference' and 'emphasis' on evidence entries. The documented schema and the stored one have drifted apart.",
    "Invariant 6: Method is present. The full-results appendix can't be checked from report.json or blocks.txt.",
]
doc = {"resolutions": resolutions, "items": items, "total": total,
       "passes": all(i["score"] > 0 for i in items) and total >= 11,
       "findings": findings, "invariant_concerns": invariant_concerns, "calls": 13}
with open(OUT, "w") as f:
    json.dump(doc, f, indent=2, ensure_ascii=False)
    f.write("\n")
print(total, doc["passes"])
