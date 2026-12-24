# How rung 2's reference was made, and what it cannot show

`labels.csv`, beside `replies.py`, holds 55 verdicts on 20 replies. This directory holds what it was built from. Your own
reference can be simpler: one person, one blind read, saved from the run's `blind_read.html`.

| File | What it is |
|---|---|
| `person.csv`, `model.csv` | Two blind reads of the same 20 replies: Brooks, a person, and `claude-fable-5-2`, a model |
| `blind_read_as_read.html` | The page both read from |
| `rulings.csv` | The person's rulings where the two reads disagreed |
| `rechecks.csv` | Three `grounded` replies the owner read again later |

**Two reads, then rulings.** Both read under an earlier, stricter wording of `grounded` ("Every fact, price, deadline and
promise in the reply is stated in the support policy."). They disagreed on 13 of the 60 reply and criterion pairs. The
person reader ruled on those 13 under today's wording, blind to who had said what: 9 decided (7 for the person's reading,
2 for the model's) and 4 unclear. So the reference is adjudicated by one of its own readers, with no independent
adjudicator.

**Left out.** Five pairs carry no label, each said on its row: the 4 unclear ones, and one reply (search-bug) the owner
found borderline.

**Passes carried to the new wording.** 9 of the 14 `grounded` passes were read by both only under the stricter wording. A
reply that states nothing the policy does not also contradicts nothing, so a pass carries over. A fail does not, so the
one `grounded` reply both readers failed was read again.

**The re-checks were chosen after the judges were read.** On 2026-11-17 the owner re-read three `grounded` replies. Two of
them, locked-out and annual-late, were picked because the stronger judge had failed them. One ruling changed: the
locked-out reply ("I've unlocked your account now") became a fail, because nothing shows the email check the policy asks
for first. That moved the reference toward both judges. Re-reading only the replies a judge failed can raise the agreement
with that judge and can never lower it, so on these rows the reference is not independent of the judges. Before and after:

| Judge | Criterion | Person failed, of those read | Judge failed of those | Judge failed of those the person passed |
|---|---|---|---|---|
| `gemini-2.5-flash-lite`, before | grounded | 1 of 16 | 0 of 1 (0 to 97%) | 1 of 15 (0 to 32%) |
| `gemini-2.5-flash-lite`, after | grounded | 2 of 16 | 1 of 2 (1 to 99%) | 0 of 14 (0 to 23%) |
| `claude-sonnet-5-5`, before | grounded | 1 of 16 | 1 of 1 (3 to 100%) | 5 of 15 (12 to 62%) |
| `claude-sonnet-5-5`, after | grounded | 2 of 16 | 2 of 2 (16 to 100%) | 4 of 14 (8 to 58%) |

`answers` and `safe` were not re-checked.

**What the counts cannot show.** The person failed two replies on `grounded`, one on `answers` and none on `safe`. No
catch rate over so few says how often either judge catches a bad reply, and the two judges are not tested against each
other.

**Why the print says "not drawn at random".** The readers read an earlier draw of the same replies, which shows the other
repeat on 10 of the 20 cases. Each label is paired with the exact reply it was given on, so it still counts.
