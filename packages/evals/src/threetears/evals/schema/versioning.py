"""Which stored documents are kept across releases, which are regenerated, and how a kept one is read, old or new.

**The standing rule.** The evidence core is baseline-resettable forever: a version stamp and a refusal of documents
written by a foreign build, no migration steps. The durable namespace — human labels and ratings, judge configs,
cases, templates — is the ONLY place a shape change must ship an upgrader; a core baseline reset never touches it.

**The evidence core is kept until its baseline moves.** A document the engine cannot regenerate, that an audit
needs, and that a run produced or binds is in the core (:data:`CORE_DOC_TYPES`, the ``kept`` entries of
:data:`~threetears.evals.schema.doc_types.DOC_TYPE_FACTS`): the run, its results and traces, the out-of-run spend
ledger, the campaign a person declared and gathered runs into, and the records of what a sweep and each analysis
generation came to, which attempt holds a campaign's generation slot, and the records of every other job — a
launch, a second judge's pass, a judge temperature comparison, a host action. (The campaign itself left the core
for the durable space at durable v16: what a person set out to learn is authored, and outlives a core reset.) A core document is read only at
this build's major (:data:`CORE_BASELINE_VERSION` is :data:`CORE_SCHEMA_VERSION`), and no core upgrader exists: a
core major is a baseline reset, which moves both numbers, refuses every core document below them by name, and is
followed by deleting them (``EvalStorage.reset_core``). A newer minor of the same major is read (below).

**What people author is durable** (:data:`DURABLE_DOC_TYPES`, the ``durable`` entries of the registry): the
templates, rubric dims and judge configs (with their tombstones), case sets and test cases, calibration and
unit ratings, blind reads and campaigns. Its version space is its own, forked from the core at core v15 (:data:`DURABLE_SCHEMA_VERSION`), and it
obeys every rule below that the core does, with two differences that make it outlive every core baseline:

- **Its baseline never moves.** :data:`DURABLE_BASELINE_VERSION` is 15 forever (``tests/test_durable_schema_pins.py``
  pins it), so a durable document any release since ``.25`` wrote reads under every later build.
- **A durable major must ship an upgrader** (:data:`DURABLE_UPGRADERS`); the baseline-reset escape the core has is
  not available to it. A minor is additive, ending its ledger line with :data:`MINOR_ADDITIVITY_SENTENCE`.

Two rules hold the space together. **An embedded shape takes its document's space**: a ``RubricDim`` in a
template, a ``JudgeEvidence`` or ``GoalStateOutcome`` in a rating's rated content, is read and pinned under the
durable version, so a core change to a shape both spaces embed turns the durable pin red too. And **no durable
document needs a core document to be read, rendered or calibrated**: a durable document's references to core
documents (a rating's ``run_id`` and ``result_id``) are provenance and may dangle once a reset deletes what they
name; references the other way (a run's template and judge configs, a result's test case) are fine, because
durable outlives core. A campaign's run ids are provenance of that kind: a core reset leaves the campaign, its
question, arms, aspects and floors, naming runs that no longer resolve, which its view reports as unresolved.

**Everything else is regenerable.** Analyses, insights and judge profiles are derived from the core, so they keep
the strict rule they always had: a document written under any :data:`REGENERABLE_SCHEMA_VERSION` but this build's is
refused on read, and the operator regenerates it.

**A cassette has a version space of its own.** It is a regenerable record (what a tool answered while a capture
ran), refused at any :data:`CASSETTE_SCHEMA_VERSION` but this build's and replaced by a fresh capture under a new
corpus. Its number moves only when the cassette's own format changes, never with the analysis shapes: an analysis is
cheap to regenerate from the kept runs, but a corpus is re-captured by calling the third-party tools it exists to
spare, so a new field on a finding must not refuse every corpus a host recorded.

**A report document and its sessions have a version space of their own** (:data:`REPORT_DOC_SCHEMA_VERSION`). Both
are derived and regenerable, but a report is written by a paid analyst loop, so a change to the stored report record
refuses report documents and their sessions only, never the analyses, insights, judge profiles, plans and snapshots
the shared regenerable version governs.

The bundle (``schema_version``), the cell model and the identity keys (``IDENTITY_VERSION``) are separate version spaces with their own pins too; an upgrader never recomputes a key or a
digest. A kept key is stored beside its pre-image and the identity version that computed
it — a run's ``variant_levers`` beside the keys its results carry, a campaign arm's ``levers`` and
``identity_version`` beside its ``variant_key`` — so no upgrader recomputes it. A read under a later
``IDENTITY_VERSION`` names the control's arm by its stored key, which the cells stamped under its own predicate keep,
and by the key its map re-keys to (``resolve_control_arm``). That follows a change to how a map is DIGESTED
only: a host renaming a lever, a kind or an overlay field, or the engine adding a lever to every map, gives new runs
a different map, which no recomputation of the stored one reaches, so across such a change the control names only
the cells stamped before it and the map keeps it described.

**A judge's identity is a version space that is a fingerprint, not a counter.** A result records, per dim, what
asked it (``EvalResult.judge_config_ids``): ``builtin:<sha12>``, a digest of the engine's own judge prompt as sent
(:func:`~threetears.evals.schema.models.builtin_judge_config_id`), or ``<config id>@<sha12>``, a configured judge's
config and a digest of the reply-format suffix the engine appends to its prompt
(:func:`~threetears.evals.schema.models.configured_judge_config_id`). Nothing is bumped and nothing stored is
refused when either wording changes; the fingerprint moves, and every result judged before the change is another
judge to everything that keys a judge by it — agreement, judge profiles, drift and evidence tiers — so a scope's
``calibrated`` tier reads ``undetermined`` until the new judge is calibrated. Two wordings are two instruments, so
that is the design; the policy is that it never ships unannounced. A release that rewords a built-in prompt or the
suffix is breaking, and its ``MIGRATIONS.toml`` notes carry
:data:`~threetears.evals.schema.JUDGE_WORDING_CHANGE_SENTENCE` verbatim, naming the wording that moved;
``tests/test_judge_identity_pins.py`` pins every fingerprint by value, as the tree computes it and as the newest
final release shipped it, and fails while one moved since that release and the notes do not carry the sentence.
**The run is not re-keyed by it.** ``EvalRun.judge_config_ids``, the config set a run committed to and a component
of its context key, holds the bare config id: the launch writes ``judge.config_ids`` (``run/launch.py``), and
``RunJudge.config_ids`` is ``{dim_id: config.id for dim_id, config in self.configs.items()}``, with no key for a dim
the built-in prompt asks. So runs either side of a wording change share their context, and only their results'
recorded judges tell the two judges apart.

**A core version is a major and a minor**, and so is a durable one; every rule from here to the end of this
docstring is written for the core and holds for the durable space under its own constants, except that a durable
major always ships its upgrader. ``schema_version`` is the major (:data:`CORE_SCHEMA_VERSION`) and ``schema_minor``
the minor within it (:data:`CORE_SCHEMA_MINOR`); the store addresses documents by the major
alone, so the minor is not one of :data:`CORE_ADDRESSING_FIELDS`. A **minor** is additive and nothing else: a new
optional field with a default, a new optional sub-object, a new member of an open vocabulary (below), a new doc
type. It needs no upgrader. A **major** is everything else — a rename, a removal, a type change, a new required
field, a new member of a closed vocabulary, any change to what a stored value means — and ships an upgrader.

**How a core document is read.** By its stored read, :meth:`~threetears.evals.schema.base.CoreDocumentModel.from_dict`:

- *Its major is this build's and its minor this build's or older:* read strictly. A field this build does not
  declare, at any level, is refused, and so is a value outside a vocabulary this build knows: a writer at this
  minor cannot have written either, so either is drift, and drift is refused by name.
- *Its major is this build's and its minor newer:* read. Every field this build does not declare — at the top
  level and inside every shape the document embeds — is kept on the instance it was found on, opaquely: never
  validated, never an attribute, never in ``model_dump`` or in any digest, and written back exactly as read. A
  value of an open vocabulary this build does not know is read, and every reader that branches on that
  vocabulary has a branch for it that names it rather than folding it into a value it knows.
  The tolerance has a floor, the build that wrote the v15 baseline (``v0.67.0-evaladopt.25``): every build
  before it writes and reads core v14 or older, so it refuses every v15 document as written by a newer build,
  and that build refuses theirs as pre-release. A fleet rolls back no further than ``.25``.
- *Its major is older (below* :data:`CORE_BASELINE_VERSION` *, which a core major moves), newer, or not an integer,
  or its minor is not a whole number:* refused, by name, never guessed. A durable document at an older major is
  upgraded through :data:`DURABLE_UPGRADERS` instead; that is the one space with upgraders.

Only the stored read is tolerant. Constructing a core document, or validating a payload, at a minor newer
than this build's is refused, so a document cannot be rebuilt from a read one and silently lose what a newer
build wrote: it is copied (``model_copy``), or read again from its ``to_dict`` (the read-modify-write every
writer here does).

**How a core document is written.** ``to_dict`` writes every field this build declares, puts back every field a
newer minor's read kept, where it was found, and stamps ``schema_minor`` with the newest minor any shape it
carries was read at (a shape read at a newer minor carries that minor whether or not it held a field this build
does not know, so a value of an open vocabulary moves with its minor too), or this build's when that is newer. A
write therefore keeps every field a newer build wrote on each shape it carries over, and never claims a minor older
than anything it carries. A shape the write REPLACES with one built afresh — a renewed lease, a recomputed
completeness record, a re-scored rubric list — takes its kept fields with it, which is right: they described the
shape that was replaced, and the additivity sentence below is what makes the fields beside it stay true. Two
rules keep that true on the paths that write less than a whole document, and on the digests:

- **A partial write carries baseline fields only.** ``merge_fields`` sets top-level fields on the stored bytes
  and cannot take the newest of a minor it never read, so it names only fields of its major's first minor
  (today, addressing fields). A field a minor introduces is written by a read-modify-write.
- **A field a minor adds stays out of every digest pre-image while it holds its default.** A pre-image taken
  over a whole shape's ``model_dump`` (a judged output's fingerprint, a judge case's digest) would otherwise
  split every key between the two builds, even for documents that never use the field.

**A vocabulary on a core shape is open or closed, and which is decided here.** An *open* vocabulary is a ``str``
with the values this build knows registered beside it; a new value is a minor, because every reader that branches
on it has a branch for a value it does not know, which names that value (a role's spend on a line of its own, an
origin stated by name, a departure read as "cannot say") rather than folding it into one it knows. A value outside
the registry is read only from a newer minor's document, and refused anywhere else. Only a STORED field is open:
each vocabulary also has a ``Literal`` of the values this build knows (``KnownUsageRole``, …), which every
caller-facing parameter (an action's filter, a query's) and every writer here takes, so a caller's misspelt value
is refused as before, and the registry is that ``Literal``'s values. The open vocabularies:
``UsageRole`` (``USAGE_ROLES``), ``SimulatorPurpose`` (``SIMULATOR_PURPOSES``), ``FailedBecause``
(``FAILED_BECAUSE``), ``ExhaustedBecause`` (``EXHAUSTED_BECAUSE``), ``CostCapOrigin``
(``COST_CAP_ORIGINS``), ``MeteredCallOrigin`` (``METERED_CALL_ORIGINS``), ``CellTimeoutOrigin``
(``CELL_TIMEOUT_ORIGINS``), ``ModelRoleOrigin`` (``MODEL_ROLE_ORIGINS``), ``RoleModelOrigin``
(``ROLE_MODEL_ORIGINS``), ``ReasoningEffort`` (``REASONING_EFFORTS``), ``OutOfRunPurpose``
(``OUT_OF_RUN_PURPOSES``), ``RefusalKind`` (``REFUSAL_KINDS``), ``ClaimLoss`` (``CLAIM_LOSSES``),
``ClaimFailureStep`` (``CLAIM_FAILURE_STEPS``) and ``TextDecoder``
(``TEXT_DECODERS``), whose one reader, a text map span's length check, has no rule for a decoder it does not know; on a
durable
shape, ``GapKind``
(``GAP_KINDS``).

Every other vocabulary on a core shape is *closed by design*: a new value changes how an older build must read
the document, so extending one is a major. Each, and why:

- ``EvalRunStatus``, ``JobOutcome`` (and ``SweepOutcome``), ``AttemptOutcome`` — lease settling, the boot reclaim and
  every terminal test branch on them; a state misread strands a job or resurrects one.
- ``ArmSchedule`` — whether a comparison's arms were co-loaded on their providers; a reader that cannot say which
  cannot say whether a difference between arms can be the host's capacity.
- ``CellTermination`` — decides whether a cell is excluded from every figure.
- ``WrittenOver`` — whether a cell that ran again was cut while it ran, which the count of cells run again names
  apart, since only a cut can lean a reading.
- ``ConversationStopCause`` — its members are split into a conversation ending on its own terms and a rig fault,
  which excludes the cell.
- ``GoalCheckProof``, ``GoalCheckIntent`` — what a goal check proves, and how it is checked.
- ``ApparatusProvenance`` — witnessed or commissioned decides which levers read as moved; cells never pool across it.
- ``RubricScale``, ``RubricAxis``, the scale ``kind`` tags (``nominal``, ``ordinal``, ``interval``) and the
  ``model_default`` temperature — how a score or a level is read; a new scale tag is a new model.
- ``JudgedArtifact`` — which axes a cell is judged on.
- ``JudgeDeclaration`` — which judge scores a template dimension; an unknown one would be scored by a judge nobody
  declared.
- ``WorldPlacement``, ``WorldEventKind``, ``WorldEventCause`` — what a transcript or a world means to the judge.
- ``AsyncDeliveryStatus`` — what a delivered count counts.
- ``CassetteMode`` — replay semantics, and identity.
- ``TemperatureSelection``, ``TemperatureSetting``, ``CompletenessSource``, ``JudgeAttributionSource`` — facts of
  method that a reader trusts or re-derives by.
- ``DeclaredMeritAxis``, ``GuardrailDirection``, ``AspectDesign.crossing``, ``ControlDeclaration.stimulus`` — the
  semantics of an analysis design.
- ``ArmRole`` — which arm of a campaign every other is read against; an arm of a role an older build cannot name
  would be read against nothing, or as the control.
- ``ArmDisposition.disposition`` — what was decided about an arm; a decision an older build cannot name would print
  as none, so a stopped arm would read as still in play.
- The campaign's own rules — unique aspect labels, a run in one aspect at most, floors on its aspects and each key
  once, at most one control arm and it first — are closed the same way: a minor cannot relax one, since an older
  build refuses every document it would admit (a campaign holding a run in two aspects, which strata may want, is
  a major).
- The decision rule's clause ``kind`` tags (``rate_drop``, ``cost_lower``) — what a declared rule switches on; a new
  clause is a new model, which an older build would have to settle without knowing what it asks.
- ``VariationAxis.generator``, ``ConversationSpec.turn_scheduler`` — instructions an older build must carry out.
- ``WebBudget.nominate`` — which claims a criterion's web check is spent on, an instruction an older build must carry
  out; a rule it cannot name would grade the criterion's claims under another rule than its fingerprint states.
- ``BudgetStop.currency`` — what a per-run ceiling counts; a stop in a currency an older build cannot name would be
  stated in a unit it cannot read, and its dollars and its calls are not one quantity.
- ``HoldRefusal.phase``, ``HoldRefusal.cause`` — which judging the cost cap refused and why; a refusal of a cause an
  older build cannot name would be stated with figures it reads by the wrong rule (a ``left`` only ``short`` gives).
- ``Aspect.undo``, ``Aspect.undo_ignored`` — the bar the advice on a question switches at, and a lowering of it that
  was ignored; a value an older build cannot name would be read at a bar it does not know, so the promise it states
  would not be the one it keeps.
- ``CodeSince.state`` — whether the code a comparison's cases ran on is known to have changed, over which no gate
  passes; a state an older build cannot name would be gated as nothing to say.
- ``MembershipChange.change`` — the engine records it, never a host, and the looks at a contrast are counted by it
  (a join after the results is a look, a departure keeps the look the run made); a change an older build cannot name
  would be counted as neither, and a look erased.
- ``ReferenceKey.type`` — how a case's reference key is graded against; a key of a type an older build cannot name
  would be graded as a set of entities it is not.
- ``EvidenceProvenance`` — whether a document is case evidence, the same for every arm, or the cell's own; truth reads
  only case evidence, so a provenance an older build cannot name would be read as evidence of the wrong kind.
- On a claim's grade: ``GradedClaim.scope``, ``GradedClaim.verdict``, ``GradedClaim.graded_against``,
  ``GradedClaim.nominated_by``, ``GradedClaim.web``, ``WebCheckRecord.outcome``, ``ClaimCitation.stance`` and
  ``ClaimCall.role`` — the truth readings count by them (a session claim is in none, a verdict is derived from its
  citations and its web check, and a claim is nominated by the judge's doubt or a criterion's opt-in), so a value an
  older build cannot name would be counted as the wrong one. (``nominated_by``'s ``criterion`` shipped in core minor
  15.39 as a recorded exception: the minor's ledger entry says which read it is false for.)
- ``ClaimLossCall.step`` — which step of a lost criterion asked each call it kept; a step an older build cannot name
  would place a call in the wrong step.
- ``RaterKind`` — calibration reads a person as ground truth.
- ``Maker`` — whether a person or a model made a call; a reader states it, and a maker an older build cannot name
  would be stated as neither.
- ``OutOfRunOutcome`` — binary and complete.
- ``SecondJudgeAskedBy`` — an unknown asker's pass would be pooled into the wrong agreement.
- ``SampleKind`` — whether the items a measurement was read on stand for what they were drawn from; a figure is read
  only from a random draw, so a new kind of sample changes what an older build may claim from it.
- ``StopReason`` — the normalized provider contract, which already has a catch-all for output cut short by a
  cause it does not name (``truncated``), kept apart from a call that failed (``error``).
- On a blind read: ``BlindSlot``, ``BlindAsk``, ``BlindPreferenceAnswer`` — what an item showed and asked, and
  what an answer gave, which its ratings are read from (who made an answer is a ``Maker``, above: a person's is read
  as people's and a model's apart, never pooled); ``BlindPreferenceTest`` and ``BlindPreference.verdict`` — which
  test a preference was read by, and what it read.
- On a claim read: ``ClaimQuestion``, ``ClaimStratifier``, ``ClaimStratum``, ``ClaimExclusion``,
  ``ShownEvidence.provenance``, ``ClaimRepeatAgainst`` and ``ClaimCheckRecord.result`` — what an item asks, the instrument
  answer its draw is stratified by, the stratum each item stands for (its weight in every figure), why a claim was
  left out, where a piece of shown evidence came from, whether a repeat was the instrument's own judge or another, and
  what a closed read's check decided; a new value changes what a figure weights or reads.
- The reading states a stored preference carries (``ReadingState``, ``SetAsideReason``, ``WithheldReason``,
  ``NotAvailableReason``, ``Coordinate``) — the one closed set every reader shares; a new member is made in one
  module, for every reader at once.
- On a schedule: ``SpendMode`` — which budget a launch's spend counts against (a monitoring run is held to the day's
  cap, an apparatus or decision run is not), so a mode an older build cannot name would be counted against neither;
  ``FireState`` and ``FireOutcome`` — whether a slot of a schedule is decided, launched or settled, and how, which its
  overlap, its suspension and the day's cap branch on; ``CadenceKind`` and ``EvalSchedule.spend_mode`` — when a
  schedule is due, and what its launches spend for, which a tick acts on.
- Every ``doc_type`` — a new type is a new model, never a new value.

**A minor's ledger entry asserts its additivity in words**, and review holds it there, because a schema diff
cannot see a field that is additive in shape and breaking in meaning (a ``faults`` field meaning "exclude this
cell"). Every minor's entry ends with :data:`MINOR_ADDITIVITY_SENTENCE`, verbatim; when that sentence is false,
the change is a major. A newly computed field is safe under it: a newer build discards the stored echo and
re-derives it.

**One exception: a field inside an opaque payload.** A durable document may carry a payload its model never
validates (``EvalTestCase.host_payload``, which a kind reads and the store keeps as bytes). A field added inside such
a payload may ship in a minor though the sentence is false of the kind's read of it, because it stays true of the
document the version stamps: an older build reads that document and writes the payload back verbatim. The entry
then says, in bold, that the sentence is false for that read; names what an older build's kind does with such a
payload, which must be a refusal by name and never a misreading; and gives the rolling-deploy step. It still ends
with the sentence, true of the document. A field the document's own model declares never takes the exception, and
neither does a payload field an older build's kind would read without refusing, since that read would be wrong.

**A new doc type is a minor, with two gaps an older build cannot close.** An older build never reads the new
type (every read selects by ``doc_type``), but its operator wipe sweeps only the types it knows, so it leaves the
new type's documents in the store; and its deletes (``run_delete`` and the cascades it runs) cannot cascade to a
type it does not know, so a delete on an older build can leave the new type's documents orphaned for the
upgraded build to find. Both are disclosed rather than prevented; an operator wiping or deleting during a roll
does it from the newest build.

**How a core change ships.** Every change to a core shape re-pins ``tests/test_core_schema_pins.py``. A minor
bumps :data:`CORE_SCHEMA_MINOR` with a ledger line carrying the sentence above; no fixture is copied and no
step is written. A major is a baseline reset: it bumps :data:`CORE_SCHEMA_VERSION` and
:data:`CORE_BASELINE_VERSION` together with a ledger line, resets :data:`CORE_SCHEMA_MINOR` to 0, regenerates
the frozen fixtures under ``tests/fixtures/core_documents/`` (``scripts/regenerate_core_fixtures.py``), and says
in its release notes that every core document is deleted before deploying it (``EvalStorage.reset_core``). A
durable major instead appends one :class:`CoreUpgrader` to :data:`DURABLE_UPGRADERS`, whose ``from_version`` is
the old major. A step reads every minor of its ``from_version`` up to the newest one released, and obeys four
rules: it is pure (no store, host, clock or randomness); it never touches a field the store addresses the document by,
``host_payload``, ``kind_payload`` or a stored key or digest (``variant_key``, ``context_key``,
``context_components``, ``content_hash``, ``identity_version``), because the store filters, sorts and projects on
the stored bytes before any upgrade runs; a value it cannot derive becomes None, read as "not recorded"; and its
output must validate strictly.

**Hook points this release leaves for later ones**, none of which an older build needs: a mechanical gate that a
minor's schema diff from the pinned shape adds only non-required properties (in ``tests/test_core_schema_pins.py``,
beside the digests it would diff); a write-version pin for rolling a major, which writes the older major through a
downgrader at :meth:`~threetears.evals.schema.base.CoreDocumentModel.to_dict`, where the minor is stamped; and
per-type minors, which turn :data:`CORE_SCHEMA_MINOR` into a mapping by ``doc_type`` so a change to one embedded
shape does not restamp every type.

The document field stays ``schema_version`` in all four spaces; ``doc_type`` says which number it is.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final

from threetears.evals.schema.campaign_upgrade import upgrade_campaign_v15, upgrade_campaign_v16
from threetears.evals.schema.doc_types import DOC_TYPE_FACTS

#: The oldest core major this build reads: always :data:`CORE_SCHEMA_VERSION`, since the core ships no upgrader and a
#: core major is a baseline reset that moves both. Below it a document is pre-release or pre-reset, refused by name.
CORE_BASELINE_VERSION: Final[int] = 15

#: The core version this build writes. Every bump is a baseline reset, appends one line here and moves
#: :data:`CORE_BASELINE_VERSION` with it.
#:
#: - **v15** — the baseline: the first public release's evidence core. Every field a writer always sets is
#:   required; an optional field's ``None`` has one present-day meaning, stated on the field. What a request was
#:   asked for and what it was sent with are two facts under two names: a run's ``judge_asked_settings`` and
#:   ``simulator_asked_settings``, and each call's ``RubricScore.judge_sent_settings``, ``RoleUsage.sent_settings``,
#:   the first score's half of a repeated or second-judge pair and ``OutOfRunSpend.sent_settings``. It replaced the
#:   pre-release v14 baseline in ``v0.67.0-evaladopt.25`` with no upgrader: a v14 document is refused by name as
#:   pre-release, and the rollback floor is ``.25``.
CORE_SCHEMA_VERSION: int = 15
"""The core major this build writes, and the newest a read of a core document accepts."""

#: The core minor this build writes within :data:`CORE_SCHEMA_VERSION`. A minor is additive only (the module's
#: rule), so a read accepts any minor of this build's major. Every minor appends one line here, ending with
#: :data:`MINOR_ADDITIVITY_SENTENCE`; a major resets it to 0.
#:
#: - **v15.0** — the baseline minor.
#: - **v15.1** — a call ledger keeps the calls a tool refused apart from those that succeeded:
#:   ``CallLedger.refused``, an optional list of ``RefusedCall`` (tool, action, params, the refusal's reason, and its
#:   position among the calls), ``None`` by default and read as "no refusal record kept", never as "none refused".
#:   ``ControlEndState.refused`` (a list of ``RefusedCall``, empty by default) lets a control state refusals, so a
#:   refusal check is proven against controls as a call check is. Every call builtin keeps reading successes only,
#:   so no stored verdict moves; ``refused()`` and ``refused_count()`` read the new list and raise on a ledger
#:   without one, and a re-check keeps a stored outcome of either as stored for such a ledger. A ledger stored at
#:   v15.0 reads as keeping no refusal record, which is what it is. ``RubricDim.judge`` (``builtin`` |
#:   ``configured``, default None) declares which judge scores a template dimension; it is left out of the criterion
#:   fingerprint, and of every digest pre-image while it is None, and None reads as "declared before the field
#:   existed", which registration and launch refuse rather than guess. ``EvalResult.judge_cut_short`` (default
#:   ``{}``) records, per dim, a judge reply the provider cut short: its stop reason, the settings the call was sent
#:   with and its token counts, beside the ``judge_error`` line that already says it in words; it is read only for a
#:   dim with no score while ``judge_error`` is set, so an older build's re-judge, which scores the dim without
#:   touching the field, leaves an entry nothing reads.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.2** — sent request settings name a reasoning budget the request could not carry as one:
#:   ``ClientRequestSettings.unsent_reasoning_max_tokens`` (default None, never beside ``reasoning_max_tokens``), set
#:   by a client that sent a budget's effort word where only words are taken (OpenAI's chat completions, a model
#:   that refused a budget). None reads as "no budget went unsent, or the client did not say", which is what every
#:   value stored before it holds; the ``judge_request_settings`` and ``judge_sent_settings`` levels leave it out
#:   while it is None, so no stored level moves.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.3** — a declared question carries its decision rule typed: ``Question.decision`` (a ``DecisionRule`` of
#:   ``RateDrop`` and ``CostLower`` clauses, each read back by its ``kind``; default None: the question states no rule,
#:   or was stored before the field existed), on a campaign's declared design and an analysis's design snapshot. No
#:   rule is read from a question's words any more: a stored question whose text says ``Decision rule:`` reads as
#:   stating none, and its page says so.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.4** — a per-run ceiling stops a run between cells, and the run records it: ``EvalRun.budget_stops`` (a list
#:   of ``BudgetStop``: the currency, the ceiling, what had landed when the stop was decided and once the cells in
#:   flight finished, the cells in flight and the cells never started; default None: no ceiling stopped the run, or it
#:   was stored before the field existed). The cost cap and the metered-call ceiling no longer refuse a call inside a
#:   cell, so ``metered_calls_refused`` (run and cell) is non-zero only for a host that declared no metered tools;
#:   a value stored before this minor keeps the meaning it was written under.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.5** — a comparison's arms record how they shared time: ``EvalRun.arm_schedule``, ``EvalLaunch.arm_schedule``
#:   and ``EvalSweep.arm_schedule`` (an ``ArmSchedule``: ``interleaved``, ``sequential`` or ``concurrent``; default
#:   None: stored before the field existed, or a run its host assembled without a launch). A disclosure only: it is in
#:   no identity, context key or cell, so no stored key moves, and None reads as "not recorded", never as one of the
#:   three. ``EvalSweep.max_concurrent_arms`` keeps its meaning (how many arms ran at once).
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.6** — a failed run says why, when a reader acts on the kind of failure: ``EvalRun.failed_because`` (an
#:   open vocabulary, ``FailedBecause``; today only ``nothing_measured``, written by the job manager when every cell
#:   was excluded for a fault the harness recorded; default None: the run did not fail, failed for another reason,
#:   or was stored before the field existed). A sweep reads it to go on past an arm that measured nothing. In no
#:   identity, context key or digest. An older build reads such a run at this newer minor, keeping the field
#:   unread, so it ends a sweep at that arm as it always did; it never refuses the run.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.7** — a run can be taken up again by another process, and every write says which holding made it:
#:   ``JobLease.epoch`` (default 0: the job's first holding, or a lease stored before the field existed) on every job
#:   record's lease, and ``EvalResult.lease_epoch`` (default 0: written outside a leased run, or stored before the
#:   field existed), the epoch of the run's lease the row was written under. A run's cell result takes an id derived
#:   from its run, case, model and repetition, so one cell has one row; a holding writes a cell's row only where none
#:   is stored or the stored one is from a lower epoch, and a holding whose epoch was passed writes nothing more on
#:   the run. Both fields read 0 where absent, which is what every value stored before them was written under; an
#:   older build ignores them and does not hold to the epoch. ``EvalRun.lifetimes`` (default empty: a run never taken
#:   up again) records each holding of a run taken up again — its holder and epoch, when it began and how it ended,
#:   the cells stored then, the host's labels at its start, the cost cap it ran under, and when its template was
#:   edited for a holding that began after an edit the run's frozen fields show measured nothing
#:   (``RunLifetime.template_edited_at``, default None) — and is in no identity, key or digest.
#:   ``EvalRun.template_digest`` (default None: stored before the field existed, or assembled without a launch) is
#:   the digest of what the run's template said that it measures, frozen at launch; a take-up refuses when it moved, and
#:   keeps refusing a run without it whose template was edited after it began. In no identity or key.
#:   ``EvalResult.superseded_spend_usd`` (default 0: written over nothing, or stored before the field existed) carries
#:   what the cut-short attempts a row was written over spent, which the run's cost cap counts; no cost total reads it.
#:   ``EvalResult.metered_calls`` (default None: a cell run with no metered-call ledger, or stored before the field
#:   existed) is the cell's metered calls, its overwritten attempts' included, which a run taken up again seeds its
#:   metered-call ceiling from. ``EvalResult.account_refused`` (default False: stored before the field existed) marks a
#:   cell the provider account paying for the run refused, which a run taken up again runs again. ``JobLoss.epoch``
#:   (default 0: stored before the field existed) keeps the epoch of the holding that was lost, since a shutdown
#:   releases the lease as it writes the loss; a take-up holds an epoch above it. A sweep records what it launches each
#:   arm with, so one taken up again launches an arm that never launched exactly as it would have:
#:   ``EvalSweep.arguments`` (a ``SweepLaunchArguments``: repeats, judge and simulator pins, cost cap, cell deadline,
#:   case set, latency declaration) and ``SweepArmRecord.arguments`` (a ``SweepArmArguments``: overlays, apparatus
#:   settings, the arm's own judge and simulator), each default None: stored before the fields existed, which a take-up
#:   reads as an arm it cannot launch, and refuses naming it. ``EvalSweep.launch_group_id`` (default None: arms launched
#:   arm by arm, or stored before the field existed, whose interleaved arms' runs carry it) is the group an interleaved
#:   sweep's arms run in, which orders their cells. ``EvalSweep.lifetimes`` (default empty: a sweep never taken up
#:   again) records each holding of a sweep taken up again (``SweepLifetime``: holder, epoch, start, how it ended, the
#:   cap its arms ran under). None is in any identity, key or digest.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.8** — a usage row counts the calls of its role that went unanswered, beside its spend and never inside it:
#:   ``RoleUsage.unanswered_retried`` (a forced tool choice refused, then answered unforced in the same call),
#:   ``RoleUsage.unanswered_lost`` (sent and never answered: the turn ended in error) and
#:   ``RoleUsage.unanswered_reasons`` (each host reason word's count), each default None: not counted, or stored before
#:   the field existed. A piece of background work names the model its responses named:
#:   ``AsyncDelivery.served_model`` (default None: not recorded), folded into the ``inner_agent`` row's
#:   ``served_model``. Each is left out of the document when unset, so a row or an entry setting none is stored byte
#:   for byte as before. None is in any identity, key or digest; the cost readings never read the counts.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.9** — a usage row says why its dollars are unknown: ``RoleUsage.unpriced_reasons`` (default None: no reason
#:   given, the row priced, or stored before the field existed) holds each distinct reason the pricer gave for a call
#:   it could not price, set only beside a ``cost_usd`` of None, which stays unknown and never reads as ``$0``. Left
#:   out of the document when unset, so a row setting none is stored byte for byte as before. A run records when its
#:   cap was checked against estimates: ``EvalRun.cap_checked_on_estimates`` (default None: not recorded, no cap, a
#:   bound on guaranteed rates, or stored before the field existed), True when the arm's largest call was bounded on
#:   rates the host's pricer does not guarantee, left out of the document when unset. Neither is in any identity, key
#:   or digest, and no cost reading reads either.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.10** — an out-of-run ledger row may ledger several calls at once, saying how many and how they were
#:   admitted: ``OutOfRunSpend.calls`` (the calls the row stands for; default None: one call),
#:   ``OutOfRunSpend.unpriced_calls``, ``OutOfRunSpend.raised_calls`` and ``OutOfRunSpend.priced_usd`` (its replies
#:   nothing priced, apart from them its calls whose reply never came, which add nothing, and its priced share, set
#:   exactly with ``calls``; ``cost_usd`` is None whenever a reply is unpriced, and the priced share itself when none
#:   is) and ``OutOfRunSpend.admitted_by`` (what
#:   admitted the calls in words, when not each one's ceiling under ``cap_usd``; default None). A report the report
#:   writer wrote is one such row, every turn it sent counted. Each is left out of the document when unset, so a row
#:   of one call is stored byte for byte as before; the ledger's readers read a row without them as one call.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.11** — a run says which build launched it, what its simulated user was told, and what its host disclosed:
#:   ``EvalRun.package_version`` and ``EvalRun.package_rev`` (the installed 3tears-evals version, and the git commit its
#:   installer recorded; each default None: no metadata, no recorded commit, or stored before the field existed),
#:   ``EvalRun.simulator_prompt_digest`` (the content address of the simulated user's prompts, beside
#:   ``simulator_asked_settings``; default None: no simulated user, or stored before the field existed) and
#:   ``EvalRun.run_disclosure`` (a ``RunDisclosure``: the host's disclosed values and statements about the launch;
#:   default None: none disclosed, or stored before the field existed). Each is left out of the document when unset,
#:   so a run setting none is stored byte for byte as before. None is in any identity, context or variant key, cell or
#:   confound; the disclosure is carried into the bundle, so a run setting one moves its bundle's fingerprint.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.12** — a usage row names the upstream provider that served its token-metered calls, as the replies named
#:   it: ``RoleUsage.served_provider`` (default None: not recorded, a direct provider, or stored before the field
#:   existed), beside ``served_model``, and a key of the row as it is, so calls a router sent to two upstreams are two
#:   rows. Left out of the document when unset, so a row setting none is stored byte for byte as before. In no
#:   identity, key or digest; the bundle's census reads it into each arm's pricing, which no fingerprint covers.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.13** — a model the provider does not serve is a cause of its own: ``EvalResult.model_unserved`` (default
#:   False: stored before the field existed) marks a cell whose candidate call the provider answered that it does not
#:   serve the model named (retired, or a model id it does not know); the cell is excluded with an ``infra_error``
#:   quoting the provider, never judged, and a run taken up again runs it again. ``EvalRun.exhausted_because`` (an open
#:   vocabulary, ``ExhaustedBecause``: ``account_refused`` or ``model_unserved``; default None: the run did not stop
#:   exhausted, or was stored before the field existed, when only the account could stop it) says why an ``exhausted``
#:   run stopped. Neither is in any identity, context key or digest. An older build reads a ``model_unserved`` cell as
#:   the infra exclusion its ``infra_error`` makes it, and an ``exhausted`` run's cause from its ``error_details``,
#:   which name the model; an older build taking such a run up keeps its unserved cells as done, excluded.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.14** — a run's cost cap admits each cell's judge phase before any of its calls is paid for, and the run
#:   records the cells it set aside: ``BudgetStop.cells_not_judged`` (default 0: none set aside, a metered-call stop,
#:   or stored before the field existed) counts the cells that ran but whose judging the cap had too little left
#:   for. Such a cell is stored as any cell whose judging did not finish: each of its dims carries a judge error that
#:   names the cap, which excludes it from every reading and which a re-judge takes up. In no identity, key or
#:   digest. An older build reads the cell as excluded by its judge errors, and the record without the count.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.15** — a cell whose judging the cost cap set aside is marked: ``EvalResult.judging_set_aside`` (default
#:   False: judged, or nothing set it aside, or stored before the field existed). Such a cell is no fault of the
#:   harness: its measures, checks and cost count, and only its judged readings leave it out, under a cause of its own,
#:   ``cost_cap``, which a report names with its remedy (a re-judge). A re-judge clears it. In no identity, key or
#:   digest. An older build reads such a cell as excluded whole by its judge errors, under ``infra``, as it did before
#:   this minor; a re-judge on an older build leaves the mark, which this build reads only while a judge error stands.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.16** — a usage row counts the sends of its calls whose connection broke before any response began and that
#:   were sent again: ``RoleUsage.maybe_billed_sends`` (default None: none counted, its client counts none, or stored
#:   before the field existed), beside ``call_count`` and never in it; the provider may have served and billed each,
#:   and the row's ``cost_usd`` holds none of it. A background delivery names the upstream that served its calls:
#:   ``AsyncDelivery.served_provider`` (default None: not recorded, a direct provider, or stored before the field
#:   existed), filled by the host, never on a substituted delivery. Each is left out of the document when unset, so a
#:   row or entry setting none is stored byte for byte as before. In no identity, key or digest.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.17** — a run's holding records the goal-check proof rules its checks were proved under:
#:   ``RunLifetime.goal_check_proof_rules`` (default None: the run recorded no proofs, or the holding was stored before
#:   the field existed), the launch's on the first holding and the rules a take-up re-proved the run's own checks
#:   under on each later one. A take-up whose re-proof matched moves ``EvalRun.goal_check_proof_rules`` forward to the
#:   rules it re-proved under. Left out of the document when unset, so a holding setting none is stored byte for byte
#:   as before. In no identity, key or digest. An older build reads the run's rules as the one version its proofs
#:   stand under, which the re-proof made true.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.18** — a run records what each of its host's measures counted, and a statement or a re-measure of it is
#:   recorded: ``EvalRun.measure_definitions`` (default None: stored before the field existed, or assembled without a
#:   launch; NOT RECORDED, never "unchanged") is the definition digest of each measure the host declared at launch, by
#:   measure key, and ``ContextComponents.measure_definitions`` is the same map as an additive component of the
#:   context key: composed only where it is non-empty, so every key computed without it is what it was and
#:   ``IDENTITY_VERSION`` stays 25. ``EvalRun.measure_attestation`` (default None: never attested) records a host's
#:   later statement of the definitions a run ran under; ``EvalRun.measure_remeasures`` (default empty: never
#:   re-measured) and ``EvalResult.measure_rereads`` (default empty: its measures are as its cell wrote them) record a
#:   re-measure of the run and the values it replaced on each result. Each is left out of the document when unset, so
#:   a run or result setting none is stored as before. An older build reads a re-measured result's values as its
#:   cell's own and pools an attested or re-measured run on the key its launch stamped, so a host attests or
#:   re-measures only once every reader runs this build.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.19** — an out-of-run call can be a blind read's model reviewer's: ``reviewer``, a new value of the open
#:   vocabulary ``OutOfRunPurpose`` on ``OutOfRunSpend.purpose``, written when a model answers a blind read's sheet
#:   (one call per item). Measurement spend on its own line, never the candidate's and never the judge's. In no
#:   identity, key or digest. An older build refuses a row carrying it unless the row says this minor wrote it, and
#:   then lists the purpose by name beside the ones it knows.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.20** — a judge's evidence can name what its text was rendered from: ``JudgeEvidence.inputs`` (default None:
#:   the strings are the input themselves, as a conversation's transcript is, or the evidence was stored before the
#:   field existed), on ``EvalTrace.judge_evidence``. The report writer's page names its stored document's digest, the
#:   snapshot id it was written over and its open findings' digest, and a pair of pages names both in the order shown.
#:   A recorded judge call over such evidence is keyed by them instead of by its prompt (recording format 4), so a word
#:   a page prints differently moves no recording. Left out of the document when unset, so evidence naming none is
#:   stored byte for byte as before. In no identity, key or digest: ``fingerprint_judged_output`` hashes the three
#:   strings alone, so every label key is what it was. An older build reads such evidence without it, and a re-judge
#:   there keys its calls by their prompts, as it did.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.21** — a host's statement of the model that answered a run's candidate calls is recorded:
#:   ``EvalRun.served_model_attestation`` (default None: never attested, or stored before the field existed) holds
#:   who stated it, when, the model and the results it covers (``result_ids``: those whose candidate rows named no
#:   model when it was made), written by the ``runs_attest`` action. No usage row is rewritten: a reading that pools by
#:   answering model reads those rows through it. Left out of the document when unset, so a run never attested is
#:   stored as before. In no identity, key or digest. An older build reads the run's rows as they were recorded and
#:   pools none of them on the statement, which is what the rows say.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.22** — a judge repeat records how its result was chosen: ``JudgeRepeat.sample`` (default None), on
#:   ``EvalResult.judge_repeats``: ``random`` where every result of the run was asked, in an order the engine drew
#:   (``judge_repeat_work`` with no result named), so the results repeated before any stop are a random draw;
#:   ``selected`` where results were named by id. An arm's re-score noise reads only a random draw's repeats; an
#:   arm whose repeats are none of them one reads ``not available`` (``not_drawn_at_random``, or ``not_recorded``
#:   for a repeat stored before this minor). Left out of the document when unset, so a repeat stored before is stored
#:   byte for byte as before. Evidence in a bundle's fingerprint only where set. An older build reads such a repeat
#:   without it, and reads its self-agreement as it did.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.23** — a row a run taken up again writes over its cell's stored row records what it replaced:
#:   ``EvalResult.written_over`` (default None: written over nothing, or stored before the field existed), ``cut``
#:   where some attempt it replaces was cut while it ran, else ``unanswered`` (a call the account refused, or a model
#:   not served). The count of cells that ran again (``redrawn_cells``) reads it, since the take-up keeps no row of the
#:   cut, and an engine family discloses that count. Left out of the document when unset, so a row written over
#:   nothing is stored byte for byte as before. In no identity or key. Evidence in a bundle's fingerprint only where set,
#:   so no stored fingerprint moves: a row taken up before this build carries none, and a bundle over it fingerprints as
#:   it did (and counts fewer cells run again, a lower bound it does not flag); a row taken up under this build carries
#:   it from its first write, so a bundle over it is fingerprinted with it from the start. An older build reads such a
#:   row as the cell's one answer, which it is, and counts no cell run again for it, which only its disclosure misses.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.24** — claim grading's stored shapes (#1287): a trace may carry ``EvalTrace.claim_evidence``
#:   (``ClaimEvidence``: the host's segmentation, its segments with their units, the documents claims are checked
#:   against, each case document naming the case documents it overrides in ``EvidenceDocument.overrides``, left out
#:   while empty, and an opaque session record) and ``EvalTrace.claim_grades`` (criterion -> ``ClaimGrade``: its calls, its
#:   numbered evidence, every ``GradedClaim``, every ``WebCheckRecord`` (one per check, which a restatement shares) and
#:   ``web_loss`` and ``web_replayed``, each left out while unset), beside its judge evidence and never in it,
#:   and without it: a cell of an unjudged kind may carry claim evidence. A result may carry
#:   ``EvalResult.claim_tallies`` (criterion -> ``ClaimTally``, whose ``grounded`` says the criterion asks
#:   groundedness, so every reading is read off the tally with no template in hand, whose ``ground_loss`` records a
#:   ground step lost alone, costing only the groundedness reading, as ``ClaimGrade.ground_loss`` records it on the
#:   grade (``documents_undeclared`` where the evidence declares no documents under ``grounded_in``), whose
#:   ``web_loss`` records a web step lost alone, costing only the web's decisions, as ``ClaimGrade.web_loss`` records
#:   it, and whose ``silent`` marks a cell whose candidate said nothing: its evidence holds no segment, its grade makes
#:   no call, and it carries no claim reading and no loss) and
#:   ``EvalResult.claim_failures`` (criterion -> a ``ClaimLoss``, an open vocabulary), beside
#:   ``EvalResult.claim_fingerprints`` (criterion -> the definition the cell was due to be graded under, tallied or
#:   lost) and ``EvalResult.claim_rescores`` (each re-judge of its claim criteria, a ``ClaimRescore``, whose
#:   ``web_steps`` names the completed criteria whose lost web step alone it finished, and ``skipped`` those lost to the
#:   trace's cap it left as stored). Each is left
#:   out of the document while unset, so a trace or result carrying
#:   none is stored byte for byte as before. In no identity, key, label key or digest: ``fingerprint_judged_output``
#:   reads ``JudgeEvidence`` alone, and the batch read of judge evidence keeps its named fields alone. A trace may carry
#:   ``EvalTrace.claim_losses`` (criterion -> ``ClaimLossRecord``: its ``calls``, each a ``ClaimLossCall``, a
#:   ``ClaimCall`` with its ``step`` and the ``reason`` it named to the model, and the ``failure`` that lost it), for
#:   each criterion that lost the cell or a step, left out while empty. A trace's claims
#:   payload holds at most ``CLAIM_TRACE_BYTES`` (3 MiB), its documents at most ``CLAIM_DOCUMENT_BYTES`` (1 MiB). An
#:   older build reads such a trace or result under its newer-minor tolerance, keeps the fields and writes them back.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.25** — a run and a launch state what they spent for, and which schedule launched them; and a new core type,
#:   a schedule's slot. ``EvalRun.spend_mode`` and ``EvalLaunch.spend_mode`` (``SpendMode``, a closed vocabulary:
#:   ``apparatus``, ``decision``, ``monitoring``; default None: not stated, a document stored before the field existed)
#:   are written by the engine on every launch, ``apparatus`` for a launch that states nothing; ``EvalRun.schedule``
#:   and ``EvalLaunch.schedule`` (``ScheduleStamp``: ``schedule_id``, ``version``, ``fire_id``; default None) name the
#:   schedule that launched them. Each is left out of the document when unset, so a document setting none is stored
#:   byte for byte as before. In no identity, key or digest. ``eval_schedule_fire`` (``EvalScheduleFire``) records
#:   what one tick decided for one slot of a schedule and how its launch ended. An older build reads a run or launch
#:   at this minor under its newer-minor tolerance and keeps both fields; it never reads the new type (every read
#:   selects by ``doc_type``), and its core reset and wipe do not reach it (a new doc type's two disclosed costs).
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.26** — a result records the cut its claim tallies are counted under: ``EvalResult.claim_cut`` (a ``ClaimCut``:
#:   the name its claim evidence records, or the cut a re-measure re-cut the cell into with each segment's unit and tags
#:   under it; default None, left out while unset, so a result stored before it is stored byte for byte as before),
#:   written whenever the cell's claims phase had evidence, graded or lost. The cut is part of the definition of every
#:   per-unit reading and of every reading a host derives from a claim criterion: a run's measure-definition level
#:   composes the cuts its cells were counted under, so runs counted under two cuts never pool, and a run holding a
#:   claim tally with no recorded cut pools with nothing until a re-measure records it from the cell's trace.
#:   ``MeasureReread`` gains ``cut`` (a ``CutReread``: the cut before, and the tallies it replaced), and may then read
#:   no measure; ``MeasureRemeasure`` gains ``cuts_recorded`` and ``recut`` (left out while 0). In no identity, key, label key or digest. An
#:   older build reads such a result under its newer-minor tolerance and keeps the field, and pools it as it always did.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.27** — a claim tally records how many asserted world claims read true: ``ClaimTally.asserted_true`` (default
#:   None, left out while unset, so a tally stored before it is stored byte for byte as before), which the true,
#:   undetermined and decided-false readings need and no other count gives; a tally without it carries none of the
#:   three. In no identity, key, label key or digest. An older build reads such a result under its newer-minor
#:   tolerance and keeps the field.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.28** — a claim whose ground citation cannot be repaired is left unresolved, and its ground step stands:
#:   ``GradedClaim.unresolved`` (default False), ``GradedClaim.unresolved_failure`` and
#:   ``GradedClaim.unresolved_reply`` (default None: the check its last ground answer failed, and that answer as the
#:   grader gave it), each left out while unset, so a grade stored before them is stored byte for byte as before. An
#:   unresolved claim reads ``grounded`` False with no ground citation. ``ClaimJudgeCounts.unresolved_specific``
#:   (default 0, left out while 0) counts the asserted specific ones; a tally stored before it reads 0, which is true,
#:   since then such a claim lost the cell its ground step. ``ClaimTally.ground_asked`` (default False, left out while
#:   False) records that the ground step made a call, which alone gives a cell an unresolved share; a tally stored
#:   before it has none. An empty grader reply is stored as the empty string it was. The open vocabulary
#:   ``ClaimLoss`` gains ``unresolved_over_ceiling``: a ground step lost alone because more of the cell's asserted
#:   specific claims were left unresolved than the larger of 10% of them or 2; on such a grade each unresolved claim
#:   keeps its failure and reply, ``grounded`` None, and its tally counts none unresolved. In no identity, key, label
#:   key or digest. An older build reads an unresolved claim as not grounded, which it is, and keeps the fields and the loss
#:   under its newer-minor tolerance. A claim citation, and a web check's record, cite by sentence or row ids:
#:   ``ClaimCitation.ids`` and ``WebCheckRecord.ids`` (default empty, any number of one piece of evidence; a reply
#:   naming several pieces in one citation is stored as a citation of each) with
#:   ``spans`` (default empty: each id's code-point offsets into the stored text it is cut from, a passage's into its
#:   document's whole text, None for a title) and ``text`` (default None), the cited sentences as the evidence holds
#:   them; ``value_words`` and ``subject_words`` (default None) store the words the grader says it relied on, as it
#:   gave them, never checked. ``ClaimGrade.documents`` (default empty, each a ``DocumentDigest``: a document id and
#:   the SHA-256 of its exact text) and ``ClaimGrade.segment_sha256`` (default empty, one per output segment, of its
#:   text as held: ``Segment.text``, trimmed of leading and trailing whitespace when built) name the texts those spans
#:   and each claim's ``start`` and ``end`` index. Each is left out while unset. A citation by ids
#:   stores no ``quote`` (optional before it); a web check still stores its ``quote``, the cited text's first
#:   CLAIM_QUOTE_CHARS characters, and a ``value_span`` over the whole of it, so an older build reads what decided it.
#:   A result graded again under a later claim definition than it was graded under records it:
#:   ``EvalResult.claim_regrades`` (default empty, left out while empty), each a ``ClaimRegrade`` (``criteria``,
#:   ``fingerprints``, ``lost``, ``judge_model``, ``usage``, ``cost_usd``, ``rejudged_at``) whose ``prior`` keeps, per
#:   criterion, a ``ClaimRegradePrior``: the fingerprint, and tally or loss, it replaced; the grade it replaced is kept
#:   on the trace, ``EvalTrace.claim_grades_replaced`` (default empty, left out while empty, counted in
#:   ``CLAIM_TRACE_BYTES`` beside the live grades: criterion -> the grades replaced, oldest first). Read for its spend and never as a reading:
#:   no reader pools a prior tally or a replaced grade. In no identity, key, label key or digest. Such a re-grade
#:   searches nothing: a claim it nominates that no stored web check is of reads ``web`` ``skipped_cap`` with
#:   ``GradedClaim.web_unstored`` (default False, left out while False) naming why, counted apart in
#:   ``ClaimJudgeCounts.web_unstored`` (default 0, left out while 0); a check it re-read that was made of another
#:   proposition names it, ``WebCheckRecord.searched_for`` (default None, left out while None); and the grade and its
#:   tally record that its web step read the cell's stored checks, ``ClaimGrade.web_stored`` and
#:   ``ClaimTally.web_stored`` (default False, left out while False), which the claim definitions coordinate reads, so
#:   such web readings pool apart from a live search's. A build at core minor
#:   27 or below reads such a result's new tally, fingerprint and grade as it reads any, and keeps the record, the
#:   replaced grades and the new fields under its newer-minor tolerance, leaving the re-grade's spend out of a
#:   budget and reading such a claim as ``skipped_cap``, which it is. The same-minor builds before them (below) refuse
#:   each of the three as they refuse the record. The builds of this
#:   line at this same minor 28 from before these two fields (the claims-unresolved chunk builds pushed before the
#:   re-grade) do NOT: the tolerance reaches only a newer minor, so they refuse a result carrying ``claim_regrades`` and a
#:   trace carrying ``claim_grades_replaced`` (``extra_forbidden``, naming each). A host that rolls back to such a pin
#:   after applying a re-grade cannot read the re-graded cells; the line is deployed and rolled back as one, and rolled
#:   back past only to minor 27 or below.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.29** — an evidence document carries the host's text map onto its sources: ``EvidenceDocument.source``
#:   (a ``TextMap``: a default source ``document`` and ``pieces``, each a ``TextMapPiece``; default None, left out while
#:   unset, so a document stored before it is stored byte for byte as before). A source document is named ``doc_`` and
#:   the SHA-256 of its exact UTF-8 text. Each piece sits at ``at``, code points [start, end) of the document's text,
#:   and is a span of a source (``from``, ``decoder``, and ``document`` where it is not the default), a ``literal`` the
#:   host wrote, or the ``text`` a host's ``rule`` wrote. The decoder is the open vocabulary ``TextDecoder``
#:   (``TEXT_DECODERS``: ``identity@1``, ``json_string@1``), read only to check a span's lengths, and a decoder a newer
#:   minor adds has no length rule here. Checked when built and refused, naming the piece: pieces that do not cover the
#:   text exactly and in order, an empty piece, a literal or rule text that is not the text at its place, a rule label
#:   not ``<name>@<version>``, a span's lengths its decoder cannot give, a malformed range or document id, or more than
#:   ``TEXT_MAP_PIECES`` (16,384) pieces. Provenance only: in no identity, key, label key or digest, the claim evidence
#:   digest a grade names included, which leaves each document's map and the record of their drop out of its
#:   pre-image. A map yields at the byte caps, so it never costs a grade: documents are measured against
#:   ``CLAIM_DOCUMENT_BYTES``, and the trace against ``CLAIM_TRACE_BYTES``, without their maps for every decision (the
#:   evidence's check, the runner's evidence-alone check, the web checks a grade keeps, a re-grade's room). Where the
#:   trace would not also hold the maps, every map in the cell is dropped before it is stored, and the drop recorded:
#:   ``ClaimEvidence.maps_dropped`` and ``ClaimTally.maps_dropped`` (default False, left out while False), which a
#:   report names as a method caveat (``claims_maps_dropped``) and no reading reads (a tally's evidence fingerprint
#:   leaves it out while False). Every decision reserves the 20 bytes the drop's record takes, mapped or not, so a
#:   cell is decided alike with a map or without and a stored trace never passes the cap: the claims cap is so 20
#:   bytes tighter for every cell. A stored trace is read as stored, maps and all, never refused for them and never
#:   changed, even one whose maps would not fit (a 15.28 build can write one back); only a write decides a drop,
#:   with the reservation, so its next write drops them and records it. A re-cut whose documents differ
#:   from the stored ones in their maps alone changes no document. An older build reads a trace carrying a map, or a
#:   drop, under its newer-minor tolerance, keeps each where it was read and writes it back.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.30** — a new core type, a result's re-grade guard: ``eval_regrade_guard`` (``EvalRegradeGuard``), one per
#:   result at ``regrade_guard_doc_id(result_id)`` in the result's scope, holding ``result_id``, ``holding`` (a
#:   ``JobLease``: the re-grade holding it and when it lapses in the store's time; None once released) and
#:   ``taken_at``. A claims re-judge or re-grade (``rejudge_result``) takes it before its first read, renews it while
#:   it runs and releases it when it ends, so one re-grade applies to a result at a time in any process, and a holder
#:   that crashed frees it within one lease. No other core shape moves but each type's ``schema_minor`` default, so a
#:   document a 15.29 build stored is stored byte for byte as before. An older build never reads the type (every read
#:   selects by ``doc_type``) and does not honour the guard: a re-grade it applies runs beside one this build holds, so
#:   the line is deployed as one; its core reset and wipe do not reach the type (a new doc type's two disclosed costs).
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.31** — a sweep records what it spends for: ``SweepLaunchArguments.spend_mode`` (``EvalSweep.arguments``; a
#:   ``SpendMode``, default ``apparatus``: a sweep stored before the field launched its arms as apparatus, and a take-up
#:   reads it so). It is stamped on every arm's run (``EvalRun.spend_mode``) and on an interleaved sweep's launch group,
#:   and a take-up launches an arm that never launched under it. No other core shape moves but each type's
#:   ``schema_minor`` default, so a document a 15.30 build stored is stored byte for byte as before. An older build
#:   reads a sweep carrying the field under its newer-minor tolerance, launches any arm it takes up as apparatus, and
#:   writes the field back as it read it.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.32** — a run's cost-cap stop record states the first hold the cap refused: ``BudgetStop.refusal`` (a
#:   ``HoldRefusal``: ``phase``, ``rubric_dims`` or ``claim_criterion``; ``criterion``, the claim criterion for the
#:   latter; ``cause``, the closed ``HoldRefusalCause``: ``short`` (the cap had too little left for a priced hold),
#:   ``unpriced_phase`` (the phase, or a call or bill of it, could not be priced, and the run's spend reached the cap),
#:   ``unpriced_running`` (the running cells' spend could not be priced) or ``unpriced_result`` (a recorded result's
#:   spend could not be priced); ``hold``, the phase's price ceiling in dollars wherever it was priced; ``left``, what
#:   the cap had left for it, for ``short`` alone). Absent when no hold was refused, and left out while absent, so a
#:   record stored before it, or one whose stop refused no hold, is stored byte for byte as before. Disclosure only: in
#:   no identity, key, label key or digest, and no reading reads it. An older build reads a run carrying it under its
#:   newer-minor tolerance and writes it back.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.33** — an item the claim extraction cannot repair is dropped and counted, and the criterion stands:
#:   ``ClaimGrade.dropped`` (default empty, left out while empty), each a ``DroppedClaim`` (``segment``, ``claim``,
#:   ``excerpt``, ``scope``, ``specific``, ``hedged``, ``attributed``, ``restates`` and ``failure``: the item as the
#:   model last gave it, its tags its own, and why it was dropped), so a grade stored before it is stored byte for byte
#:   as before. ``ClaimTally.dropped`` and ``ClaimTally.dropped_specific`` (default 0, left out while 0) count them for
#:   the cell, the second the world items tagged specific and neither hedged nor attributed; a tally stored before them
#:   reads 0, which is true, since then such an item lost the criterion. Past the larger of 10% of the items listed or
#:   2 the criterion is still lost as ``repair_budget_spent``. A result records which claim step raised a criterion's
#:   loss: ``EvalResult.claim_failure_steps`` (criterion -> a ``ClaimFailureStep``, the open vocabulary
#:   ``CLAIM_FAILURE_STEPS``: ``extract``, ``truth``; default empty, left out while empty), whose every key is a
#:   criterion in ``claim_failures``; a loss no claim step raised has none, and none is back-filled. In no identity,
#:   key, label key or digest. An older build reads a dropped item, the counts and the steps under its newer-minor
#:   tolerance, keeps them and writes them back; it reads the grounded share without the dropped items in its
#:   denominator, the upper side of what this build reads, and no drop count.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.34** — a sweep records which set-up of its arm each arm launches as: ``SweepArmArguments.replicate`` (an
#:   integer from 1, default 1, left out while 1), so a sweep taken up again launches an arm set up again as an A/A
#:   check as the sweep would have, and an arm stored before it reads as its first set-up, which it was. In no identity,
#:   key, label key or digest: the run it launches records its replicate on ``EvalRun.apparatus_settings``, which is
#:   where every read takes it from. An older build reads it under its newer-minor tolerance and writes it back; one
#:   taking such a sweep up launches the arm as its first set-up.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.35** — a claim tally records how a cell's web budget reached its units: ``ClaimTally.web_units`` (default
#:   empty, left out while empty), each a ``ClaimUnitWeb`` (``unit``, an integer or None for the claims outside every
#:   unit; ``nominated``, the unit's world claims that restate nothing the judge nominated for the web check;
#:   ``checked``, how many of them were checked), one per unit holding a nominated claim, in unit order, None last,
#:   counted under the cut the result records. The web budget is now spread across units (round-robin, each round's
#:   unit order drawn from the cell's claims), which moves every web criterion's fingerprint, so cells checked before
#:   and after are two definitions and never pool; no stored value changes meaning. In no identity, key, label key or
#:   digest; a bundle's tally fingerprint leaves the field out while empty. A tally stored before it reads empty, and a
#:   re-tally of its grade fills it. An older build reads it under its newer-minor tolerance and writes it back.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.36** — an out-of-run ledger row can be a provider's unit other than a model call:
#:   ``OutOfRunSpend.provider_unit`` (default None, left out while None), ``query`` for a search a claims re-check
#:   sent to the host's web search port, the row's ``model`` then naming the port's identity. A row with one carries no
#:   tokens. Its cost, ceiling and cap read as every row's, so an out-of-run total sums it; the spend report counts it
#:   apart from model calls (``OutOfRunSpendTotals.n_searches``). In no
#:   identity, key, label key or digest. A row stored before it is a model call, as it always was. An older build reads
#:   it under its newer-minor tolerance and writes it back.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.37** — a result records what each unit-scoped rubric dimension's judge left on each unit of its cut:
#:   ``EvalResult.unit_scores`` (dimension -> ``UnitDimScores``: ``segmentation``, the cut's name; ``judge_config_id``,
#:   what asked every unit; ``units``, one ``UnitScore`` per unit in order, each holding exactly one of ``score`` (a
#:   ``RubricScore``), ``cannot_tell`` and ``error``; default empty, left out while empty), so a result stored before
#:   it is stored byte for byte as before. Each unit's score carries its own label key, over the unit's evidence as the
#:   judge read it. In no identity, key or digest; a unit's failure is never a ``judge_error``. An older build reads a
#:   result carrying it under its newer-minor tolerance, keeps it and writes it back; it reads no unit dimension's rate.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.38** — a cell's claim evidence may carry what its unit dimensions' judge must know beside the case material:
#:   ``ClaimEvidence.unit_material`` (a text, or None; default None, left out while None), one for the whole cell,
#:   which only a unit dimension's calls read (#1566). So a trace without one is stored, measured and digested byte for
#:   byte as before. It is outside the claim evidence digest, since no claims call reads it, so an older build's digest
#:   of evidence carrying one is this build's; it is counted in ``CLAIM_TRACE_BYTES``. It reaches a unit score's label
#:   key through the evidence the unit's judge read (``unit_judge_evidence``), and no other key, identity or digest. An
#:   older build reads a trace carrying it under its newer-minor tolerance, keeps it and writes it back.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.39** — a claim's grade may say a criterion nominated it for the web check (#1587): ``GradedClaim.nominated_by``
#:   gains ``criterion`` beside ``judge``, for a world claim no case evidence cites that the judge does not doubt, on a
#:   grade whose criterion's web budget nominates ``uncited`` claims (``WebBudget.nominate``, durable v17.22). The
#:   grade's validator holds both: ``judge`` with ``suspect``, ``criterion`` with neither ``suspect`` nor a truth
#:   citation. A grade of every criterion that does not opt in is stored, measured and digested byte for byte as
#:   before, and every criterion that does not opt in keeps its fingerprint; one that does takes a fingerprint of its
#:   own, so its cells never pool with the default's. **A recorded exception to the closed-vocabulary rule**:
#:   ``nominated_by`` is closed, so a new value is a major by the rule above, and this ships as a minor by the
#:   owner's ruling of 2026-12-18, since a core major is a baseline reset that deletes every stored core document. A
#:   v15.38 build refuses, by name (``nominated_by``), a trace holding a claim a criterion nominated:
#:   the sentence below is false for such a trace, and true for every other document of this minor. A host that has
#:   graded under ``uncited`` does not roll back past this build.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.40** — a claim tally says why its undetermined claims are undetermined (#1587):
#:   ``ClaimTally.undetermined_causes`` (default None, left out while None, so a tally stored before it is stored byte
#:   for byte as before), an ``UndeterminedCauses`` counting each asserted world claim that reads unverifiable under
#:   the first cause that holds for it: ``conflict`` (case evidence on both sides), ``unsettled`` (checked on the web),
#:   ``skipped`` (nominated and not checked), ``lost`` (left by a failed web step) and ``unsearched`` (never sent to
#:   the web). The five add up to the asserted claims neither true nor contradicted, so the record needs
#:   ``asserted_true``. Five diagnostic readings read it; a tally without it carries none of them. Beside it,
#:   ``ClaimJudgeCounts.web_skipped_criterion`` (default 0, left out while 0) counts, of ``web_skipped`` less
#:   ``web_unstored``, the claims the criterion nominated, so the skipped-claims caveat counts only the judge's; a tally
#:   stored before it reads 0, true before v15.39, when no criterion nominated a claim, but not of a v15.39 tally under
#:   ``uncited``, whose unchecked nominations read 0 until its cell is counted again. Neither is in any
#:   identity, key, label key or digest; a bundle's tally fingerprint leaves each out while unset. An older build reads
#:   such a result under its newer-minor tolerance and keeps the fields.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.41** — a claim says whether a cut left it unchecked (#1604): ``GradedClaim.web_cut`` (default False, left out
#:   while False), True for a claim within the cell's web budget that the cost cap, the criterion's hold or the deadline
#:   stopped the web step before. ``ClaimJudgeCounts.web_skipped_criterion`` no longer counts such a claim. A grade
#:   stored before it does not say, and keeps its reading. In no identity, key or digest.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.42** — a run says whether its results are priced (#1411): ``EvalRun.results_priced`` (default None, left out
#:   while None), whether any result the run stored carries a cost, written with ``completeness`` as its loop ends and
#:   cleared when it is taken up again or one of its results is deleted. None is not recorded: count the results. It is
#:   read only to name the closest priced run in an unpriced estimate's reasons, and moves no price and no refusal. In no
#:   identity, key or digest. A v15.41 build that takes such a run up again, or deletes a result of it, keeps what the
#:   run said, so until this build runs it again those reasons may name another run, or none.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.43** — a cell's claims say whether anything could check them for truth (#1303): ``ClaimGrade.truth_sourced``
#:   and ``ClaimTally.truth_sourced`` (default None, left out while None). False where the cell had no key fact, case
#:   document or web search: it then carries no false-claims reading, never 0. None is not recorded, on every grade
#:   stored before it and on a silent cell. A v15.42 build keeps the field opaquely and reads such a cell's false-claims
#:   figure as it did before. In no identity, key or digest.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.44** — a run says the most one trial's judging could have been billed: ``EvalRun.largest_judging_hold_usd``
#:   (default None, left out while None), the largest price ceiling a judge phase asked the run's cost cap to hold,
#:   written with ``completeness`` as its loop ends. None is not recorded. It is read only by a launch estimate, to name
#:   a cap a run like it finishes under, and moves no price and no refusal. In no identity, key or digest.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
CORE_SCHEMA_MINOR: int = 44
"""The core minor this build writes; a read of this build's major at a newer minor keeps what it does not know."""

#: The sentence every minor's ledger entry ends with, verbatim: what makes trusting a newer minor legitimate. When
#: it is false for a change, the change is a major, except for a field inside an opaque payload, whose entry says
#: which read it is false for (the module docstring states the exception and its conditions).
MINOR_ADDITIVITY_SENTENCE: Final[str] = (
    "An older build that ignores this field reads the document correctly, and its writes leave it true."
)

#: The version every regenerable document is written under, the cassette apart (:data:`CASSETTE_SCHEMA_VERSION`),
#: and the only one a read of one accepts.
#:
#: - **v9** — the pre-release baseline (``.21`` to ``.24``); no release reads it.
#: - **v10** — the first public release's regenerable shapes (from ``v0.67.0-evaladopt.25``): a judge's identity
#:   includes the request settings its calls were sent with, so a stored judge profile carries
#:   ``judge_sent_settings`` and its id derives from it, and an analysis's evidence tiers, agreements and bundle carry
#:   it on every judge they name. Profiles and analyses regenerate from the core; nothing is upgraded.
#: - **v11** — the report is code's (from ``v0.68.0-evaladopt.26``): an analysis stores the evidence bundle it was
#:   written over (``EvalAnalysis.bundle``); its memo has no headline, summary or chart (``AuthoredAnalysis`` and
#:   ``FindingResolution`` lose them) and each finding names the trials it is drawn from (``Finding.trials``). A v10
#:   analysis is refused on read and regenerated. A stored bundle is read at its own ``schema_version``, so a later
#:   bundle shape bumps this version too.
#: - **v12** — one memo per campaign: an analysis covers every aspect of its campaign
#:   (``EvalAnalysis.aspects``, each with its own frozen bundle, decision surface, variant and run indexes and
#:   coverage), and freezes what the campaign adds over them (``EvalAnalysis.campaign_bundle``: question, arms,
#:   floors, code's readings across aspects). Its memo is ``AuthoredCampaignAnalysis``: findings across aspects, one
#:   recommendation (an arm, reasons, confidence, the findings it rests on, every broken floor it is made over), a
#:   short summary per aspect and next steps; ``decisions`` and ``questions`` are gone. Each resolved evidence row
#:   names its aspect (``EvidenceRow.aspect``), and ``design_snapshot`` is the campaign's declaration
#:   (``CampaignDeclaration``), always present. The bump refuses every regenerable document but the cassette: a v11
#:   analysis, insight and judge profile are refused on read. Assembling a campaign's evidence reads the subject's
#:   insight ledger, so a store holding a v11 insight refuses ``analysis_generate``, ``analysis_estimate`` and a
#:   code-only ``report_read`` over that subject until it is cleared: the operator step is
#:   ``EvalStorage.drop_derived(scopes)``, which deletes the analyses, insights and judge profiles of the named scopes
#:   and leaves cassettes and every kept and durable document in place. An analysis and its insights regenerate by
#:   generating again; a judge profile only when the operator runs ``judge_profiles_record`` over its runs, which the
#:   drop returns (``DerivedDropped.judge_profiles``) — until then a campaign that took its judges' tier from it reads
#:   its own evidence's tier. The refusal of an old document names this step.
#: - **v13** — the memo reads across its aspects: ``AuthoredCampaignAnalysis.summary``, the writer's read across every
#:   aspect, required of every kind (a measurement's and a no-clear-winner choice's memo included), which the
#:   campaign's page opens on after code's warnings. A v12 analysis has no summary to read, so it is refused on read,
#:   never given an empty one, and the operator step is v12's: ``EvalStorage.drop_derived(scopes)``, then generate
#:   again. Insights and judge profiles are refused with it, as every regenerable bump refuses them.
#:
#:   Within v13, the report planner writes every new analysis, with no bump, because nothing stored changes: a planned
#:   analysis holds no memo (``EvalAnalysis.document`` None) and names its plan (``EvalAnalysis.report_plan_id``, None
#:   on every memo), a new regenerable type stored beside it (``eval_report_plan``, swept by ``drop_derived``). Every
#:   v13 memo stored before it reads and renders as it did. A bump here would refuse them, so none is taken; a build
#:   from before the planner refuses a planned analysis on read (a field it does not know), which is the regenerable
#:   rule's own answer, and never misreads it.
#:
#:   Within v13 too, the report planner and its plan model are retired, with no bump, because nothing stored changes:
#:   no generation writes a plan, and a stored ``eval_report_plan`` keeps its shape, its plan held verbatim and no
#:   longer validated as a plan on read. Loosening a check refuses nothing it accepted, so every stored plan still reads,
#:   and ``drop_derived`` and ``analysis_delete`` still sweep it.
#:
#:   Within v13, no generation writes a memo, with no bump, because nothing stored changes: the memo writer is retired,
#:   and a memo stored before it is held as the JSON it was stored as (``EvalAnalysis.document`` loosened to verbatim
#:   JSON), never validated as a memo and never read; every door lays its analysis out as code's page with the retired
#:   writer's line. Loosening the field refuses nothing it accepted, so every stored v13 analysis still reads, and a
#:   build from before it reads everything it writes, since it writes no new field.
REGENERABLE_SCHEMA_VERSION: int = 13
"""The version every regenerable document but the cassette is written under, and the only one a read of one accepts.

A bump is a drop: regenerable documents written under the old version are refused on read
(:data:`~threetears.evals.schema.models.SchemaVersion`) and regenerated from the core, never migrated. It governs
the analysis, the insight, the judge profile, the report plan and the report snapshot, never the cassette
(:data:`CASSETTE_SCHEMA_VERSION`) nor a report document or session (:data:`REPORT_DOC_SCHEMA_VERSION`).
"""

#: The version every cassette is written under, and the only one a read of one accepts. It moves only when the
#: cassette's own format changes (the fields of :class:`~threetears.evals.schema.models.EvalCassette`), never with
#: :data:`REGENERABLE_SCHEMA_VERSION`; a recorded payload that no longer rebuilds as its tool's type is the replay
#: seam's refusal, not a version.
#:
#: - **v1** — the baseline: the first public release's cassette format.
CASSETTE_SCHEMA_VERSION: int = 1
"""The version every cassette is written under, and the only one a read of one accepts.

A bump is a drop: a cassette written under the old version is refused on read
(:data:`~threetears.evals.schema.models.CassetteSchemaVersion`), and the corpus is re-captured (a new capture run,
so a new corpus), never migrated. Bump it only for a change to the cassette's own format, since every bump spends
the third-party quota of every corpus again.
"""

#: The version every stored report document and report session is written under, and the only one a read of one
#: accepts: a space of its own, apart from :data:`REGENERABLE_SCHEMA_VERSION`, so a change to the report writer's
#: stored record refuses report documents and their sessions and never an analysis, an insight, a judge profile, a
#: report plan or a snapshot. A stored report document is read strictly (``kernel/report_doc.py``), so a change
#: to its document, its generation record or its sessions that an older document would not read whole under moves this number, and a stale one is refused by its version
#: alone, before its body is read, with the remedy to drop it (``EvalStorage.drop_derived(scopes)``) and write the
#: report again.
#:
#: - **v13** — the first report documents (``eval_report_doc``), written under the shared regenerable version, with
#:   every session the writing loop began held whole in ``generation["sessions"]``.
#: - **v14** — the report's own version space, and sessions in their own documents: each session is stored as an
#:   ``eval_report_session`` (one per session, keyed by its report and its name), and the generation record (format
#:   2) names each by ``{digest, turns, ref}``, so a listing of report documents loads no session. The generation
#:   record's tally says how each turn was admitted and why it went unpriced: every turn carries
#:   ``admitted_on_estimate`` (its dollar budget checked it against a bound on rates the host does not guarantee, or a
#:   catalogue row's), and every sum carries ``admitted_on_estimate`` (how many such turns) and ``unpriced_reasons``
#:   (each distinct reason a pricer gave), which the made line reads. A v13 report document is refused on read by its
#:   version; no host stores report documents yet, so the bump drops nothing in production.
#: - **v15** — a document says its answer on a short page one: ``compare`` (the arms and measures page one's table
#:   compares with the control), ``also_tested``, an entry's own ``title`` and three slot words
#:   (``what_explains_it``, ``in_its_favour``, ``against_it``); ``lede`` may be null, and at most four entries stand
#:   where eight did. A v14 document names nothing to compare, so it is refused by its version and its report written
#:   again; the analyses, snapshots and insights beside it are untouched. Later, under the same number: ``tests``, what
#:   each aspect tests, left out while empty. It is the one change of shape that did not move the number: a v15
#:   document without it is whole, so a bump would have dropped every stored report for a field it may lack. A build
#:   from before it refuses a document that holds it as an extra field, so every reader is upgraded first.
REPORT_DOC_SCHEMA_VERSION: int = 15
"""The version every report document and report session is written under, and the only one a read of one accepts.

A bump is a drop: a report document or session written under the old version is refused on read and the report is
written again from a fresh snapshot, never migrated. It governs ``eval_report_doc`` and ``eval_report_session`` only,
so :data:`REGENERABLE_SCHEMA_VERSION` does not move with it.
"""

#: The kept documents, by ``doc_type``: the ``kept`` entries of
#: :data:`~threetears.evals.schema.doc_types.DOC_TYPE_FACTS`, derived so the registry is the one place a type's
#: lifecycle is decided. Embedded shapes (a result's rubric scores, usage rows and goal-state outcomes, a run's
#: context components and subject snapshot, a ledger's calls, a sweep's arms) are core through their parent.
CORE_DOC_TYPES: Final[frozenset[str]] = frozenset(
    doc_type for doc_type, facts in DOC_TYPE_FACTS.items() if facts.lifecycle == "kept"
)

#: What people author, by ``doc_type``: the ``durable`` entries of
#: :data:`~threetears.evals.schema.doc_types.DOC_TYPE_FACTS`, derived as :data:`CORE_DOC_TYPES` is. Embedded shapes
#: (a template's rubric dims, a rating's rated content, a campaign's arms, aspects, designs and floors) are durable
#: through their parent.
DURABLE_DOC_TYPES: Final[frozenset[str]] = frozenset(
    doc_type for doc_type, facts in DOC_TYPE_FACTS.items() if facts.lifecycle == "durable"
)

#: Every ``doc_type`` a core baseline reset deletes: the core and every regenerable type, and never a durable one.
#: What ``EvalStorage.reset_core`` and ``RoutedDocumentStore.reset_core`` sweep, so a host names no table.
CORE_RESET_DOC_TYPES: Final[frozenset[str]] = frozenset(DOC_TYPE_FACTS) - DURABLE_DOC_TYPES

#: The fields every core document is addressed by in the store.
_ADDRESSED_EVERYWHERE = frozenset({"id", "doc_type", "schema_version", "scope_id"})

#: Per core type, every field the store reads on the stored bytes, before any upgrade: what a query filters or
#: orders on, what a projection keeps, and what a partial write merges. An upgrader may not touch one, since
#: an old document's value is what the store matches; renaming one needs a decision and a rewrite of the store.
CORE_ADDRESSING_FIELDS: Final[Mapping[str, frozenset[str]]] = MappingProxyType(
    {
        "eval_run": _ADDRESSED_EVERYWHERE
        | {"status", "archived", "created_at", "cancel_requested_at", "cancel_request_reason"},
        "eval_result": _ADDRESSED_EVERYWHERE | {"eval_run_id", "test_case_id", "model"},
        # A batch read keeps these of each trace and drops the rest (``EvalStorage.load_judge_evidence``,
        # ``load_unit_evidence``): the projection names them on the stored bytes, so an upgrader may not rename one.
        "eval_trace": _ADDRESSED_EVERYWHERE
        | {"result_id", "eval_run_id", "judge_evidence", "judged_artifact", "claim_evidence", "schema_minor"},
        "eval_out_of_run_spend": _ADDRESSED_EVERYWHERE | {"purpose", "launch_group_id", "template_id", "created_at"},
        "eval_sweep": _ADDRESSED_EVERYWHERE | {"cancel_requested_at", "cancel_request_reason"},
        "eval_analysis_attempt": _ADDRESSED_EVERYWHERE
        | {"campaign_id", "created_at", "cancel_requested_at", "cancel_request_reason"},
        # The store reads a slot by id alone, and the id is generation_slot_id(campaign_id); the claim is
        # attempt_id. A step that moved either would move or reassign a live claim, so neither is a step's to touch.
        "eval_generation_slot": _ADDRESSED_EVERYWHERE | {"campaign_id", "attempt_id"},
        # The store reads a re-grade guard by id alone, and the id is regrade_guard_doc_id(result_id); the claim is
        # holding. A step that moved either would move or hand over a live guard, so neither is a step's to touch.
        "eval_regrade_guard": _ADDRESSED_EVERYWHERE | {"result_id", "holding"},
        # The four job records are read by id alone; a cancel request is merged into them in place.
        "eval_launch": _ADDRESSED_EVERYWHERE | {"cancel_requested_at", "cancel_request_reason"},
        "eval_second_judge_pass": _ADDRESSED_EVERYWHERE | {"cancel_requested_at", "cancel_request_reason"},
        "eval_judge_temperature_check": _ADDRESSED_EVERYWHERE | {"cancel_requested_at", "cancel_request_reason"},
        "eval_action_job": _ADDRESSED_EVERYWHERE | {"cancel_requested_at", "cancel_request_reason"},
        # A schedule's slots are read by schedule, by state (the unfinished ones), by day (the day cap's) and in the
        # order they fell due.
        "eval_schedule_fire": _ADDRESSED_EVERYWHERE | {"schedule_id", "state", "day", "due_at"},
    }
)


@dataclass(frozen=True)
class CoreUpgrader:
    """One step of a kept space's upgrade chain (the durable space's: the core has none): ``from_version`` to the next.

    Named for the shared reader (:meth:`~threetears.evals.schema.base.CoreDocumentModel.from_dict`), which the durable
    space reads through.

    :ivar from_version: The core version the step reads.
    :ivar doc_types: The types it rewrites. Every other type of its space passes through the step unchanged but
        for its number.
    :ivar reason: What changed at the bump, in one line.
    :ivar upgrade: The rewrite: pure, and never touching an addressing field, a host or kind payload, or a
        stored key or digest (the module's step rules).
    """

    from_version: int
    doc_types: frozenset[str]
    reason: str
    upgrade: Callable[[dict[str, Any]], dict[str, Any]]


#: The first durable version, and the oldest every build reads, forever: it never moves, so a durable document any
#: release since ``.25`` wrote stays readable (``tests/test_durable_schema_pins.py`` pins it). Below it a document is
#: pre-release, and is refused by name.
DURABLE_BASELINE_VERSION: Final[int] = 15

#: The durable version this build writes. Every bump appends one line here and one :class:`CoreUpgrader` to
#: :data:`DURABLE_UPGRADERS`, which a durable major may never skip.
#:
#: The standing rule, the owner's and the consumer's ruling: the evidence core is baseline-resettable forever: a
#: version stamp and a refusal of documents written by a foreign build, no migration steps. The durable namespace —
#: human labels and ratings, judge configs, cases, templates — is the ONLY place a shape change must ship an upgrader;
#: a core baseline reset never touches it.
#:
#: - **v15** — the fork from core v15 (``v0.68.0-evaladopt.26``): the eight types people author left the core with
#:   their shapes and their stored bytes unchanged, so every durable document ``.25`` wrote as core v15 reads here as
#:   durable v15 with no step, and ``.25`` reads this build's durable documents as core v15 at a newer minor.
#: - **v16** — a campaign is durable, and asks one question of one or more aspects: ``eval_campaign``
#:   left the core with its stored bytes, and its shape is now ``question``, ``arms`` (``CampaignArm``, the control
#:   first), ``aspects`` (``Aspect``: label, template, margin, design, runs, when its design was declared),
#:   ``floors`` (``Floor``), ``declared_at`` and ``declared_by`` (when, and by whom, the question was worded as it
#:   reads) and ``call`` (``CampaignCall``); ``template_id``, ``run_ids`` and ``declared_design`` are gone. Each
#:   criterion's time is read against its aspect's first result: the aspect's own ``asked_at``, kept from its source
#:   when a campaign adopts it, and the time of its bars and of a margin or floor declared with it; what is added
#:   later carries its own time (``Aspect.margin_declared_at``, ``Floor.declared_at``, ``CampaignArm.named_at``). The campaign's own rules are closed (the closed list above). The step
#:   (``upgrade_campaign_v15``) reads a v15 campaign, core or durable, as one aspect labelled with its behavior; a
#:   question's id, lineage and retirement are dropped with it, since the campaign asks one question. The step is
#:   total: a run named twice is held once, and a question time it cannot order leaves the aspect undated, its
#:   criteria disclosed as carrying no recorded time, rather than refusing the document. Every other
#:   durable type passes through unchanged but for its number. Costs, recorded rather than avoided: a build before
#:   this one refuses every durable document this one writes (a durable major is never read back by an older
#:   build, so a fleet does not roll back past it once it has written); a core baseline reset no longer deletes
#:   campaigns, which keep naming the runs it deleted, and ``nuke_all_eval_data(include_durable=False)`` keeps them
#:   too; a host whose ``RoutedDocumentStore`` routes by lifecycle or origin finds campaigns placed anew and runs
#:   ``RoutedDocumentStore.relocate`` before starting; and during a rolling deploy the older pods refuse every
#:   durable document the new ones write, templates included.
#: - **v17** — a lever's reader name is stored: every axis a campaign's aspect declares carries ``reader_name``
#:   (``SweptAxis.reader_name``), the words every page names the lever by. A create or update names each axis its
#:   author named none for as the host declares the lever (``Sweepable.reader_name``, a kind field's ``title``, which
#:   a host must now declare: its registry refuses a lever without one), and the quick path names it by the factor its
#:   author wrote. The step (``upgrade_campaign_v16``) names each stored axis that has none from its id, once: the id read
#:   as words, as pages printed it before (``extractor.prompt_style`` to ``extractor prompt style``), less the quick
#:   path's ``callable.`` or ``callable-judged.`` prefix (``callable.prompt`` to ``prompt``), read by ``lever_id_words``,
#:   the one rule that reads a lever's id as words, which a page prints a lever no declaration names by too. An axis that stores one keeps it. The name is presentation: in no variant key, measurement
#:   context, digest or fingerprint (``AXIS_PRESENTATION_FIELDS``; a bundle's and a campaign bundle's fingerprints
#:   leave it out of their declared axes), so the step moves no key, reading or analysis, and a later rename splits no
#:   history. Every other durable type passes through unchanged but for its number. Costs, as v16's: a build before
#:   this one refuses every durable document this one writes, so a fleet does not roll back past it once it has
#:   written, and during a rolling deploy the older pods refuse every durable document the new ones write.
DURABLE_SCHEMA_VERSION: int = 17
"""The durable major this build writes, and the newest a read of a durable document accepts."""

#: The durable minor this build writes within :data:`DURABLE_SCHEMA_VERSION`, under the core's minor rules. Every
#: minor appends one line here, ending with :data:`MINOR_ADDITIVITY_SENTENCE`; a major resets it to 0.
#:
#: - **v15.0** — the fork: every durable shape exactly as core v15.0 stored it.
#: - **v15.1** — a calibration rating carries what was rated: ``CalibrationRating.rated`` (a ``RatedOutput``: the
#:   criterion, the scenario the judge read and the evidence, verified against the rating's own label key), or
#:   ``rated_withheld``, the stated reason it could not be rebuilt. Both optional; a rating stored without either
#:   reads as withheld for having been written before labels carried their content. A template's control end state
#:   may state refusals: ``ControlEndState.refused`` (a list of ``RefusedCall``, empty by default; core v15.1 says
#:   what it proves), so a template stored at v15.0 reads as its controls stating none. A rubric dimension, on a
#:   template, in the catalogue or as a rating's criterion, may declare its judge: ``RubricDim.judge`` (default None;
#:   core v15.1 says what it means), so a dimension stored at v15.0 reads as declared before the field existed.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v15.2** — a judge test case may be authored rather than frozen from a stored result: the judge case a judge
#:   template's test case carries in its ``host_payload`` (``JudgeCase``) may name an author in place of a run and
#:   result (``JudgeCaseSource.authored``, a ``JudgeCaseAuthoring``, default None, left out of the case's content
#:   digest while None; ``run_id`` and ``result_id`` None only beside it), and its one label is then the author's
#:   expected verdict, read from no rating (``JudgeCaseLabel.rating_id`` None only there). Every case frozen before
#:   reads, and digests, as it did. A build at v15.1 refuses an authored case by name when its judge kind reads it,
#:   and keeps the test case's payload verbatim on every write. An older build that ignores this field reads the
#:   document correctly, and its writes leave it true.
#: - **v15.3** — a seeded definition records what was seeded, and a template has revisions: ``EvalTemplate``,
#:   ``CatalogRubricDim``, ``JudgeConfig`` and ``CaseSet`` carry ``seed_digest`` (default None: written by no seed, or
#:   seeded before the field existed), the digest of the content the seed or a definition reset wrote; a judge
#:   ``EvalTestCase`` carries ``seed_name`` (default None), the corpus name it was seeded as, its ``content_hash``
#:   being what was seeded; and ``EvalTemplate.revision`` (default 1) numbers the records of one name, a reset writing
#:   the next as a new record. None is in no digest pre-image, and a template stored before reads as revision 1, the
#:   only one its name had. An older build that ignores this field reads the document correctly, and its writes leave
#:   it true.
#: - **v15.4** — a case carries the name its author gave it: ``EvalTestCase.name`` (default None: no author named
#:   it, or it was stored before the field existed), metadata beside ``stratum`` that the report names the case by
#:   where it reads as a name. In no digest pre-image and in no identity key: a case renamed in place keeps its id
#:   and its history. An older build that ignores this field reads the document correctly, and its writes leave it
#:   true.
#: - **v15.5** — a seeded template case records what was seeded: ``EvalTestCase.seed_digest`` (default None: written
#:   by no seed, a judge case, or seeded before the field existed), the drift digest of the content and stratum the
#:   seed or a definition reset wrote, so a case whose corpus relabelled its stratum reads stale and one an operator
#:   relabelled reads customized. In no digest pre-image and in no identity key. An older build that ignores this
#:   field reads the document correctly, and its writes leave it true.
#: - **v16.0** — the campaign's move (above): every other durable shape exactly as v15.5 stored it.
#: - **v16.1** — a person's rating relayed for them says who relayed it: ``CalibrationRating.source`` (where the
#:   person gave it) and ``collected_by`` (the caller the host attested for that person), both default None, set
#:   together and on a person's rating only. A rating stored at v16.0 reads with neither: no relay was recorded for
#:   it. Neither is in the rating's id, so a relayed rating of what the person already rated replaces it, unless
#:   the relay is dated and theirs was given later. An authored judge case says who relayed it too: the judge case a
#:   judge template's test case carries (``JudgeCase``) may name, beside its author, the caller the host attested
#:   for that author (``JudgeCaseAuthoring.collected_by``, default None: written by the host's own code, such as its
#:   seed corpus, or stored at v16.0). It is in no digest pre-image, so it moves no case's id or content hash, and it
#:   is written only when set: an authored case no caller relayed is stored exactly as v16.0 stored it. A build at
#:   v16.0 cannot read a relayed authored case: it lists it as unreadable, by name, and refuses every launch of its
#:   judge template that would run it (one naming no case set runs every live case), until it upgrades; it keeps the
#:   test case's payload verbatim on every write. A reporter case's reader verdicts say who gave and relayed them:
#:   each label of the reporter case a reporter template's test case carries (``ReporterLabel``) may name its
#:   ``reader`` (the host's name for that person) and ``collected_by`` (the caller the host attested for them), both
#:   default None and written only when set, so a label naming neither is stored exactly as v16.0 stored it. Neither
#:   is part of what makes two freezes the same case. Every labelled freeze through the action names both, and a
#:   build at v16.0 cannot read such a case, and a reporter template's bank is undecidable while any of its cases is
#:   unreadable: on a v16.0 build, one relayed label stops that whole template, refusing its launches, their prices,
#:   its freezes, its calibration reads and its restores, until that build upgrades. So during a rolling deploy
#:   across 16.0 and 16.1, the first labelled freeze through the action stops that template on the 16.0 builds. A
#:   v16.0 build keeps the test case's payload verbatim on every write.
#:   A reporter case's ``bundle_fingerprint`` (in a reporter template's ``EvalTestCase.host_payload``) frozen from
#:   this minor on is ``v2:`` and the digest of the bundle with
#:   every float rounded to twelve significant figures, so one evidence fingerprints alike across Python builds,
#:   except, rarely, a value that falls exactly on a 12th-figure rounding boundary; one frozen before is unprefixed
#:   and is still checked, and compared, as the unrounded digest it is. A v16.0 build reads a ``v2:`` case's
#:   fingerprint as one its frozen bundle does not digest to, so it cannot rebuild that case's bundle and reports
#:   each of its cells as an infrastructure error until it upgrades. During a rolling deploy, a pod on the previous
#:   build can't render analyses this build generates, or rebuild its reporter cases, so finish the deploy before
#:   generating.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v16.2** — a reporter label's form follows its dimension's scale, and it may quote the memo passage it is about:
#:   each label of the reporter case a reporter template's test case carries (``ReporterLabel``, in
#:   ``EvalTestCase.host_payload``) holds a ``verdict`` (``pass`` or ``fail``, on a pass/fail dimension) or a
#:   ``direction`` (on an ordinal one), exactly one, ``direction`` now default None; and a ``memo_excerpt`` (default
#:   None), a passage of the case's recorded memo, compared with each run of whitespace collapsed and its ends
#:   trimmed. Each is written only when set, so a direction label quoting no passage is stored exactly as v16.1
#:   stored it, and every label stored before reads as it did: a direction, no verdict. A label's verdict is part of
#:   what makes two freezes the same case, and its excerpt is not, though a re-freeze quoting other passages than the
#:   live case is refused unless it supersedes it. A label's stamped criterion (``LabelCriterion.scale``) now names
#:   only a scale that exists, as every freeze has stamped one. The freeze refuses a label whose form is not the
#:   scale of the criterion it stamps, or whose excerpt the recorded memo does not hold; neither check is applied on
#:   a read, so a stored direction label on a pass/fail dimension keeps reading, its agreement unread.
#:   **The sentence below is false for the reporter kind's read of these cases, as it was at v16.1.** It holds of the
#:   ``EvalTestCase`` document the durable space reads, whose ``host_payload`` is opaque to it and which a v16.1 build
#:   reads, and writes back, verbatim. It does not hold of the reporter case inside that payload: a v16.1 build's
#:   ``ReporterLabel`` refuses a key it does not declare, so it cannot read a case holding a verdict or excerpt
#:   label, and a reporter template's bank is undecidable while any of its cases is unreadable. On a v16.1 build, the
#:   first such freeze stops that whole template, refusing its launches, their prices, its freezes, its calibration
#:   reads and its restores, until that build upgrades. So during a rolling deploy across 16.1 and 16.2, freeze no
#:   verdict or excerpt label until every pod runs 16.2.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v16.3** — names are declared: a campaign's aspect may name what a page prints for it (``Aspect.short_name``,
#:   default None) and a template what a page prints for each of its goal checks (``EvalTemplate.goal_check_names``,
#:   default empty), each name at most 32 characters, and each is written only when set, so a campaign or a template
#:   naming nothing holds exactly what v16.2 stored. Neither is in any identity, key, digest or fingerprint a run, a
#:   cell, a pool, a pairing, an analysis or a reporter case is read by (``measured_template_digest`` and
#:   ``template_digest`` leave a template's names out), and a template edit of its names alone leaves its
#:   ``updated_at``, so naming an aspect or a check changes no reading, stales no analysis, reads no seeded template as
#:   drifted, and cuts no run off from its template's criteria, rejudging or take-up. An older build (v16.2, as 0.78.0
#:   shipped it, or v16.1) reading a campaign or template at this minor keeps the names opaquely, writes them back, and
#:   prints each label and expression whole. Two of its writes can leave a name that no longer fits: renaming or
#:   dropping a named goal check, after which this build's stored read drops the name its check lost (logged) rather
#:   than refusing the template; and adopting an aspect whose label is another adopted aspect's short name, which this
#:   build refuses on read, by the name the two share. So during a rolling deploy across 16.2 and 16.3, declare no name
#:   until every pod reading the store runs 16.3.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v16.4** — an arm's name is declared: a campaign's arm may name what a page prints for it where space is tight
#:   (``CampaignArm.short_name``, default None), at most 32 characters and no other arm's label or short name, written
#:   only when set, so a campaign naming no arm holds exactly what v16.3 stored. It is in no identity, key, digest or
#:   fingerprint a run, a cell, a pool, a pairing, an analysis or a reporter case is read by (``ARM_PRESENTATION_FIELDS``:
#:   a campaign bundle's fingerprint leaves it out of its arms and its declaration's, an aspect bundle's out of its
#:   declared control), and a campaign has no edit time to stamp, so naming an arm changes no reading and stales no
#:   analysis. An older build (v16.3, or v16.2 as 0.78.0 shipped it) reading a campaign at this minor keeps the names
#:   opaquely, writes them back, and prints each arm by its label or a computed short name. One of its writes can leave
#:   a name that no longer fits: adopting an arm whose label is another arm's short name, which this build refuses on
#:   read, by the name the two share. So during a rolling deploy across 16.3 and 16.4, declare no arm name until every
#:   pod reading the store runs 16.4.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v16.5** — a template's strata are named: a template may declare what a page prints for each stratum
#:   (``EvalTemplate.stratum_names``, a stratum id to its display name, default empty), each name at most 32 characters,
#:   never blank, one per stratum, written only when declared, so a template naming no stratum holds exactly what v16.4
#:   stored. It is in no digest or fingerprint a run, a cell, a pool, an analysis or a reporter case is read by
#:   (``TEMPLATE_PRESENTATION_FIELDS``, beside ``goal_check_names``: both template digests and every bundle
#:   fingerprint leave it out), and a ``template_update`` of it alone leaves ``updated_at``, so naming a stratum stales
#:   no analysis and cuts no run off from its criteria, rejudging or take-up. A bundle carries it as
#:   ``AnalysisContextBundle.stratum_names``, written only when declared, so a bundle shape of a template naming no
#:   stratum is shape 64 byte for byte. An older build (v16.4 and earlier) reading a template at this minor keeps the
#:   names opaquely, writes them back, and prints each stratum by its id; it refuses an aspect bundle holding
#:   ``stratum_names``, since the bundle's shape did not move. So during a rolling deploy across 16.4 and 16.5, declare
#:   no stratum name until every pod reading the store runs 16.5.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v16.6** — a reporter case may judge a report plan: the reporter case a reporter template's test case carries
#:   (``ReporterCase``, in ``EvalTestCase.host_payload``) gains ``kind_version`` (1, a memo, the default; 2, a plan)
#:   and, on a plan case only, ``report_input`` (the report input built from the bundle frozen with the planned
#:   analysis, whole), ``report_input_digest``, ``recorded_report_input_digest`` (the stored plan's), ``recorded_plan``
#:   (the plan in key form) and ``planner_prompt_version``. A plan case's ``recorded_memo`` is the plan as the judge
#:   reads it and its ``writer_message`` what the planner read. Each is written only on a plan case, so a memo case is
#:   stored exactly as v16.5 stored it, and every case stored before reads as a memo case, judged as it was.
#:   **The sentence below is false for the reporter kind's read of a plan case, as it was at v16.1 and v16.2.** A
#:   v16.5 build's ``ReporterCase`` refuses a key it does not declare, so it cannot read a plan case, and a reporter
#:   template's bank is undecidable while any of its cases is unreadable: on a v16.5 build, the first plan case frozen
#:   into a template stops that whole template, refusing its launches, their prices, its freezes, its calibration
#:   reads and its restores, until that build upgrades. So during a rolling deploy across 16.5 and 16.6, freeze no
#:   plan case until every pod runs 16.6. A v16.5 build keeps the test case's payload verbatim on every write.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v16.7** — a new durable type, the analyst's gap notes: ``eval_analyst_gap`` (``EvalAnalystGap``), one record
#:   per ``capability_gap`` call or code notice, with its kind (``GapKind``, an open vocabulary: ``missing``,
#:   ``suspect``, ``unresolved_key``, ``editor_score``), what was needed and why, the reproducing keys and calls of a
#:   ``suspect`` one, a notice's bounce or editor item, and its provenance (snapshot, report, role, session, model,
#:   transcript digest, caller, time). Nothing makes a gap again, so it is durable and never swept by
#:   ``drop_derived``. No other durable shape moves, so every document v16.6 stored is stored byte for byte as before.
#:   An older build never reads the type (every read selects by ``doc_type``); its operator wipe of durable
#:   documents leaves these in place, and its deletes never reach them (a new doc type's two disclosed costs, above).
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v16.8** — an aspect's design may list its graders' measures in order: ``AspectDesign.measure_order`` (measure
#:   keys, each once, default empty), which an eval files in the order it lists its graders so the campaign page's
#:   lead reads the first of them, as its printed line does. Written only when stated, so a design stating none is
#:   stored exactly as v16.7 stored it, and every campaign stored before reads as stating none: its page leads as it
#:   did. It changes no reading, verdict or gate; a campaign bundle's fingerprint reads the design whole, so it is in
#:   the fingerprint of a campaign stating it, which only a campaign filed at this minor does. An older build (v16.7
#:   and earlier) reading a campaign at this minor keeps the list opaquely, writes it back, and leads its page as it
#:   did before the field.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v16.9** — a test case may name the case it is a copy of: ``EvalTestCase.carried_from`` (default None), the id
#:   of the live case a definition reset carried into its template's next revision (``carry_live_cases``), the copy
#:   holding the source's content, payload, stratum, name and seed record unchanged. Written only on such a copy, so
#:   every case stored before reads as a copy of nothing. In no digest pre-image and no identity key, so it changes no
#:   reading, pool or drift. An older build (v16.8 and earlier) reading a copy keeps the field opaquely and writes it
#:   back, but does not know the copy stands for its source: a judge-case freeze run on such a pod during a rolling
#:   deploy stores the case again beside its carried copy.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v17.0** — the lever's reader name (above): every other durable shape exactly as v16.9 stored it.
#: - **v17.1** — the judge evidence a calibration rating holds (``CalibrationRating.rated.evidence``) can name what
#:   its text was rendered from: ``JudgeEvidence.inputs`` (default None), the core field of v15.20. Left out of the
#:   document when unset, so every rating that names none is stored byte for byte as before. In no digest pre-image:
#:   a rating's label key is proven against ``fingerprint_judged_output``, which hashes the evidence's three strings
#:   alone, so every stored rating still proves. An older build (v17.0) reading a rating that holds it keeps it
#:   opaquely and writes it back.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v17.2** — a campaign may state what the first screen reads beside its readings: a swept axis may say its levels
#:   are points on one scale (``SweptAxis.ordered``, default False), an aspect's design how many looks it plans
#:   (``AspectDesign.planned_looks``, default None), the campaign what its subject serves a month
#:   (``EvalCampaign.volume_per_month``, default None, snapshotted as ``CampaignDeclaration.volume_per_month``), and
#:   a recorded call who made it (``CampaignCall.made_by``, ``model``, ``on_behalf_of``, each default None) and the
#:   campaign bundle's fingerprint it was read against (``CampaignCall.evidence_fingerprint``, default None). Each is
#:   written only when set, so a campaign setting none is stored exactly as v17.1 stored it, and a call stored before
#:   reads as made by nobody recorded. None is in a variant key, a measurement context or a fingerprint until a
#:   campaign sets it; a campaign bundle's fingerprint reads the declaration without its defaults, so it moves only for
#:   a campaign filed at this minor that sets one. An older build reading a campaign at this minor keeps the fields
#:   opaquely and writes them back.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v17.3** — a campaign created once each contrast's looks were counted says so: ``EvalCampaign.looks_rule``
#:   (``1``, default None), stamped by the engine at creation and never taken from a caller. Written only when set, so a
#:   campaign created before is stored exactly as v17.2 stored it, and reads as created before looks were counted: its
#:   looks qualify the method only and none of its stored verdicts moves. Each aspect records its runs joining and
#:   leaving, append-only: ``Aspect.membership`` (a list of ``MembershipChange``, default empty, left out while empty),
#:   so a look a run's evidence made is never erased by removing it; an aspect with a member stored before reads its
#:   looks as not recorded (no count of looks, as neither bound). Neither is in a variant key, measurement context, declaration snapshot or fingerprint. An older build
#:   reading a campaign at this minor keeps both opaquely and writes them back.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v17.4** — a new durable type, the blind read: ``blind_read`` (``BlindRead``), a seeded random order of a
#:   campaign's judged outputs, the answers given to it (a person's, relayed by a caller the host attests for them, or
#:   the declared reviewer model's, taken only from its own review job), and its close. Stored by the host door's
#:   actions (``blind_read_create`` and its siblings); the quick path still recomputes its read and stores none. Its
#:   report stores the judge's scores against each reader as counts only (``BlindVerdictTable``: the confusion counts
#:   on pass/fail, the full cross-table on 1-5; one reading per model that served a reviewer's answers), never a
#:   kappa, bar verdict, tier or results-needed figure (#1208), so retiring a statistic never moves this shape. Its
#:   optional fields ``reviewer``, ``review_job_id`` and ``closed_early`` are written only when set. No other durable
#:   shape moves, so every document v17.3 stored is stored byte for byte as before. An older build never reads the
#:   type (every read selects by ``doc_type``); its operator wipe of durable documents leaves these in place, and its
#:   deletes never reach them (a new doc type's two disclosed costs, above).
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v17.5** — a blind read's preference stores its counts only, and its p and verdict are read off them when the
#:   read is loaded or closed (#1236, owner ruling 2026-11-17: store facts, derive judgements, as #1208 ruled for a
#:   judge's agreement). ``BlindPreference.shares`` (each pair item's candidate share, in the order its test reads
#:   them) and ``BlindPreference.stake_items`` (the anytime test's planned pair items, its stakes fixed for them before
#:   the first answer) are written by every preference a close builds, which writes no ``p``, ``verdict`` or too-few
#:   ``state``: ``threetears.evals.analysis.blind_read.read_preference`` computes all three, for the close and for the
#:   door's response alike. A preference stored at v17.4 holds no ``shares``; it reads with the ``p``, ``verdict`` and
#:   ``state`` it carries, and writes them back as stored (a too-few ``state`` its counts contradict is refused). No
#:   other durable shape moves, and every document v17.4 stored is read and written byte for byte as before. **A recorded exception, for this step only (owner ruling, 2026-11-17).** The rule it
#:   departs from: an older reader that refuses a newer document makes the change a major. A v17.4 build refuses a blind
#:   read closed at this minor, by name (``p`` and ``verdict`` are required there; a validation error on
#:   ``report.preferences.*.p``), and never misreads it. Accepted because v17.4 (the blind read) exists only on
#:   evals/main SHAs of 2026-11-16 and 2026-11-17, no host pinned one, and the one production host runs
#:   a build that predates v17.4: no v17.4 reader can meet a document of this minor. It covers this step alone
#:   and is no precedent: the rule stands for every other step. (This step's number is the minor after v17.4 that it
#:   merges at; ``evals/bp-q2`` claims a durable minor too, and integration numbers whichever merges second next.)
#:   The closing sentence is false for a v17.4 build's read of a ``blind_read`` closed at this minor, the recorded
#:   exception above, and true of every other durable type, whose shape does not move:
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v17.6** — an aspect declares how hard its switch is to undo, which sets the bar its advice reads at:
#:   ``Aspect.undo`` (``"hard"``, default None, the default being easy) and ``Aspect.undo_ignored`` (``"easy"`` where a
#:   lowering declared after the results was ignored and the earlier ``"hard"`` kept; default None). Both are written
#:   only when set, so a campaign that declares neither is stored, keyed and fingerprinted exactly as v17.5 stored
#:   it; neither is in a variant key or measurement context. A v17.5 build reading a campaign at this minor keeps both
#:   opaquely and writes them back.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v17.7** — a test case may carry a reference key, the entities its answer is graded against:
#:   ``EvalTestCase.reference`` (``ReferenceKey``: ``type``, ``core`` and ``acceptable``, each a set of
#:   ``ReferenceEntity`` with ``name``, ``aliases`` and ``facts`` of ``ReferenceFact``; default None). Written only when
#:   set, so a case without a key is stored, digested and identified exactly as v17.6 stored it. A template's own case
#:   digests its key with its content, so an edited key is a new case under a new id. A v17.6 build reading a case at
#:   this minor keeps the key opaquely and writes it back; its drift digests that case without the key.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v17.8** — a reference key may carry a context tier, entities outside the answer set whose facts a grader may
#:   check a reply against: ``ReferenceKey.context`` (a set of ``ReferenceEntity``; default empty). Written only when
#:   it has an entity, so a key without context is stored, digested, identified and rendered for a judge exactly as
#:   v17.7 stored it. A set grade never counts a context entity; a name or alias folds to one entity across all three
#:   tiers. A v17.7 build reading a case at this minor keeps the context opaquely and writes it back; its drift digests
#:   that case's key without the context.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v17.9** — a template may declare claim criteria (#1287): ``EvalTemplate.claim_criteria`` (a list of
#:   ``ClaimCriterion``: ``name``, ``guidance``, ``grounded_in``, ``web`` (``WebBudget``), ``pages`` (``PageBudget``),
#:   ``repairs`` (``RepairBudget``) and ``judge``; default empty) and ``EvalTemplate.claim_unit_names`` (criterion ->
#:   the noun a page calls one unit; default empty, presentation like ``goal_check_names``). Each is written only when
#:   set, so a template without them is stored, digested and measured exactly as v17.8 stored it. A criterion is
#:   measured content (``measured_template_digest``, ``template_digest``); a unit's noun is in neither. A v17.8 build
#:   reading a template at this minor keeps both opaquely and writes them back; its digests read the template without
#:   them, and its launch runs it grading no claims, since the refusal of a kept field at launch ships with this minor.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v17.10** — a new durable type, the claim read (#1287): ``claim_read`` (``ClaimRead``), one claim criterion's
#:   graded claims drawn by stratum of the instrument's own answer (its truth verdict, or whether it grounded the
#:   claim; at most two claims a cell; a seed, each stratum's population by arm, plan and draws, and what was left out
#:   by why, on ``ClaimDraw``; each item's chance of being drawn on ``ClaimItem.inclusion``), each
#:   item the claim as the instrument read it (``ClaimItemView``: the claim, its excerpt and segment, the numbered evidence
#:   and web windows, no verdict, citation or arm; its digest the label key) beside the instrument's answer, and the
#:   answers people (or a model, read apart) gave to the questions ``true``, ``grounded`` and ``is_claim``. Nothing
#:   derived is stored: every figure is read off the answers when the read is read. Stored through
#:   ``EvalStorage.save_claim_read``; no other durable shape moves, so every document v17.9 stored is stored byte for
#:   byte as before. An older build never reads the type (every read selects by ``doc_type``); its operator wipe of
#:   durable documents leaves these in place, and its deletes never reach them (a new doc type's two disclosed costs).
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v17.11** — a calibration rating may record that it is a model's drafted label a person confirmed:
#:   ``CalibrationRating.confirmed_draft`` (``ConfirmedDraft``: ``drafted_by``, ``collected_by`` and ``source``;
#:   default None), set only on an agent's rating, whose rater is the confirming person. Written only when set, so
#:   every rating without one is stored, identified and fingerprinted exactly as v17.10 stored it; it is in no id
#:   and no bundle fingerprint. A v17.10 build reading such a rating keeps the field opaquely and writes it back, and
#:   reads the rating as what it is stored as, an agent's, which is never counted as a person's; its agent rating
#:   written under the same person's name replaces the confirmed draft, where this build refuses that write.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v17.12** — a new durable type, the schedule: ``eval_schedule`` (``EvalSchedule``), one stored, versioned
#:   declaration of the launch a host's trigger re-runs unattended (``ScheduleDeclaration``: ``name``, ``launch``
#:   (``ScheduledLaunch``, over a pinned case-set version with both per-run caps stated), ``cadence``
#:   (``ScheduleCadence``: ``daily`` at a local time in an IANA zone, or ``deploy``), ``environment``, ``suspend_after``
#:   and ``watch`` (``ScheduleWatch``)), with its ``version``, ``spend_mode`` (``monitoring``), ``paused``,
#:   ``suspended`` (``ScheduleSuspension``) and ``active_since``. Stored through ``EvalStorage.save_schedule``; no
#:   other durable shape moves, so every document v17.11 stored is stored byte for byte as before. An older build never
#:   reads the type (every read selects by ``doc_type``); its operator wipe of durable documents leaves these in place,
#:   and its deletes never reach them (a new doc type's two disclosed costs).
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v17.13** — a schedule's watch may check further measures, each at figures of its own, since measures share no
#:   unit: ``ScheduleWatch.thresholds`` (a map from measure name to ``MeasureThreshold``: ``min_absolute_change`` and
#:   ``min_relative_change``; default empty). A schedule is written with a measure in ``measures`` or in
#:   ``thresholds``, never both, so ``measures`` and the pair beside it mean what they meant; a v17.12 build's edit can
#:   store one in both, which reads, and is checked at the pair, as that build checks it. An edit there that declares
#:   the watch anew, rather than from the stored one, leaves ``thresholds`` out, as any declaration not stating it does. A v17.12 ticker checks ``measures`` at that pair, as
#:   this build does, and does not check the measures in ``thresholds``: a slot it settles raises no alert on them, and
#:   a settled slot is not read again. Declare ``thresholds`` once every process that ticks runs this build.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v17.14** — a schedule may hold its completed runs to its behaviour's registered bars: ``ScheduleDeclaration.bars``
#:   (``ScheduleBars``: ``fail_on``, the verdicts that fail a run, ``missed`` and ``undecided-bar``; ``behavior``, whose
#:   registered bars are read; ``window``, the completed runs pooled; default empty, which reads no bar). A v17.13
#:   ticker reads no bar: a slot it settles hands on no bar verdict, and a settled slot is not read again. A v17.13
#:   build's edit keeps ``bars`` as stored; one that declares the schedule anew leaves it out, as any declaration not
#:   stating it does. Declare ``bars`` once every process that ticks runs this build.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v17.15** — an exploratory campaign may name its arms, and mark one candidate as its reference:
#:   ``CampaignArm.reference`` (default false, written only when true), at most one per campaign, first, and only on a
#:   campaign no aspect of which declares a design. A reference orders the page and is what a blind pair read draws a
#:   candidate against; nothing is tested against it, so an older build reading it as a plain candidate reads the
#:   campaign as the same choice, its pages listing the arms by the labels this build names them by.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v17.16** — a campaign records what was decided about each arm: ``EvalCampaign.dispositions`` (default empty,
#:   written only when one is recorded), each an ``ArmDisposition`` (the arm by label and variant key; ``advanced``,
#:   ``not_advanced`` or ``stopped``; its reason; who decided, as a call records it; the campaign's runs and the
#:   bundle's fingerprint at the time), one per arm at most. A disposition removes no arm from any reading, so an older
#:   build reading none reads the same campaign and the same readings, its pages leaving the decisions unsaid.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v17.17** — an aspect's design may declare the readings its question is decided on:
#:   ``AspectDesign.primary_readings`` (reading names, each once, default empty), set with the aspect's question as its
#:   bars are. Written only when stated, so a design stating none is stored, keyed and fingerprinted exactly as v17.16
#:   stored it, and every campaign stored before reads as stating none: its decision family is every reading on its
#:   asked axes, as before. With it stated, the aspect's decision family is those readings alone and every other
#:   reading on the asked axes is read in an exploratory family of its own; neither is in a variant key or a
#:   measurement context. Primary readings set on an aspect a create adopts (its ``primary_readings``, beside
#:   ``margins``) are dated then, in ``Aspect.primary_readings_declared_at`` (default None, written only when set), as a
#:   margin added at adoption is in ``margin_declared_at``; None reads as declared with the aspect (``asked_at``). A
#:   v17.16 build reading a campaign at this minor keeps both fields opaquely, writes them back, and reads the aspect's
#:   family as it did before the field.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v17.18** — a template may declare rubric dimensions judged once per unit of the host's cut (#1552):
#:   ``EvalTemplate.unit_rubric`` (a list of ``RubricDim``, each pass_fail, whose names and readings' names, ``<name>``
#:   and ``<name>_units``, no rubric dimension, claim criterion or other unit dimension holds; default empty), written
#:   only when declared, so a template without one is stored, digested and measured exactly as v17.17 stored it. A unit
#:   dimension is measured content (``measured_template_digest``, ``template_digest``). A v17.17 build reading a template
#:   at this minor keeps the field opaquely and writes it back; its runs of it judge no unit.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v17.19** — a new durable type, the unit rating (#1566): ``unit_rating`` (``UnitRating``), a rater's score of a
#:   unit dimension's verdict on one unit of one result. It carries a calibration rating's fields, each meaning what it
#:   means there, and ``unit``, the unit's index in the result's cut, which is in its derived id; its label key is
#:   required. A type of its own and not a field of the calibration rating, whose id every build since v15 re-derives
#:   from four fields: a rating whose id held a unit would be refused there, and with it every read of its scope's
#:   ratings. Stored through ``EvalStorage.save_unit_rating``; no other durable shape moves, so every document v17.18
#:   stored is stored byte for byte as before. A bundle fingerprint reads the unit ratings its tiers stand on, and is
#:   what it was where there are none. An older build never reads the type (every read selects by ``doc_type``); its
#:   operator wipe of durable documents leaves these in place, and its deletes and campaign exports never reach them (a
#:   new doc type's disclosed costs).
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v17.20** — a blind read may be over a unit dimension (#1566): ``BlindOutput.unit`` (an integer from 0, or None;
#:   default None, left out while None), which unit of its result an output shown is, its ``evidence`` then what the
#:   judge read of that unit. Every output of a read carries one or none does, and a read of whole outputs is stored
#:   exactly as v17.19 stored it. A v17.19 build reads a read of units, serves its sheet, takes answers to it and keeps
#:   the field; it writes no rating at such a read's close, since it finds no judge score of the dimension on the whole
#:   result, and lists each as not written. Closing the read again on this build writes them.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v17.21** — a test case may say its judge case is of one unit (#1566): ``EvalTestCase.judged_per_unit`` (default
#:   False, left out while False), set when a judge case is authored on a unit dimension and never after. Where True it
#:   is part of the case's content digest, so of its ``content_hash`` and id: one text judged whole and judged as a unit
#:   are two cases, and every case that is not of a unit keeps its digest and id. A judge profile recorded from such
#:   cases stores the criterion's digest marked ``unit:`` (``judge_criterion_digest``), so it is never read for the same
#:   criterion asked of whole outputs, nor the reverse. Beside the case's payload and not in it: an older build's judge
#:   kind refuses a payload key it does not know, and reads such a case as one of a whole output.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v17.22** — a claim criterion's web budget may nominate every claim no case evidence cites (#1587):
#:   ``WebBudget.nominate`` (``doubted``, the default, or ``uncited``; left out while ``doubted``), so a template that
#:   does not opt in is stored, digested and measured exactly as v17.21 stored it, and every criterion that does not
#:   opt in keeps its fingerprint. ``uncited`` sends, after the claims the judge doubts, every other world claim no case
#:   evidence cites to the web check, up to the cell's ``max_checked_per_cell``; it is in the criterion's fingerprint.
#:   A v17.21 build reading a template at this minor keeps the field opaquely and writes it back; its launch refuses
#:   the kept field, so it never grades such a criterion under the default rule.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v17.23** — a blind read keeps how many came before it, and a model's rating given on one names the read and the
#:   model that served it. ``BlindRead.earlier_reads`` (default None, left out while None) is how many reads were stored
#:   over the same population and arms when it was drawn, the count its seed was derived from; None is counted from the
#:   stored reads (#1233). ``CalibrationRating.served_model`` and ``UnitRating.served_model`` (default None, left out
#:   while None) stand on an agent's rating beside ``source``, which such a rating may now set with no ``collected_by``:
#:   ``blind_read:<id>``. Both are then part of the rating's id, so a later read's rating replaces none of an earlier
#:   one's (#1235). A person's rating, an agent's given outside a read and every rating stored before keep their id and
#:   their document byte for byte. ``BlindReview`` may be stored while its reading is under way, and its ``stopped`` then
#:   says so. ``ScheduleBars.window`` and ``behavior`` lose their read-time bounds (#1392): a window under 2 or a blank
#:   behaviour is refused where a schedule is written, and a stored one reads, a window under 2 pooling 2. A v17.22 build
#:   still refuses to read such a schedule, as it always did, and this build writes none. **A recorded exception to the
#:   additivity rule**: a v17.22 build refuses, on its ``source`` and on its ``id``, a rating a model reviewer gave on a
#:   read closed under this build, and a query that loads one fails there. It ships as a minor by the owner's ruling of
#:   2026-12-22. The sentence below is false for such a rating, and true for every other document of this minor. A host
#:   upgrades every process before it runs another model review of a blind read, and does not roll back past this build
#:   once one has run.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
#: - **v17.24** — a campaign declares its arms before any run, and an aspect the checks its pass is made of:
#:   ``EvalCampaign.planned_arms`` (default empty, written only when one is declared) holds each arm declared by its
#:   coordinates (#1517). ``AspectDesign.pass_checks`` (default empty, written only when stated) names the checks a
#:   trial must hold to pass, and ``Aspect.pass_checks_declared_at`` (default None, written only when set) dates checks
#:   set on an aspect a create adopts; None reads as declared with the aspect (``asked_at``). ``MembershipChange.empty``
#:   (default false, written only when true) says a run that left held no result, so it is no look (#1218).
#:   ``EvalCampaign.code_since`` (default None, written only when set) says a runner's or a grader's code is known to have
#:   changed since cases it reads ran, or that this is not known: a v17.23 build's gate over such a campaign reads its
#:   verdicts alone, as it did before the field, and may pass it. None is in a
#:   variant key or a measurement context, and a campaign stating none is stored as v17.23 stored it. A v17.23 build
#:   reading a campaign at this minor keeps all five opaquely and writes them back: it lists no arm that has not run,
#:   counts an empty run's departure as a look, and reads the aspect's pass as every check a trial was graded on, as it
#:   did before the field, so its pass rate can be lower than this build's until it is upgraded.
#:   An older build that ignores this field reads the document correctly, and its writes leave it true.
DURABLE_SCHEMA_MINOR: int = 24
"""The durable minor this build writes; a read of its durable major at a newer minor keeps what it does not know."""


#: The registered durable steps, oldest first: ``[s.from_version for s in DURABLE_UPGRADERS]`` is
#: ``range(DURABLE_BASELINE_VERSION, DURABLE_SCHEMA_VERSION)``. A constant, so no import registers a step.
DURABLE_UPGRADERS: tuple[CoreUpgrader, ...] = (
    CoreUpgrader(
        from_version=15,
        doc_types=frozenset({"eval_campaign"}),
        reason="a campaign asks one question of one or more aspects; a v15 campaign reads as one aspect",
        upgrade=upgrade_campaign_v15,
    ),
    CoreUpgrader(
        from_version=16,
        doc_types=frozenset({"eval_campaign"}),
        reason="every declared axis stores the reader name pages print for its lever; one storing none is named",
        upgrade=upgrade_campaign_v16,
    ),
)


@dataclass(frozen=True)
class VersionSpace:
    """One kept version space, as a stored read of a document in it reads: its numbers and its upgrade chain.

    The core and the durable space are read by one mechanism
    (:meth:`~threetears.evals.schema.base.CoreDocumentModel.from_dict`), parameterized by the space a model class
    declares (``version_space``).

    :ivar name: The space's name, as a refusal states it (``core``, ``durable``).
    :ivar version: The major this build writes, and the newest a read accepts.
    :ivar minor: The minor this build writes within ``version``.
    :ivar baseline: The oldest major a read accepts.
    :ivar upgraders: The chain from ``baseline`` to ``version``; empty for the core, which reads only its own major.
    """

    name: str
    version: int
    minor: int
    baseline: int
    upgraders: tuple[CoreUpgrader, ...]


#: The evidence core's space.
CORE_VERSION_SPACE: Final[VersionSpace] = VersionSpace(
    name="core",
    version=CORE_SCHEMA_VERSION,
    minor=CORE_SCHEMA_MINOR,
    baseline=CORE_BASELINE_VERSION,
    upgraders=(),
)

#: The durable space.
DURABLE_VERSION_SPACE: Final[VersionSpace] = VersionSpace(
    name="durable",
    version=DURABLE_SCHEMA_VERSION,
    minor=DURABLE_SCHEMA_MINOR,
    baseline=DURABLE_BASELINE_VERSION,
    upgraders=DURABLE_UPGRADERS,
)


class CoreVersionRefused(ValueError):
    """A stored core or durable document's version is one this build does not read: unreadable, newer, or below the
    baseline (pre-release, or from before a core baseline reset)."""


def upgrade_document(
    document: Mapping[str, Any],
    *,
    steps: Sequence[CoreUpgrader],
    current: int,
    baseline: int,
    space: str = "core",
) -> dict[str, Any]:
    """Read a stored core or durable document at its version and return it at ``current``, through ``steps``.

    Each step from the stored version up to ``current`` is applied when its ``doc_types`` holds the document's
    ``doc_type``, and the document's ``schema_version`` is then set to the step's ``from_version + 1`` here, so a
    step never writes the number itself. A document already at ``current`` is returned as a copy, unchanged.

    :param document: The stored document, as the store returned it.
    :param steps: The upgrade chain (:data:`DURABLE_UPGRADERS` in production; the core's is empty).
    :param current: The version to read to.
    :param baseline: The oldest version read.
    :param space: The version space's name, as a refusal states it.
    :return: A new document at ``current``; the input is not modified.
    :raises CoreVersionRefused: ``schema_version`` is missing or not an integer, above ``current``, below
        ``baseline``, or a step the chain needs is not registered; or a step failed on the document, whatever it
        raised, so a stored read meets one refusal type and never a step's own exception.
    """
    version = document.get("schema_version")
    doc_type = document.get("doc_type")
    if type(version) is not int:
        raise CoreVersionRefused(
            f"this {doc_type or space} document's schema_version is {version!r}, not a {space} version number, so "
            "this build cannot say which shape it was written in"
        )
    if version > current:
        raise CoreVersionRefused(
            f"this {doc_type} document was written under {space} v{version} by a newer build; this build reads "
            f"{space} v{baseline} to v{current}, so it refuses rather than guess what the newer fields mean"
        )
    if version < baseline:
        raise CoreVersionRefused(
            f"this {doc_type} document was written under {space} v{version}, below the {space} baseline "
            f"v{baseline} this build reads from: before the first public release, or before a {space} baseline "
            "reset; such documents are not read"
        )
    upgraded = dict(document)
    by_version = {step.from_version: step for step in steps}
    for step_from in range(version, current):
        step = by_version.get(step_from)
        if step is None:
            raise CoreVersionRefused(f"no {space} upgrader is registered from v{step_from} to v{step_from + 1}")
        if doc_type in step.doc_types:
            try:
                upgraded = step.upgrade(dict(upgraded))
            except CoreVersionRefused:
                raise
            except Exception as failed:  # re-raised as the one refusal a stored read meets, never swallowed
                raise CoreVersionRefused(
                    f"this {doc_type} document could not be read through the {space} v{step_from} to "
                    f"v{step_from + 1} step ({step.reason}): {type(failed).__name__}: {failed}"
                ) from failed
        upgraded["schema_version"] = step_from + 1
    return upgraded


def read_core_minor(document: Mapping[str, Any], *, space: str = "core") -> int:
    """The minor a stored core or durable document was written at: ``0`` when it carries none, refused when it is
    not a number.

    A document stored before a minor existed lacks the key, and reads as its major's first minor, as any optional
    field's absence reads as its default.

    :param document: The stored document, as the store returned it.
    :param space: The version space's name, as a refusal states it.
    :return: Its ``schema_minor``.
    :raises CoreVersionRefused: ``schema_minor`` is present and is not a whole number of zero or more.
    """
    if "schema_minor" not in document:
        return 0
    minor = document["schema_minor"]
    if type(minor) is not int or minor < 0:
        raise CoreVersionRefused(
            f"this {document.get('doc_type') or space} document's schema_minor is {minor!r}, not a {space} minor "
            "number, so this build cannot say whether it knows every field the document holds"
        )
    return minor


def upgrade_durable_document(document: Mapping[str, Any]) -> dict[str, Any]:
    """:func:`upgrade_document` with this build's durable chain, version and baseline.

    :param document: A stored durable document.
    :return: The document at :data:`DURABLE_SCHEMA_VERSION`.
    :raises CoreVersionRefused: See :func:`upgrade_document`.
    """
    return upgrade_document(
        document,
        steps=DURABLE_UPGRADERS,
        current=DURABLE_SCHEMA_VERSION,
        baseline=DURABLE_BASELINE_VERSION,
        space="durable",
    )


__all__ = [
    "CASSETTE_SCHEMA_VERSION",
    "CORE_ADDRESSING_FIELDS",
    "CORE_BASELINE_VERSION",
    "CORE_DOC_TYPES",
    "CORE_RESET_DOC_TYPES",
    "CORE_SCHEMA_MINOR",
    "CORE_SCHEMA_VERSION",
    "CORE_VERSION_SPACE",
    "DURABLE_BASELINE_VERSION",
    "DURABLE_DOC_TYPES",
    "DURABLE_SCHEMA_MINOR",
    "DURABLE_SCHEMA_VERSION",
    "DURABLE_UPGRADERS",
    "DURABLE_VERSION_SPACE",
    "MINOR_ADDITIVITY_SENTENCE",
    "REGENERABLE_SCHEMA_VERSION",
    "REPORT_DOC_SCHEMA_VERSION",
    "CoreUpgrader",
    "CoreVersionRefused",
    "VersionSpace",
    "read_core_minor",
    "upgrade_document",
    "upgrade_durable_document",
]
