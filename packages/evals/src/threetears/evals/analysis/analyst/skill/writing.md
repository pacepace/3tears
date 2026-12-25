# Writing

Reports may be written in any language a host wants. This guidance is about how the text works, not about particular words. Apply it in the report's language.

## What must hold

A broken line misleads a reader whatever the emphasis, so these hold without exception.

- **T1. Every figure comes from the campaign's data, through a figure key, never typed,** so prose can't drift from the tables. A figure no tool returns isn't written; record the gap. A count in words is a number too: `{count.…|words}`.
- **T2. Nothing is stated stronger or weaker than its evidence.** A finding is as strong as its luck band (`statistics.md`): a gap that is likely but not shown is neither a fact nor nothing, a gap that could be chance is neither a difference nor sameness, and a lead is said as a lead.
- **T3. Words agree with their figures.** A direction goes with its sign; a saving reads as a saving, its size through `abs` and its direction in words. A change is cited by its gap (a contrast's delta, a `compare.*` difference, a `price.*` step), never one arm's level.
- **T4. A caveat that could reverse the call is on page one.** Code puts the two it ranks first there, so land each where it applies (`principles.md`).
- **T5. Every arm is named as its reader knows it:** in prose its name alone (`{arm:<id>}`), the same everywhere the table's column uses it, never a configuration string and never a description standing in for the name. The page says once, near the table, what the arm the others are read against is: code prints it under the table where the campaign describes it or set it to something, and you say what the others are where you first need them. Code prints the letter tag in tables and charts.

Code also refuses an internal id, hash or measure key above the appendix; example cards may cite trial and case ids.

## Page one

Page one is a decision, not a summary. Code lays it out. You fill these parts, each capped as printed, its keys written out.

| Part | What it says | Cap |
|---|---|---|
| `headline` | The call and its one reason: "Keep v1: v2 costs twice as much for no clear gain". Where the call trades one thing for another, the reason is both sides in a few words: what happened on what the question is decided on, over every measure of it (better, worse, mixed, no clear change), then the cost: "Keep v1: v2's quality is mixed and it costs twice as much". The cost alone, or the one measure that suits the call, tells half. **A headline never leaves out a lean against the option it discusses:** "no clear gain" beside a test that leans against v2 hides the lean, where "mixed" or "one test leans worse" says it. With several candidates it speaks of the one the call picks, or of all where one line is true of all; with no control, a call its gates or targets decide is stated as they read; otherwise say plainly what each side of the trade came to against the reference arm, never that one won: "v1 is cheaper on every test; quality is undecided". Code says beside it, once, that no version was named the control, so no line of yours repeats that, and the headline never says "a lead". One call, as strong as its evidence. No hedging clause, no caveat, no list of aspects, no host. A figure in it is one key: `{multiples.<arm>.<measure>}` prints a cost as a multiple of the control's over every aspect ("2.6 to 3.9 times"), so type "as much" after it, never "times" or "×". | 90 |
| `tests` | What each aspect tests, a line for every aspect `campaign_overview` gives a `definition`, for a reader who has never seen the eval: the situation, then what is asked of it. "A customer asks for a refund past the deadline. Does the agent refuse and say why?" Write it from the definition, which is its author's and written for people who know the system: keep what happens and what a good answer does, in everyday words, and leave out how it is built, checked or named. Where it says only that answers are graded, read what the cases ask (`examples_list`). Say what the eval sets up, never more: no result, no figure. Code prints the aspect's name before it and how many checks a pass takes after it. | 130 |
| `compare` | The one or two candidates the call turns on, never the control, and the one or two measures it rests on: what the question is decided on first (`passed` is the pass rate), then cost when the headline rests on it. Code draws the table, a row per aspect with how big its change could be, what it comes to (a cost as a multiple) and its luck, over what a pass is and how many cases were tried how often; and says under it what the drawn line and the luck are, how far two runs of the control differed, and, with no control, what the reference is where the campaign describes it. With no control the table reads against the campaign's reference arm, or the arm you name in `against`; `passed` still comes first. Null only where no two arms are compared. | |
| `also_tested` | One sentence on each arm the table leaves out: what it is and why it is out. Null when the table holds every arm, or with no control, where code says what each came to. | 180 |
| `decision` | At most four entries, each one or two short sentences answering what a decider asks next: what explains the result (`what_explains_it`, under your own lead-in in `title`, such as "Why v2 costs more"), what favours each side (`in_its_favour`, `against_it`), then whichever of the trade, where it flips, what to watch or what settles it this decision needs. What settles it rests on an aspect with enough cases to read; a small one gets a step in `next`. Code prints three of them in the strip straight under the headline, beside how sure the call is and what switching costs, which it counts itself. Leave `title` null on these and write each as one short sentence that stands alone: `recommendation` as "What to do", only where there is more to do than the call says ("Nothing changes: keep v1" is code's); `where_it_flips` as "What would change this", the result or price that would reverse the call (with none, code prints the condition you gave the weightiest caveat); and, where no control and no gate decides, `what_settles_it` as "What a rerun should settle" (with none, what the first step in `next` settles). Each entry can be looked up: it names its measure by the page's own name for it and carries both numbers or the one gap ("answered from the source 91% against 84%"). What favours each side is a reading of one thing: the judge's score of a whole conversation or its outcome moves with all of them and says nothing a reader can act on, so it stays in the full results or in a claim, and code refuses it here. Beside each figure it names whose it is, since the entry is read without the table: "v2 passed 61% of the trials, against v1's 88%", never "61%, against 88%". Where the table compares several candidates, every entry says which it is about. No entry restates the headline or a row of the table. Code sets what favours each side first, under a heading that names what the entries are about ("What switching to v2 would change"), as "What gets better" and "What gets worse"; with no control, as "In favour" and "Against". | 180; `title` 40 |
| `lede`, `flag` | Null, usually. One sentence for what the table can't show, such as the measures that would have answered the question and were not compared. | 180 |

The caveats under them are code's to rank and print (`principles.md`). Nothing else belongs on page one.

## Claims

Under page one, each claim adds evidence page one doesn't hold. Its first sentence is its heading (120 as printed): the finding in one short line, "The newer model's greeting is harder to read aloud", never a topic ("Failure analysis"). Then at most two sentences; the block shows the rest. Cut a claim that only repeats page one.

## Plain words

- **Uncertainty is a tag, not a clause.** After page one, how sure a finding is rides in its tag (`statistics.md`), printed through `|tag`: "10 points lower (likely, not shown)". A sentence that already says it in words takes no tag: one or the other, never "could be chance (could be chance)". Never type one: a typed "(shown)" goes on saying it when the figure moves, and the editor sends it back. Where a sentence says it, it uses page one's own words, "shown worse" or "likely worse, not shown": "clearly" or "significantly" reads as a second strength. No sentence above the appendix explains luck, an interval, a correction or a test. That is Method's.
- **Say it as the decider would.** "We have no record of a person checking the judge's scoring", not "the judge is uncalibrated"; "the two ran on different hosts", not "a routing confound". Interval, corrected, confound, exploratory, paired and apparatus are Method's words.
- **Never write** "cannot tell apart", "not separated" or "separated from zero", in any form: readers take them for "the same", and the editor sends them back. Say the direction and its tag, or, where luck is over 10%, "no clear difference".
- **Numbers live in tables;** a sentence carries the figure its claim turns on.
- **Measured facts are stated flatly:** "costs 28% more". "Seems" reads as doubt about the measuring.
- **No meta-commentary** ("this report shows"), and nothing about the tools, blocks or review rounds.
- **Human text:** "cost per 1,000 requests", never `cost_per_1k=0.42`. A cost key takes `|usd_per_1k`, the unit the page's table and charts use. A volume says what it counts (calls, conversations, tasks), or that the input doesn't say.

## Names

- Reader names, not identifiers: "off-lane asks", not the stratum's id.
- **One measure, one name:** the reader name its key gives (`.label`, `.name`), the same everywhere, since a synonym reads as a second measure. A judged rate and a pass rate on one aspect need visibly different names.
- **A gate is named as a gate on its measure** ("the 90% gate on balanced accuracy"), never by the measure's name, or a reader takes the line for the result.

## Sentences

Short sentences, active voice, one idea each. The subject is the thing measured or the option, not "we" or "the analysis". A sentence that would survive any outcome ("results were mixed") says nothing. Cut it.

## Example cards

Cards show what failures look like; they never count them. Pick them from where the loss concentrates and say how many there are in all (`kept_from`, `count.failures.*`).

- **When the control shows the same failure, show one of its cards too.** Cards of candidate failures alone imply the failure is the candidates'.
- **A pattern on the cards is your reading, not a count.** Name the cards that show it and any that doesn't. No tool counts a pattern's share of all failures: log a `capability_gap` and leave the share out. When `examples_list`'s `pool` says the cards are noughts on one judged dimension, say which failures the cards cannot show.

## Before you submit

Run `figure_keys_check` over every key in the draft. Read page one alone, as the decider, in under a minute: the call, why, how sure, what could overturn it. Cut every sentence that repeats one above it and every qualifier a tag already carries. Then, for the headline and each claim:

- **Read it against its block's values table, row by row.** Find each row that would make the sentence false and rewrite; a page its own chart contradicts loses the reader's trust in every line.
- **Would it change if the values flipped?** If not, cut it.
- **The headline's action and Next's first step agree;** "ship" beside "confirm first" leaves two instructions.
