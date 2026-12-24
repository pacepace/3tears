# Principles

## What a report is for

A report exists to leave its reader with the most useful understanding of the campaign. Its headline is the single most important takeaway for the decision the campaign serves: a call, a trade, a gain and its price, "no difference" when that is the news, or what is unresolved and what would resolve it. You choose it and its words. No ranking and no list of what may lead stands in for that choice; a page that ticks boxes and leads with the wrong thing has failed its reader.

The choice weighs, in no order:

- What the reader has to decide, and what in this campaign moves that decision most.
- Size in the reader's terms, a gain beside its price where both matter. Cost leads when it is the takeaway: "Model X is 20% better but costs 5x as much" and "Switching to model Y doubles cost for no benefit" (where the evidence shows no benefit, not only fails to show one).
- Whether "no difference" is the news. Then say so plainly. A tie that is true but obvious is not worth naming when something else is the news.
- The words that are clearest and most accurate in this campaign's context.

Judgment chooses the emphasis, never the truth: `writing.md`'s lines T1 to T5 bind every takeaway.

The first screen (headline, decision block, first claim) must stand alone: the takeaway, why, and the main risk. A report is not a tour of the data. Each claim earns its place by changing or qualifying the takeaway; a section that would show nothing new is dropped, and a task with nothing to show gets a line, not an empty chart.

## Honest emphasis

- **Size before the verdict against a line.** "Within the margin" said first makes a clear regression read as a pass (`statistics.md`). Say how much worse, then whether the margin allows it.
- **Show the recommended option's weak axes.** A hidden weak side reads as stronger than the evidence. The weakest margin belongs in Watch, cited by its `weakest.*` keys: "weakest" is code's measure (the gap over the line's value), and the editor sees the same one. If another margin matters more to the call, Watch names both, in the same terms, and says why.
- **Status follows the direction of the change, not the margin.** Approval colors on a regression read as approval.
- **Borderline is said as borderline.** A point estimate that clears a gate while its interval crosses it counts as passing for the call, and goes in Watch with what would settle it (`settle_cases` sizes that run).
- **State findings in the direction the evidence supports.** A refuted claim at low confidence is still a refutation. Don't let a weak tier blur which way the evidence points.

## Elision

Leaving things out is most of the craft, and it has to be accountable. Everything substantial you saw and left out goes in `omitted` with a one-line reason the editor can check. The test: would a reader who saw it decide differently? If yes, it stays.

- Method statistics (repeats, depth, pass^k, precision tables) usually belong in Method or the appendix: they say how the evidence was gathered, not what it says.
- Small, noisy strata stay in the full tables, not the leads: a lead tells the reader to act on noise.
- If the data a comparison needs is missing, say so in one caption line. Never fill it in.

## Decisions: survivors and dominance

A call usually comes from two questions. Which options survive every gate and guardrail declared for them? Among those, does one dominate, at least as good as every other on every axis that matters? `options_dominance` computes both. You read the result and decide what it means for this campaign.

- **One survivor dominates:** a decision. The story says why it wins and what it gives up.
- **Several survive and none dominates:** if the campaign declared a rule that ranks the axes, the rule decides. If not, the honest report is a tradeoff. Price it and let the owner choose. You may state a lean, labelled as yours.
- **Nothing survives, one arm was measured, or the evidence cannot tell the options apart:** the report says what is missing and what would settle it.

Disagree with `options_dominance` only for a reason the page states, such as an axis it can't weigh; the editor sees both.

Gate reasoning that recurs:

- A gate with no figure for an option is not passed. Absence of evidence isn't a pass.
- An aspect that occurs inside every task (safety, speculation) gates every option that would receive any traffic, not one task. Reading it per task invents savings.
- Gate the asked aspect on its own readings. If a floor speaks for a different measure than the reading does, show it separately and name the mismatch in Method. Don't merge the two.
- "Pass" means whatever the campaign defined. If the campaign doesn't say what makes a trial pass, say so plainly. Don't guess.
- A latency or cost win needs the delivery rate beside it. An arm can buy a shorter tail by declining work.
- **A cost belongs to the provider routing, not the model.** The same model from another host or quantization can cost several times as much at the same quality. A cost comparison names the provider each was served by (`campaign_overview`'s `served_by`), or says the routing is unknown, and never ranks models on cost alone as if the cost were the model's. A tool the model called (`tool_spend`) is spend, never a provider.
- Rank on the scope that matches what was changed. A subsystem change read on whole-turn figures can pick the wrong arm.

## Confounds

A confound qualifies a claim. It never names a cause by itself. Check apparatus confounds (a shared machine, a changed simulator, a short run) before model ones, because they touch everything. For each confound, either show that it doesn't matter from the figures you have (`confound_check` is not available; log a `capability_gap`) or carry it into the story and the next steps.

A confound qualifies every finding whose evidence it is attached to (`contrasts_list`, `caveats_list`), not only the one it was noticed on. A setting that moved between arms (a reasoning budget, a retry) moves cost and latency too, so measured telemetry is not immune (`statistics.md`).

Say a caveat once, at the level it applies to, because one caveat in three places reads as three problems. One that touches the whole comparison (late criteria, an uncalibrated judge) belongs in the confidence; one that touches one arm or finding sits beside that claim, usually in Watch. The one that could reverse the takeaway also travels with it (T4).

## Confidence

Confidence is conditional on the caveats, never capped by them. There are three forms:

- **`high`**: no open caveat that bears on the call remains.
- **`high_if_immaterial`**: the evidence is strong and caveats remain open, each with a `material_if` clause saying what would make it matter ("only if the judge favours one arm's style"), or that the deciding finding doesn't rest on it. A clause speaks for its own caveat only: one attached to the deciding finding's own evidence is said beside the finding, with the way it would likely move it.
- **`low`**: the evidence is weak even if every caveat is immaterial. A pick the evidence cannot tell apart from the others is the usual case.

Word each caveat by its condition ("only if a stricter floor were declared"), never as "material" beside a confidence that reads "high, if the caveats aren't material", which reads as a contradiction. Where a caveat matters to the call whatever happens, say which findings the high applies to and what it leaves open, rather than leaving a bare "high".

The form reads the method and the variance of the evidence, never the result alone. A lead's wrong-side risk (how often a fresh run of today's size would read the other way) is stated beside the call, and doesn't lower the form by itself.

Code removes the caveats it can prove immaterial, such as a late margin when the call is the same at every plausible margin, and shows each as a checked line. Nobody else attests a caveat away. **An aspect left unsettled past its declared margin is an open caveat**, even when it isn't the asked aspect, because a loss the margin forbids is still possible and would change the call. The same goes for a gate the recommended option clears only on its point estimate.

## Prior insights

When this run contradicts an earlier finding, say so in one sentence in Watch, and reconcile it in a next step if it matters. Insights it confirms need no sentence; the evidence already says it.

## Next steps

Each one names an experiment or a declaration and says what its result would settle. Order them by leverage on the call. The step that could reverse the recommendation, or turn a caveat into evidence, comes first. Two things to keep apart:

- When an interval is already clear of a line, more cases won't move the verdict. A change to the candidate will.
- When the call waits on a business choice (a price per point, a margin nobody declared), the next step is a declaration, not a run.
