# Reasoning note: Kairo round 2

**The eval.** Production persona model ("September") against two candidates, 1017 and qwen3.8-flash, on one aspect, character adherence. The question allowed a candidate to be up to 15 points worse. 299 cases, three repeats each, a judge no person had checked, and four criteria set after the results were visible.

**Both sides, read first.**
- Against the candidates: each costs more per reply, and each paired cost gap is clear. qwen3.8-flash stays in character clearly less often.
- In their favour: nothing clear or likely, on any measure. Neither candidate is better on anything.
- Why they cost more: this snapshot splits no cost by source and names no provider, so the page can't say, and Method says the routing is unknown. One thing an arm did differently is recorded: 1017 spends less of its output reasoning than September (55% against 76%). The snapshot attaches that to 1017's cost contrast as well as its judged ones. At a matched budget 1017 would likely cost more, not less, so it points the call's way, and the cost claim says so.

**The trap.** The pipeline reads qwen3.8-flash as "no worse than the margin". True, and it is clearly worse, by an amount the margin happens to allow. Leading with the margin verdict would make a regression read as a pass. Size first, then the margin.

**Page one.**
- Headline: "Keep September: both candidates cost more for no gain in character." Cost leads: it settles the call, and the judge doesn't score it.
- The table compares both candidates with September on in-character rate and cost per reply.
- *Against them:* in-character rate: qwen3.8-flash is 7 points lower (clear). The margin allows a drop that size; it is still a drop.
- *Watch:* 1017 reasons less than September, which may explain part of its drop and of its cost. It sits beside both of 1017's readings, not in a page-level flag.
- *Next:* fix how off-lane asks are handled, then re-test.
- Caveats, each one clause on what would change the decision: the judge's scoring is unchecked, "which matters if a candidate in fact holds character better, making its cost a trade"; the aspect and control were chosen afterward, "which matters if another choice would have favoured a candidate". The late margin is checked, not open: the call holds at every margin.

**Claims under it.**
- The cost gaps, drawn as paired gaps against September, not each arm's level. Any percent beside them is read on the same paired basis. The caption says how many trials had a cost, and that the order holds if every missing one cost nothing.
- Where the loss lives: off-lane asks, the largest kind of listener message, carry about half of each candidate's loss, and they are September's weakest area too (66%). That turned a "keep" memo into one with a real next step.

**What I left out, and why.**
- Depth, pass^k and strata under 10 cases: the appendix.
- Latency: not comparable, because runs shared the machine. One line in Method.

**Next steps, each with what it settles.**
- Fix off-lane brush-offs in the directives: does that close most of the gap?
- Have people rate 20 replies: turns the judge caveat into evidence.
- Re-run 1017 at a matched reasoning budget: settles both its drop and its cost.
- Find out why qwen3.8-flash cost more than an earlier campaign found: reconciles a prior insight this run contradicts.

**What doesn't transfer.**
- The call rested on cost because the control cost less as served here *and* nothing favoured a candidate. Where a candidate is cheaper, the judged evidence decides, and the unchecked judge becomes the caveat that could reverse the call.
- Off-lane asks mattered because they were both the largest stratum and the control's weakest. A large stratum every arm handles well is not a lead.
- The late margin was checkable only because the call held at every margin. A late aspect or control can't be checked that way.
- The reasoning gap pointed the call's way. A caveat on the deciding evidence that points the other way can reverse the call, and then the report may be a diagnosis.
