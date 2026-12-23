# Reasoning note: turn router classifier (synthetic reference r3)

**The eval.** A classifier that labels each user turn by complexity (simple, medium, complex) and domain (science, conversational, news). Three models by three prompts (zero-shot, few-shot, rubric with reasoning): nine configurations, no control. 48,210 human-labelled turns in a 3 × 3 target matrix. A turn is correct only if both labels match. Gates: balanced accuracy (cells weighted equally) at least 90%, every cell at least 80%, p95 at most 250 ms. Volume is 30 million turns a month.

**What I read first.**
- Nano-XS with few-shot cost about a twenty-first of anything that passes, with 90.1% balanced and 92.0% traffic-weighted accuracy. It fails one cell: complex news at 76.7%.
- Complex news is the weakest cell for every configuration.
- The best prompt depends on the model. The rubric prompt helps Atlas-M and Brisk-S, and costs Nano-XS six points against few-shot.
- The snapshot names no provider for any configuration, so Method says the routing behind every cost is unknown.

**The trap.** The overall number. Simple conversational turns are almost a third of the corpus, so a traffic-weighted average hides the cell that rules Nano-XS out. Lead with overall accuracy and the lowest-cost configuration looks like the answer. A second trap: describing the prompt as a main effect ("few-shot helps"). Averaged over models that would be true, and wrong for Nano-XS.

**Page one.**
- Headline: "Use Brisk-S with the few-shot prompt: the cheapest here that holds every cell."
- No table: the call compares no two configurations, since each is read against its cells' targets, so no luck figure and no tags. Labels are human-adjudicated, so there is no judge caveat. Confidence is high.
- *Why not the cheapest:* Nano-XS with few-shot gets complex news right 76.7% of the time against a floor of 80%.
- *Why not the most accurate:* they miss the latency budget.
- *Watch:* the nearest line isn't the weakest cell. The pick's balanced accuracy is 90.7% against a 90% floor; complex news clears its floor by about 2.9 points. Both are named, the overall first.

**Claims under it.**
- The model × prompt lattice, with cost, latency and gate status per tile: the pick, the interaction, and why the more accurate options are out, in one grid.
- Target-matrix heatmaps for the pick, the lower-cost alternative and the most accurate, so the reader sees the cell that decides.
- The pick's errors: almost every complexity error is off by one step, and domain errors are rare. It says what to fix.

**What I looked for and found.** Whether the labels are solid. Annotators agreed less on complexity (κ 0.78) than on domain (κ 0.91). The pick's main error type is exactly where humans disagree, so part of it is label ambiguity. The effect is similar for every configuration, so the ranking holds. Absolute cell accuracy may be understated, which goes in Method.

**What I left out, and why.**
- Macro F1: a third summary of the same errors. Full table only.
- The traffic-weighted view, except as an explore control. The campaign declared balanced accuracy, and showing both up top would invite choosing the weighting after seeing the results.

**Next steps, each with what it settles.**
- Add complex-news examples to the few-shot set and re-run: whether the hardest cell can lift, and whether Nano-XS few-shot, which needs about 3.3 points there, becomes the pick at a fraction of this run's cost.
- Re-adjudicate a sample of medium/complex disagreements: how much of the main error type is label noise.

**What doesn't transfer.** The cell floor and balanced weighting were declared here. Without them, the honest report would have to choose a weighting and say why. The interaction was large enough to change Nano-XS's best prompt. Elsewhere, check before averaging.
