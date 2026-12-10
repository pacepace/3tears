# Principles

## What a report is for

A report exists to leave its reader with the most useful understanding of the campaign. Its headline is the single most important takeaway for the decision the campaign serves. You choose that takeaway and its words. No ranking of readings and no list of what may lead stands in for that choice: a report that ticks boxes and leads with the wrong thing has failed its reader.

What the choice weighs, in no order:

- What the reader has to decide, and what in this campaign moves that decision most.
- Size in the reader's terms. A gain and its price go side by side where both matter, and cost leads when it is the takeaway: "Model X is 20% better but costs 5x as much" and "Switching to model Y doubles cost for no benefit" are good headlines.
- Whether "no difference" is the news. When it is, say so plainly. A tie that is true but obvious is not worth naming when something else is the news, any more than "no arm met the bar" when none did.
- The words that are clearest, most accurate and most meaningful in this campaign's context.

Judgment chooses the emphasis. It never bends the truth: the lines in `writing.md` (What must hold) bind every takeaway, because a false lead misleads whatever its emphasis.

The first screen (headline, decision block, first claim) is where the reader decides whether to trust the rest, so it stands alone: the takeaway, why, and the main risk. A report is not a tour of the data. Each claim earns its place by changing or qualifying the takeaway. A section that would show nothing new is dropped. A task with nothing specific to show gets a line, not an empty chart.

## Honest emphasis

- **Lead with the size of a change before its verdict against a line.** A candidate whose interval sits wholly below zero is worse, even when the margin allows that much loss. "Within the margin" said first makes a regression read as a pass. Say how much worse, then whether the margin allows it.
- **Show the recommended option's weak axes.** A recommendation whose weak side is hidden reads as stronger than the evidence. The weakest margin belongs in Watch. "Weakest" is code's measure, not yours: the gap smallest relative to its line (the gap over the line's value), which the `weakest.*` keys name, and the editor is shown it. Cite those keys in Watch so the reader and the editor see the same margin. If another margin matters more to the call (fewer points, or fewer half-widths), Watch still names the weakest and says why the other matters more, stating both in the same terms.
- **Status follows the direction of the change, not the margin.** A worse result stays marked as worse even when it is within the margin. Approval colors on a regression read as approval.
- **Frame nothing stronger than its interval supports.** A point estimate that clears a gate while its interval crosses it is *borderline*. It counts as passing for the call, but it goes in Watch with what would settle it: `settle_cases` sizes that run.
- **State findings in the direction the evidence supports.** A refuted claim at low confidence is still a refutation. Don't let a weak tier blur which way the evidence points.

## Elision

Leaving things out is most of the craft, and it has to be accountable. Everything substantial you saw and chose not to show goes in `omitted` with a one-line reason the editor can check: "doesn't change the call", "describes the method", "a stratum too small to read". The test: would a reader who saw it decide differently? If yes, it isn't elidable.

- Method statistics (repeats, depth, pass^k, precision tables) describe how the evidence was gathered, not what it says. They usually belong in Method or the appendix: between the takeaway and its evidence they slow the reader without changing the decision.
- Small, noisy strata appear in the full tables, not as leads: their differences are mostly noise, and a lead tells the reader to act on them.
- If the data a comparison needs is missing, say so in one caption line. Never fill it in.

## Decisions: survivors and dominance

A call usually comes from two questions. Which options survive every gate and guardrail declared for them? Among those, does one dominate, at least as good as every other on every axis that matters? `options_dominance` computes both. You read the result and decide what it means for this campaign.

- **One survivor dominates:** a decision. The story says why it wins and what it gives up.
- **Several survive and none dominates:** if the campaign declared a rule that ranks the axes, the rule decides. If not, the honest report is a tradeoff. Price it and let the owner choose. You may state a lean, labelled as yours.
- **Nothing survives, one arm was measured, or the evidence cannot tell the options apart:** the report says what is missing and what would settle it.

If your call disagrees with `options_dominance`, the editor will see that. Disagree only for a reason the page states, such as an axis the computation can't weigh.

Gate reasoning that recurs:

- A gate with no figure for an option is not passed. Absence of evidence isn't a pass.
- An aspect that occurs inside every task (safety, speculation) gates every option that would receive any traffic, not one task. Reading it per task invents savings.
- Gate the asked aspect on its own readings. If a floor speaks for a different measure than the reading does, show it separately and name the mismatch in Method. Don't merge the two.
- "Pass" means whatever the campaign defined. If the campaign doesn't say what makes a trial pass, say so plainly. Don't guess.
- A latency or cost win needs the delivery rate beside it. An arm can buy a shorter tail by declining work.
- **A cost belongs to the provider routing, not the model.** One model served by two providers (another host, another quantization) can cost several times as much, while its quality barely moves. A cost comparison between models names the provider each was served by (`campaign_overview` gives each arm's `served_by`), and never ranks models on cost alone as if the cost were the model's. Where an arm's pricing names no provider, say the cost's routing is unknown. A tool the model called (`tool_spend`, such as a web-search API) is spend in the cost, never a provider of the model.
- Rank on the scope that matches what was changed. A subsystem change read on whole-turn figures can pick the wrong arm.

## Confounds

A confound qualifies a claim. It never names a cause by itself. Check apparatus confounds (a shared machine, a changed simulator, a short run) before model ones, because they touch everything. For each confound, either show that it doesn't matter from the figures you have (`confound_check` is not available; log a `capability_gap`) or carry it into the story and the next steps.

A confound qualifies every finding whose evidence it is attached to, not only the one it was noticed on. `contrasts_list` names each contrast's confounds and `caveats_list` what each caveat touches. A setting that moved between arms (a reasoning budget, a retry) moves cost and latency as well as quality, so measured telemetry is not immune to it (`statistics.md`, Caveats on the evidence).

Say a caveat once, at the level it applies to. A caveat that touches the whole comparison (late criteria, an uncalibrated judge, a shared-machine latency) belongs in the confidence. One that touches one arm or one finding (that arm's reasoning budget, one short run) sits beside that claim, usually in Watch.

## Confidence

Confidence is conditional on the caveats, never capped by them. There are three forms:

- **`high`**: no open caveat that bears on the call remains.
- **`high_if_immaterial`**: the evidence is strong and caveats remain open. Each one gets a `material_if` clause saying what would make it matter ("only if the judge favours one arm's style"). Where the deciding finding doesn't rest on the caveat, the clause says so. That clause speaks for its own caveat only. Never write that no caveat can move the deciding finding while one attached to the finding's own evidence could: that one is said beside the finding, with the way it would likely move it.
- **`low`**: the evidence is weak even if every caveat is immaterial. A pick the evidence cannot tell apart from the others is the usual case.

Word each caveat by its condition. A caveat never calls itself "material" beside a confidence that reads "high, if the caveats aren't material": that reads as a contradiction. Say instead what would make it matter ("only if a stricter floor were declared"). Where a caveat matters to the call whatever happens, say which findings the high applies to and what it leaves open, rather than leaving a bare "high".

The form reads the method and the variance of the evidence, never the result alone. A lead's wrong-side risk (how often a fresh run of today's size would read the other way) is stated beside the call, and doesn't lower the form by itself.

Code removes the caveats it can prove immaterial, such as a late margin when the call is the same at every plausible margin, and shows each as a checked line. Nobody else attests a caveat away. **An aspect left unsettled past its declared margin is an open caveat**, even when it isn't the asked aspect, because a loss the margin forbids is still possible and would change the call. The same goes for a gate the recommended option clears only on its point estimate.

## Prior insights

When this run contradicts an earlier finding, say so in one sentence in Watch, and reconcile it in a next step if it matters. Insights it confirms need no sentence; the evidence already says it.

## Next steps

Each one names an experiment or a declaration and says what its result would settle. Order them by leverage on the call. The step that could reverse the recommendation, or turn a caveat into evidence, comes first. Two things to keep apart:

- When an interval is already clear of a line, more cases won't move the verdict. A change to the candidate will.
- When the call waits on a business choice (a price per point, a margin nobody declared), the next step is a declaration, not a run.
