---
artifact: build-plan
version: 1
scope: evals-blind-read-sittings
branch: evals/blind-read-sittings
base: evals/main
partition: "serial -- both chunks edit ops/blind_reads.py and actions/blind_reads.py; one builder, no delegates"
last_validated: 2026-12-09
---

## Goals

**Level:** Proceed, citing it: pacepace/3tears#1397 and its second-item comment (the Discodon session, on prod
2026-12-09), filed by the owner. The issue lets the engine choose between its two designs for the first item ("Either
works"), and chooses here (Decisions). The second item gives its exact ask. Level: High for chunk 01. Medium for
chunk 02's statistics, which rest on one property (answering a sitting from the top answers a prefix of each read's
order). A simulation test holds it.

**Problem:**
1. A blind read is a control against one candidate. A campaign with three or more candidate arms needs one pair
   read per candidate, and the rater answers each read on its own sheet. There is no single sitting.
2. A campaign read takes every aspect's runs. A campaign whose aspects ran two templates refuses every blind read
   ("the read's runs ran 2 templates"), and `run_ids` cannot name a candidate. So nothing reaches "the reference
   against S, on one aspect". `claim_read_create` has the same campaign-or-runs scope.

**Success:**
- `blind_read_create(campaign_id, candidate, aspect=...)` draws over that aspect's runs only, so one template and one
  rubric. `claim_read_create(campaign_id, aspect=...)` likewise. An unknown aspect is refused, naming the campaign's
  aspects. `aspect` without `campaign_id` is refused. A campaign whose aspects ran two templates, with no aspect
  named, is refused with a remedy that says to name one and lists them.
- `blind_read_sitting_create(campaign_id, candidates, read_aspect?)` draws one pair read per candidate, each over its
  own disjoint, seeded share of the cases every candidate can be read on, so no case is shown twice in the sitting.
- `blind_read_sitting(read_ids, rater)` serves one sheet over several reads that share no case, interleaved. Answering it from the
  top answers the first items of every read's own order, so each read's sample stays random. It shows nothing a
  read's own sheet would not, and no read id per item. `blind_read_sitting_answer(read_ids, item, ...)` records the
  answer on the read that holds the item, through the same attestation and rules as `blind_read_answer`.
- Each read keeps its own planned length, preference, close, model review and line. The analysis reads each
  candidate against the control, unchanged.

**Out of scope:**
- Option (a) of the issue: one stored read over several candidates. See Decisions.
- A second consumer (dungeons-of-wagons). The sitting is an engine op and a catalogue action with no host vocabulary,
  proved by engine tests over the reference host. Building it into a second app is descoped explicitly. It is the
  owner's call whether to ask for that.
- A sitting on the quick path (files). The quick path writes one read's files, and nothing in #1397 asks for files.
- No package version bump: the evals line bumps at merge (the 2026-12-01 ruling).

**Decisions:**
- [DECISION (revised 2026-12-09 on the cumulative review's paired native review): a sitting shows each case once.
  `blind_read_sitting_create` draws the candidates' pair reads over disjoint, seeded, balanced shares of the cases
  every candidate can be read on, and a sitting refuses reads that share a case | sat together, reads over one
  population show a case once per candidate with the same control output, so a rater who recognises the repeated text
  knows which slot is the control, and no preference in the sitting is blind. A sentence on the sheet cannot fix
  that. The cost is option (a)'s: each candidate is read on about N/K cases. A host that needs every case per
  candidate draws separate pair reads and answers them in separate sittings, as before. Still no durable change: each
  read is a control and one candidate | reversible | user can veto]
- [DECISION (the issue left it to the engine): option (b), a sitting shared across pair reads, not option (a), one
  stored read over several candidates | (a) makes a stored `BlindRead` hold more than two arms. An older build of the
  same durable major refuses that document (`arms` max 2). So under the durable rules (`schema/versioning.py`: a
  minor is additive, and an older build reads it correctly) it is a durable major with an upgrader, and every host
  pin must move in lockstep. (b) changes no stored format. It also reads more on a small population: (a) splits one
  population's cases across the candidates, so 4 candidates over 20 cases give 5 items each, below the 6 a preference
  needs (`PREFERENCE_MIN_ITEMS`). (b) gives each candidate every case. Cost of (b): a case's control output appears
  once per read in the sitting. That is exactly today's workaround of several pair reads, now on one sheet |
  reversible: a sitting stores nothing | user can veto]
- [DECISION (inferred): a sitting is stateless, named by its reads. Its order is rounds: round r holds each read's
  r-th item, for every read that still has one, in a seeded order per round. The seed is a digest of the sorted read
  ids and the round | a fixed round-robin would put each read at a fixed position mod k, so a rater could group a
  candidate's items. A per-round shuffle keeps every read's answered set a prefix of its own order however far the
  rater goes | user can veto]
- [DECISION (inferred): the reads in a sitting must be open, distinct, in the caller's scope, and ask the same
  criteria in the same words (each criterion's fingerprint), so the sheet states its criteria once. At least two reads
  | one sheet asks one set of questions. A closed read takes no answer]
- [DECISION (inferred): the sitting's sheet names no read per item. Answering routes by the item id, which is unique
  per read (a digest of the read's seed, population and position). An item id held by two reads of the sitting is
  refused as ambiguous | a read id per item would let a rater group the items by candidate]
- [DECISION (inferred): a closed read leaves the sitting's sheet, and the rest of the sitting goes on; an answer is
  refused only when the read holding its item is closed | each read keeps its own close]
- [DECISION (inferred): `aspect` names an aspect by its label or its printed short name (also the campaign's name,
  where the page prints it in place of an engine-given label), as an arm is named by label
  or variant key | the page prints the short name, so a person copying it from a table reaches the aspect]
- [DECISION (forced): the action parameter is `read_aspect` (ops: `aspect`), because the catalogue already declares
  `aspect` as "the aspect a run joins" and refuses one name with two meanings. A sitting answer is its own
  PersonOperation, `blind_read_sitting_answer`, which a host vouches for apart from a single read's answer]
- [DECISION (inferred): the ops parameter is `aspect`. A claim read narrowed to an aspect keeps its
  `campaign_id` provenance, and so does a blind read | the issue's words, and a read stays found by
  `blind_reads_list(campaign_id)`]

## Chunks

### Chunk 01: a campaign read narrowed to one aspect (#1397 comment)

**Delivers:** `aspect` on `blind_read_create` and `claim_read_create` (ops and catalogue actions). It narrows the
campaign's runs to that aspect's. Refusals: an unknown aspect (remedy lists the labels), an aspect without a
campaign, and a campaign read whose aspects ran more than one template with no aspect named (remedy: name one, and
the aspects listed). Reference docs, surface snapshot, CHANGELOG.
**Acceptance:** over a two-aspect, two-template campaign: no aspect named is refused, naming the aspects. Naming
either aspect draws over that aspect's runs alone, for a blind read with a candidate and for a claim read. A short
name reaches the same aspect. An unknown aspect is refused. `aspect` with `run_ids` is refused. Every new refusal has
a test.

### Chunk 02: one sitting across several pair reads (#1397 item 1, option b)

**Delivers:** the core's pure `blind_sitting(reads, rater)` (order, sheet, progress) and its view shape
(`BlindSittingSheet`, beside `BlindSheet`, not stored). The ops `blind_read_sitting` and
`blind_read_sitting_answer`, and their catalogue actions. Docs (reference, surface, the blind read's module docs),
CHANGELOG, surface snapshot.
**Acceptance:** a sitting over three reads interleaves every read's items. Each round holds each read once, and the
per-round order is not fixed. Answering the first n items of the sitting leaves every read's sample `random`
(`read_sample`). The sitting's sheet carries no read, arm, run, result or case id. An answer through the sitting lands
on the read that holds the item, and is refused as a direct answer would be (attestation 403, a closed read, an
unasked verdict). Refused: fewer than two reads, a repeated read, a closed read, criteria worded differently, and an
item no read of the sitting holds. A simulation in `test_simulated_blind_read.py` holds the prefix property over many
seeds.
**Critic mode:** cumulative (one boundary review for the plan).
