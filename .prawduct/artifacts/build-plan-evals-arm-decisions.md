---
artifact: build-plan
version: 1
scope: evals-arm-decisions
branch: evals/arm-decisions
partition: "serial -- chunk 02 reads the arms chunk 01 lets an exploratory campaign name, and both chunks edit the campaign document, its authoring surface and the durable minor"
last_validated: 2026-12-08
---

## Goals

**Level:** Proceed, citing it: pacepace/3tears#1438 and #1437, filed and approved by the owner. The owner's Discodon
ruling, relayed by the Discodon session: an arm a user launched never leaves the report; it is complete, incomplete
(cause and resume), or decided by a recorded person or a pre-declared rule. The design inside each issue is the
engine's.

**#1438, problem:** an exploratory campaign cannot name its arms (`create_campaign` refuses `arms` beside no design;
`update_campaign` with `exploratory: true` clears them), so every page prints an arm under a name computed from its
levers, a slice of overlay prose for a prompt-overlay lever. A blind pair read is refused too: it draws over the
campaign's control, which only a declared campaign names.

**#1438, success:** an exploratory campaign declares arms with a label, a short name and at most one reference arm.
Those labels show on every surface (page, report input, analyst). Naming arms keeps the campaign exploratory, adds no
test, verdict, margin or floor, and leaves the campaign's kind as it reads today. A blind pair read draws over the
reference and a named candidate. A question, floor or margin beside `exploratory: true` is still refused.

**#1437, problem:** a campaign records one call (`CampaignCall`, the decided arm), and a new call replaces the
previous one. A screen ends with a decision about each arm, and there is nowhere to record "arm K is not advanced" or
"stopped", who decided it and on what evidence, so a wrong stop is never flagged when its evidence moves.

**#1437, success:** a disposition per arm (advanced, not advanced, stopped), recorded with its reason, who made it
(person / model / on behalf of, as the call records it) and the evidence it was read against. It works on declared and
exploratory campaigns. Every arm stays in every table, and the page and report input show the disposition beside the
arm's readings, flagged when the evidence moved after the decision (runs joined, or the fingerprint changed). A
disposition naming an arm the campaign does not have is refused.

**Out of scope:** pre-declared stop rules (a budget, futility threshold or floor that stops an arm without a person).
No engine path drops an arm today, and the issue's ask is that it stays so; a declared rule is its own feature, not
built here. No package version bump: the evals line bumps at merge (the 2026-12-01 ruling accepted that red check).

**Decisions:**
- [DECISION: a reference is `CampaignArm.reference: bool` (written only when true) on a `candidate` arm, NOT a new
  `ArmRole` | `ArmRole` is a closed vocabulary (`schema/versioning.py`), so a new member is a durable MAJOR with an
  upgrader, and an older build would refuse every campaign holding one. An optional field is a minor: an older build
  reads the arm as a plain candidate and the campaign as the same choice it reads today | user can veto]
- [DECISION: an exploratory campaign never names a `control`, only a reference | a control turns the campaign's kind
  into a `change` ("recommends a candidate the evidence separated, or keeps the control") while its aspects, with no
  design, resolve no control and test no contrast, so the page and the writer would disagree. A reference orders the
  arms, marks the baseline on the page, and is what a blind pair read draws over; nothing else reads it | user can veto]
- [DECISION: a declared campaign refuses a reference arm (it names a control), and an exploratory one refuses a
  control | one word per kind, so no reader has to ask which of two baselines a campaign means | user can veto]
- [DECISION: an exploratory campaign's arms are named on `campaign_update` too (`arms`, replacing them whole), with or
  without runs held | in exploratory mode they are vocabulary, not a declaration, so the freeze that guards a
  declaration has nothing to guard; Discodon's five-arm screen already exists and holds its runs | user can veto]
- [DECISION: a disposition is per arm, keyed by variant key; a new one on an arm replaces that arm's previous one and
  leaves the others alone | it mirrors the call's "a new call replaces the earlier one". A history of dispositions is
  not asked for | user can veto]
- [DECISION: dispositions are `advanced | not_advanced | stopped`; "adopted" stays the campaign's call
  (`campaign_record`), and the page shows the called arm as adopted in the same column | two records of one adoption
  would disagree the first time one is replaced | user can veto]
- [DECISION: `record_campaign_call` starts recording `CampaignCall.evidence_fingerprint`, which v17.2 added and nothing
  ever wrote, so `call_read`'s `identity_changed` was None on every call | found while reading the flag #1437 reuses;
  no pre-existing exception, and the disposition's flag would otherwise be the only one that fires | user can veto]
- [DECISION: the moved-evidence flag compares the campaign bundle's fingerprint and its run ids, exactly as
  `call_read` does for the call | one rule for "the evidence moved" across call and disposition; a per-arm fingerprint
  would be finer, but no per-arm evidence digest exists, and inventing one is its own design | user can veto]
- [DECISION (chunk 02, inferred): a disposition requires a non-blank reason, where a call's is optional | the issue's
  ask is "what was decided, by whom, when, why"; a stop with no why is the note-outside-the-engine it replaces | user
  can veto]
- [DECISION (chunk 02, inferred): the report input carries dispositions on `FirstScreen.dispositions`, beside the
  call's `CallRead`, not on `Arm` | the first screen is outside the input's digest, so recording a disposition after a
  freeze moves no stored input's digest, exactly as a later call does not | user can veto]
- [DECISION (chunk 02, inferred): the code page shows a "Decisions" table in the scorecard, one row per arm (every arm,
  undecided ones included), only where at least one disposition is recorded; the called arm's row reads adopted (kept
  for the control) where the call is newer than that arm's disposition | the matrices' columns are arms with a shared
  numeric scale, so a word row there would break their scale; a table of its own works for every campaign kind, and a
  campaign with a call and no disposition keeps the page it has today | user can veto]
- [DECISION (chunk 02, inferred): `record_campaign_call` compares and records the fingerprint in its stored version
  (`bundle.fingerprint(like=...)`), as every stored fingerprint is compared | a version-3 bundle read against a
  version-2 stored fingerprint would otherwise always read as moved | user can veto]

## Chunks

### Chunk 01: an exploratory campaign names its arms and its reference (#1438)

**Delivers:** `CampaignArm.reference` and `ArmDefinition.reference`; create and update accept arms on an exploratory
campaign (labels, short names, one reference, no control); the reference is ordered first and marked on the page and
in the report input; the blind pair read draws over a reference; durable minor 17.15; docs, CHANGELOG, MIGRATIONS,
surface snapshot.

**Acceptance:** an exploratory campaign with five labelled arms (one the reference) shows those labels on the page,
the report input and the analyst's input; its kind is still `choice` and it carries no comparison it did not carry
before. A question, floor, margin or control beside `exploratory: true` is refused. A blind pair read over an
exploratory campaign's reference and a candidate is drawn. A declared campaign refuses a reference.

### Chunk 02: a disposition per arm, with its evidence flag (#1437)

**Delivers:** `ArmDisposition` on `EvalCampaign.dispositions`; a `campaign_disposition` op and action (a person's
attested as `campaign_record` attests one); the disposition and its moved-evidence flag read into the report input
and printed on the campaign page beside each arm; durable minor 17.16; docs, CHANGELOG, MIGRATIONS, surface snapshot.

**Acceptance:** recording not advanced on one of five arms keeps all five in every table and marks that arm with who
decided and why. A run joining after the decision, or the fingerprint moving, flags it on the page. A disposition on
an arm the campaign does not have is refused.
