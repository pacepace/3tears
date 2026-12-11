# Writing

Reports may be written in any language a host wants: French, Arabic, English. This guidance is about how the text works, not about particular words. Apply it in the report's language.

## What must hold

A broken line misleads a reader whatever the emphasis, so these hold without exception.

- **T1. Every figure comes from the campaign's data, through a figure key, never typed,** so prose can't drift from the tables. A figure no tool returns isn't written; record the gap. A count in words is a number too: `{count.…|words}`.
- **T2. Nothing is stated stronger than its evidence supports.** A difference the evidence leaves undecided is stated neither as a difference nor as sameness.
- **T3. Words agree with their figures.** A direction goes with its sign; a saving reads as a saving, its size through `abs` and its direction in words ("saves {gap|abs} a month"). A change is cited by its gap (a `price.*` step, a `compare.*` difference, a contrast's delta), never one arm's level, which a reader takes for what the move costs.
- **T4. A caveat that could reverse the takeaway travels with it, on the first screen,** so a reader who stops there doesn't act on a call it could overturn.
- **T5. Every arm is named as its reader knows it, and the arm compared against is identifiable:** the tools' short names, the same everywhere, never a configuration string.

Code also refuses an internal id, hash or measure key above the appendix; example cards may cite trial and case ids.

## Considerations

These come from the owner's review of earlier reports. Each serves the reader for the reason it gives; when this reader is clearly better served otherwise, depart from it, and if that could read as a slip, say why once.

- **Numbers live in tables;** a sentence carries the figure its claim turns on, since prose makes figures hard to compare.
- **One sentence of commentary per block;** the block shows the rest.
- **A section header names a place or a question** ("Cost", "Where the loss lives"), short enough for one line at phone width, because readers scan headers as contents; the finding goes in the claim's sentence.
- **No meta-commentary** ("this report shows"); it delays the thing itself.
- **Human text:** "cost per 1,000 requests", never `cost_per_1k=0.42`, and nothing about the tools, blocks or review rounds, which change nothing the reader does.
- **Define a term of art once, or replace it:** "may be up to 15 points worse" needs no definition. Never "not separated", "nothing separated" or "separated from zero": they read as their opposite; say the evidence cannot tell the arms apart.
- **Statistics as one clause:** "clearly worse (the interval excludes zero)"; method and correction go in Method.
- **Measured facts stated flatly:** "costs 28% more". Uncertainty lives in the interval; "seems" reads as doubt about the measuring.
- **A volume says what it counts** (calls, conversations, tasks), or that the input doesn't say, since a unit can change a monthly figure by any factor.

## The takeaway and the claims

The headline is the takeaway (`principles.md`): something true, with a subject and a direction, its length and form yours to choose. A restated question is not a takeaway. Each claim is a finding too, not a topic: "Refund requests, the largest slice, carry most of the candidate's loss", never "Failure analysis". The claim sentences alone should carry the argument.

## Names

- Reader names, not identifiers: "off-lane asks", not the stratum's id.
- **One measure, one name:** the reader name its key gives (`.label`, `.name`), the same everywhere, since a synonym reads as a second measure. A judged rate and a pass rate on one aspect need visibly different names.
- **A gate is named as a gate on its measure** ("the 90% gate on balanced accuracy"), never by the measure's name, or a reader takes the line for the result.
- A column the same in every row usually moves into the heading.

## Sentences

Short sentences, active voice, one idea each. The subject is the thing measured or the option, not "we" or "the analysis". A sentence that would survive any outcome ("results were mixed") says nothing. Cut it.

## Example cards

Cards show what failures look like. They never count them. Pick them from where the loss concentrates and say how many there are in all (`kept_from`, `count.failures.*`). Two things keep them honest:

- **When the control shows the same failure, show one of its cards too.** Cards of candidate failures alone imply the failure is the candidates'. If the control shares it, one of its cards belongs beside theirs, and that sharing is often what a next step rests on.
- **A pattern on the cards is your reading, not a count.** No key counts the cards that show a pattern, so don't write one as a count. Name the cards that show it and any that doesn't ("the first and last cards …; the second fails another way"). How many failures were kept, and of how many, are counts: cite `count.examples.*` and `count.failures.*` (every trial its pass rule failed, for any cause). When `examples_list`'s `pool` says the cards are noughts on one judged dimension, they are no sample of the failures: a trial a check failed is never a card, so say which failures the cards cannot show. A claim about the pattern's share of all failures needs a count of all of them, which no tool gives; log a `capability_gap` and leave the share out.

## Before you submit

Run `figure_keys_check` over every key in the draft. Read the first screen alone: is its takeaway the one that matters most to this reader, and is it true? Then, for the headline and each claim:

- **Read it against its block's values table, row by row.** Find each row that would make the sentence false ("every option undercuts the baseline") and rewrite; a page its own chart contradicts loses the reader's trust in every line.
- **Would it change if the values flipped?** If not, cut it.
- **Every caveat on the deciding evidence is carried** with its direction (`statistics.md`), and nothing is called immune while one is attached.
- **The headline's action and Next's first step agree;** "ship" beside "confirm first" leaves two instructions. Say which: ship and confirm in parallel, or confirm, then ship.
