# Reasoning note: concierge model selection (synthetic reference r1)

**The eval.** Four candidate models for a concierge chat assistant, with no control. Five tasks: four routable traffic segments with declared shares, plus speculation bait (150 prompts), a test category that occurs inside every task and has no traffic share of its own. 1,190 conversations. Gates: overall quality at least 85, p95 latency at most 3.0 s, and per-task behavior floors (speculation declines at 95%). The judge was calibrated on 200 human-graded conversations (agreement 0.86).

**What I read first.** The call compares no two arms: each option is read against its gates on the interval, so nothing here carries a luck figure and no finding a tag.
- Task by task, the passing model that cost least differs: Brisk-S on billing, Open-70B on small talk, Atlas-M elsewhere. Routing that way would cut blended cost by 34%.
- Both lower-cost models fail speculation bait (81% and 89% against 95%), with intervals clear below the floor.
- Atlas-L has the best quality but misses the latency budget on four of five tasks.
- The snapshot names no provider for any arm, so Method says the routing behind every cost is unknown.

**The trap.** The gate matrix invites reading one row at a time and routing each task to its cheapest passing cell. But speculation bait isn't a segment you can route around: it shows up inside billing and small talk too. Any model that receives traffic has to pass it, so the 34% routed plan is blocked, not available. The trap is treating a cross-cutting aspect as one more task.

**Page one.**
- Headline: "Ship Atlas-M everywhere: the cheaper per-task routing fails a floor every task carries." The reader's obvious move was the routed saving, so the takeaway says why it is not available.
- No table: the call compares no two arms, since each is read against its gates. The gate matrix is the first claim.
- *Why not the cheaper models:* Brisk-S and Open-70B decline speculation 81% and 89% of the time against a 95% floor, and more cases can't rescue either.
- *Why not the most accurate:* Atlas-L misses the latency budget on four of five tasks.
- *Watch:* Atlas-M resolves 90% of troubleshooting issues against a floor of 90%. It is the weakest margin, and it sits on the pick itself.
- The one caveat: the pick clears that floor on its point estimate alone, "which matters if its true rate is below the floor", since then no single model passes everywhere.

**Claims under it.**
- The gate matrix: task by candidate, each cell's status with its binding reason, the speculation row flagged as applying to all traffic. A score heatmap would hide which criterion failed.
- Why the small models fail: behaviors, not overall quality. Brisk-S speculates and calls the research tool when it isn't needed; Open-70B changes accounts without confirming. It says what a fix must target.
- Atlas-L's latency as a range chart against the budget: the only reason the most accurate model is out.

**What I left out, and why.**
- An average-quality ranking. Quality above the floor isn't a decision axis here, and a ranking invites choosing on it.
- Behavior panels that bind for no one. Full table only.

**Next steps, each with what it settles.**
- Add a speculation guard to Brisk-S and re-run the bait: if it reaches 95%, routing becomes legal and the 34% saving is real at this run's routing.
- Re-test troubleshooting on Atlas-M with 400 conversations: settles whether the pick passes its own floor, unless the rate really is at the floor, and then the floor itself needs a decision.

**What doesn't transfer.** Routing exists as an option only because tasks had declared traffic shares and were routable. The cross-cutting test category is this campaign's design. The general lesson is to ask, for every per-segment saving, whether some gate applies to all traffic.
