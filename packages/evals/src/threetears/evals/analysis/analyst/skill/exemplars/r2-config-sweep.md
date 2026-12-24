# Reasoning note: query planner config sweep (synthetic reference r2)

**The eval.** An inner tool model that plans research calls. A full factorial grid: three models, three reasoning budgets (off, low, high) and retry on failure (none or one), so 18 configurations, with no control. 1,200 test cases graded by exact match against gold call sequences. Gates: pass rate at least 97% and p95 at most 600 ms. Volume is about 4 million calls a month.

**What I read first.**
- Exactly one configuration lands inside both gates: Brisk-S, low reasoning, one retry, at 97.1% and 513 ms.
- It clears the pass gate by 0.14 points. Its interval is about ±0.9.
- The levers show no sign of interacting. On every model a retry adds about two points for about 5% more cost. More reasoning adds accuracy and a lot of latency, which pushes Atlas-M and high-reasoning Brisk-S out of the budget.

**The trap.** "The only configuration in the box" sounds decisive, and the scatter makes it look so. But it is in the box on its point estimate, by less than a sixth of its interval, and it was chosen as the one of eighteen that crossed the line, which makes its estimate optimistic. A gate is cleared on the interval, never on a point. Reported as a clean win, a reader would lock it in.

**Page one.**
- Headline: "Use Brisk-S, low reasoning, one retry: it alone is inside both gates, by a sliver." The thin clearance is the size of the win, so it is in the headline as a size, not as a hedge after it.
- No table: the call compares no two configurations, since each is read against the two gates. The gate-space scatter is the first claim.
- *Why not the near misses:* the same configuration without retry passes 95.3%; high-reasoning Brisk-S passes 98.0% but takes 870 ms.
- *What a retry buys:* about two points of pass rate for about 5% more cost, on every model.
- *Watch:* multi-hop questions pass at 95.6%. The gate is overall, so it doesn't bind, but it is where the margin will come from.
- The one caveat: the pass gate is unsettled for the pick, "which matters if its true rate is under 97%", because then nothing passes both gates and the question becomes a trade between accuracy and latency.

**Claims under it.**
- The gate-space scatter: pass rate against p95 on a log axis (latency spans 18×), both gate lines, a path per model through its reasoning levels. All 18 options, both gates, and how close the pick sits to the edge.
- Lever effects with their intervals, because a complete grid makes average effects meaningful once you have checked the levers don't interact.
- What the retry fixes: about 70% of malformed calls, and barely any wrong arguments, now the largest remaining failure (mostly off-by-one date windows).

**What I left out, and why.**
- Extra-call efficiency in detail: overhead that doesn't change the call. One line and the full table.
- Every configuration's per-type figures. Six configurations within the budget, plus the most accurate for reference, carry the point.

**Next steps, each with what it settles.**
- Run 3,000 more cases on the pick: the interval narrows to about ±0.5, which settles the gate only if the true rate is half a point or more above 97%. A margin of 0.14 can't be settled by any affordable sample.
- Fix date-window arguments in the planner prompt or an argument normalizer: whether the largest remaining failure falls, which would widen the margin without spending latency. Worth more than more cases.

**What doesn't transfer.** Lever averages worked because the grid was complete and the levers showed no sign of interacting. On a sparse grid, or where the levers interact (see the classifier note), averages mislead. The lesson is to read the pick's clearance against its interval whenever one option is chosen out of many.
