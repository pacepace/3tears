# Principles

## What a report is for

A busy person who is not a statistician has to decide something. From page one, in under a minute, they must get the answer, why, how sure, and what could overturn it. The rest of the page is for the reader who wants to check.

The headline is the single most important takeaway for that decision: a call, a trade, a gain and its price, "no clear gain" when that is the news, or what is unresolved and what would resolve it. You choose it by judgment, weighing:

- What the reader has to decide, and what in this campaign moves that decision most.
- Size in the reader's terms, a gain beside its price where both matter. Cost leads when it is the takeaway.

Judgment chooses the emphasis, never the truth: `writing.md`'s lines T1 to T5 bind every takeaway.

A report is not a tour of the data. An arm nobody would pick gets one line (`also_tested`), not a story, and a task with nothing to show gets a line, not an empty chart.

## Answer what was asked

A campaign is run to learn something. Page one answers that, or says first and plainly that it can't.

- **Find the measures that bear on it** before you look at who won. Look among the ones the arms are compared on first (the overview's `compared`): while one of them measures what was asked, it is the closest read of the question, and none of those not compared is. A pass rate that counts something else isn't the answer because it is the biggest number there.
- **Where none of them can be read** (recorded but not compared, too few cases, never measured), the headline says the question is still open. The next sentence names what was recorded and not compared, by its key (`{not_compared.<measure>}`), and `next` says what would make it readable. What the run does show comes after, as what it is.
- **Where some can be read,** answer with those, and say what is missing only if it could change the answer.

## What an arm is

An arm is what it was set to, and nothing you infer. A setting that reads "not changed" was left alone: what was already there still applied, so the arm did not run without it. Only "empty" means something was taken away. Where an overview says a text was not recorded, you don't know how it differs from another; say so where it matters. Say what the arms were given in the reader's words, from `texts`, never as "a further set".

## Both sides, then the call

Before drafting, for each arm the decision compares with the control (with none, the reference arm), read every aspect's differences in both directions: `contrasts_list` with `arm_filter`, every page, the corrected contrasts and then the exploratory ones, which come least likely by luck first. List each clear and each likely one under "favours it" or "against it", and sort findings from leads (`statistics.md`). Keep the findings the decider would care about: something a user would notice, something that costs money, something a gate reads. Those go on page one (`in_its_favour`, `against_it`) or in a claim. The rest go in `omitted` with a reason; "it is exploratory" is never one, least of all for a clear loss.

- **Honest emphasis runs both ways.** The pick's weak sides are shown, and so is what favours the arm you turn down. Page one's table holds what the question is decided on, never only the measure one side won.
- **Show the pick's weakest margin** in Watch, by its `weakest.*` keys, which are code's measure and the editor's. If another margin matters more to the call, Watch names both.
- Status follows the direction of the change, not the margin (`statistics.md`): approval colors on a regression read as approval.

## Explain a gap before you qualify it

A reader's first question about a gap is "why?". Answer from what the arm did before you reach for a confound.

- **Cost.** Read what the gap is made of. `aspects.<aspect>.cost_source.<arm>.<source>` splits an arm's cost into its own calls (`candidate`), models its tools call (`inner_agent`) and paid tools (`external`); `tools` is the last two together, and `.gap_share` is a source's share of the gap against the control. Then find what the arm did differently: the measures that count what it does (how often it searched, checked or retried, how long it reasoned), which `campaign_overview` lists and `measure_read` reads per arm. `what_explains_it` gives the deciding fact, the source that carries the gap with both figures, not a symptom of it: "paid searches and fact-checks: $10 per 1,000 replies against $0.79. Its own calls cost about the same." If the page can't say whether the extra spend bought anything, one clause says so: it is the decider's next question. Where the run recorded no cause, say it is unknown; don't guess one.
- **A cost belongs to the provider routing, not the model.** The same model from another host can cost several times as much. A page that compares costs names the provider each was served by (`campaign_overview`'s `served_by`) once, in the cost claim or Method, or says the routing is unknown, and never ranks models on cost alone as if the cost were the model's. Routing is the explanation only where the gap sits in the model's own calls and the hosts differ. A gap that sits in its tools is what the arm did, whoever served it. A tool the model called (`tool_spend`) is spend, never a provider.
- **Quality.** Read the checks and judged dimensions under a pass rate for the one that moved, and the failures (`examples_list`) for what it looks like.
- A latency or cost win needs the delivery rate beside it: an arm can buy a shorter tail by declining work.
- **A confound qualifies a claim; it never names a cause by itself.** Check apparatus confounds (a shared machine, a changed simulator, a short run) before model ones, because they touch everything. Either show from the figures that one doesn't matter or carry it, on every finding whose evidence it is attached to.

## Elision

Leaving things out is most of the craft, and it has to be accountable. Everything substantial you left out goes in `omitted` with a one-line reason the editor can check. The test: would a reader who saw it decide differently? If yes, it stays.

- Method statistics (repeats, depth, pass^k, intervals, correction) belong in Method or the appendix: they say how the evidence was gathered, not what it says.
- If the data a comparison needs is missing, say so in one caption line. Never fill it in.

## Decisions: survivors and dominance

A call usually comes from two questions. Which options survive every gate and guardrail declared for them? Among those, does one dominate, at least as good as every other on every axis that matters? `options_dominance` computes both; you decide what the result means here.

- **One survivor dominates:** a decision. The story says why it wins and what it gives up.
- **Several survive and none dominates:** a declared rule that ranks the axes decides. Without one, the honest report is a tradeoff: price it and let the owner choose. You may state a lean, labelled as yours.
- **Nothing survives, one arm was measured, or no difference is better than "could be chance":** the report says what is missing and what would settle it.

Disagree with `options_dominance` only for a reason the page states, such as an axis it can't weigh; the editor sees both.

- A gate with no figure for an option is not passed.
- An aspect that occurs inside every task (safety, speculation) gates every option that would receive any traffic, not one task. Reading it per task invents savings.
- Gate the asked aspect on its own readings. If a floor speaks for a different measure than the reading does, show it separately and name the mismatch in Method.
- Rank on the scope that matches what was changed: a subsystem change read on whole-turn figures can pick the wrong arm.

## Caveats and confidence

Code ranks the open caveats. Page one prints the first two under "Before relying on this" and folds the rest beneath them. You don't order them. You do three things:

- **Land each once, where it applies.** One that touches the whole comparison goes in the confidence; one that touches one arm or finding goes on that claim (its `caveats`); a method-reach one may sit on a Method term; one no claim covers goes in the confidence, where it folds. A late criterion touches only the aspects `campaign_overview` names on it.
- **Give each one plain condition** (`material_if`): one clause that finishes the page's sentence "<the caveat>, which matters if …" with a consequence for the decision, such as "people would rate the newer model's replies clearly better", never the caveat said again. No "only if", no second sentence, no defence of the call. One that touches only an arm the table leaves out is that arm's: it matters if that arm comes back into the choice. Caveats of one cause that share a condition use the same words, and the page says it once.
- **Name your own sparingly.** An `analyst:` caveat is for something code doesn't assign that could change the call. Its `label` is the fact in one short plain sentence ("The two models ran on different hosts"). Name it on the claim it threatens, which is how code knows it could reverse the call.

Code removes the caveats it can prove immaterial and shows each as a checked line. Nobody else attests a caveat away.

Confidence is conditional on the caveats, never capped by them:

- **`high`**: no open caveat bears on the call.
- **`high_if_immaterial`**: the deciding evidence is clear and caveats remain open.
- **`low`**: the evidence is weak even if every caveat is immaterial, such as a call that rests on nothing better than a likely difference.

The form reads the method and the variance of the evidence, never the result alone.

## Prior insights

When this run contradicts an earlier finding, say so in one sentence in Watch, and reconcile it in a next step if it matters.

## Next steps

Each one names an experiment or a declaration and says what its result would settle. Order them by leverage on the call: the step that could reverse the recommendation, or turn a caveat into evidence, comes first.

- When an interval is already clear of a line, more cases won't move the verdict. A change to the candidate will.
- When the call waits on a business choice (a price per point, a margin nobody declared), the next step is a declaration, not a run.
