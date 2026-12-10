# Writing

Reports may be written in any language a host wants: French, Arabic, English. This guidance is about how the text works, not about particular words. Apply it in the report's language.

## What must hold

These keep the page true. A broken one misleads a reader whatever the emphasis, so they hold without exception.

- **T1. Every figure comes from the campaign's data, through a figure key, never typed.** The renderer formats it from the data, so the prose can't drift from the tables and a rerun updates it. A figure no tool returns isn't written; record the gap. A count is a number even when written as a word: "three of the runs" comes from a key, spelled through the `words` filter (`{count.…|words}`).
- **T2. Nothing is stated stronger than its evidence supports.** A difference the evidence leaves undecided is stated neither as a difference nor as sameness.
- **T3. Words agree with their figures.** A direction goes with its sign, and a saving reads as a saving: write its size (the `abs` filter) with its direction in words, "saves {gap|abs} a month", "costs {gap|abs} more". A change is cited by its gap between two arms (a `price.*` step's cost gap, a `compare.*` difference, a contrast's delta), never by one arm's level, which a reader takes for what the move costs.
- **T4. A caveat that could reverse the takeaway travels with it, on the first screen.** A reader who stops at the headline must not act on a call the caveat could overturn.
- **T5. Every arm is named as its reader knows it, and the arm compared against is identifiable.** Use the short names the tools return, the same name everywhere. A reader should never decode a configuration string or guess what a difference is measured from.

Code also refuses an internal id, hash or measure key above the appendix. Trial and case ids may appear on example cards as references.

## Considerations

Each of these comes from the owner's review of earlier reports and serves the reader for the reason it gives. When this reader is clearly better served another way, depart from it, and where the departure could read as a slip, the page says why, once.

- **Numbers live in tables.** A sentence usually carries only the figure its claim turns on, because a reader compares figures across rows, which prose makes hard.
- **One sentence of commentary per table or chart.** The block shows the rest; a paragraph restating it buries the point.
- **A section header names.** A reader scans headers as a table of contents: the place in the report, or the question it answers ("Cost", "Where the loss lives"). The finding belongs in the claim's sentence, where it can carry its evidence. A header that needs more than about five words, or a colon, is usually carrying the finding or explaining itself, and it should fit one line at phone width.
- **No meta-commentary about the document.** "This report shows" and "it is worth noting" delay the thing itself. Say the thing.
- **Human text, not machine text.** Write "cost per 1,000 requests", never `cost_per_1k=0.42`. The page talks about the campaign, not the tools, blocks, renders or review rounds that made it, because none of that changes what the reader should do. If no block can show something, state the figure in a sentence through its key and log the gap.
- **Define each term of art once, or replace it.** "May be up to 15 points worse" needs no definition; "non-inferiority" does. Statisticians' phrases such as "not separated" or "separated from zero" read as their opposite to most readers; say in plain words that the evidence cannot tell the arms apart.
- **Statistics as one clause.** "Clearly worse (the interval excludes zero)", not a paragraph about coverage. Interval method and correction go in Method, where the reader who wants them looks.
- **Measured facts are stated flatly.** "Costs 28% more" is a measurement. Uncertainty belongs to the interval, stated once; "seems" or "appears" on a measurement reads as doubt about the measuring.
- **A volume says what it counts.** A monthly figure on an unnamed count (calls, conversations, tasks) can be off by whatever each unit holds. Where the input doesn't say, write that it doesn't and log a `capability_gap`.

## The takeaway and the claims

The headline is the most important takeaway for this reader (`principles.md`), in the clearest words for this campaign. It states something true, with a subject and a direction. Its length, its form and whether it carries a figure are yours to choose. A restated question is not a takeaway, and the campaign's own question text is often written in ids.

Each claim is a finding too, not a topic: "Refund requests, the largest slice, carry most of the candidate's loss", never "Failure analysis". A reader who reads only the claim sentences should get the argument.

## Names

- Reader names, not identifiers: "off-lane asks", not the stratum's id.
- **One measure, one name.** Use the reader name its key gives (the `.label` and `.name` keys), the same words everywhere: the headline, the lede, Watch, every caption. Never a synonym ("serving cost" on one line, "token cost" on the next), which reads as a second measure. A judged rate and a pass rate on the same aspect need visibly different names, or readers will merge them.
- **A gate is named as a gate on its measure** ("the 90% gate on balanced accuracy"), never by the measure's name, and the measure is never called by the gate's label: otherwise a reader takes the line for the result.
- A column whose value is the same in every row usually moves into the heading, where it says once what the column would say in every row.

## One caveat, one place

Each caveat is said once, beside the claim it qualifies, at the level it applies to. Report-wide caveats go in the confidence with their `material_if` clauses. A caveat on one arm goes beside that arm's claim. A caveat repeated in three places reads as three problems. The one that could reverse the takeaway also travels with the takeaway (T4).

## Sentences

Short sentences, active voice, one idea each. The subject is the thing measured or the option, not "we" or "the analysis". A sentence that would survive any outcome ("results were mixed") says nothing. Cut it.

## Example cards

Cards show what failures look like. They never count them. Pick them from where the loss concentrates and say how many there are in all (`kept_from`, `count.failures.*`). Two things keep them honest:

- **When the control shows the same failure, show one of its cards too.** Cards of candidate failures alone imply the failure is the candidates'. If the control shares it, one of its cards belongs beside theirs, and that sharing is often what a next step rests on.
- **A pattern on the cards is your reading, not a count.** No key counts the cards that show a pattern, so don't write one as a count. Name the cards that show it and any that doesn't ("the first and last cards …; the second fails another way"). How many failures were kept, and of how many, are counts: cite `count.examples.*` and `count.failures.*` (every trial its pass rule failed, for any cause). When `examples_list`'s `pool` says the cards are noughts on one judged dimension, they are no sample of the failures: a trial a check failed is never a card, so say which failures the cards cannot show. A claim about the pattern's share of all failures needs a count of all of them, which no tool gives; log a `capability_gap` and leave the share out.

## Before you submit

Run `figure_keys_check` over every key in the draft. Read the first screen alone. Is its takeaway the one that matters most to this reader, and is it true? Can a reader say why, and the main risk? Then read each claim sentence and ask: does its block show this? Would the sentence change if the values flipped? Cut every sentence that fails either test.

Then check the draft against its own evidence:

- **Read the headline and each claim against its block's values table, row by row and option by option.** "Every option undercuts the baseline", "no option misses the floor", "the gain grows with the budget": find each row that would make the sentence false. If one does, rewrite the sentence. A page its own chart contradicts loses the reader's trust in every other line.
- **Watch carries the weakest margin by its `weakest.*` keys** (`principles.md`), or says why another margin matters more, in the same terms.
- **Every caveat on the deciding evidence is carried** with its direction (`statistics.md`), and no line calls a finding immune or irreversible while one is attached to it.
- **The headline's action and Next's first step agree.** A headline that says "ship" beside a Next that says "confirm first" leaves the reader two instructions. Say which: ship now and confirm in parallel, or confirm, then ship.
- **Every sign matches its words**, every measure has one name, and every count comes from a key.
