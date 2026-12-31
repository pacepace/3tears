"""Eval system data models.

Four managed shapes carry an evaluation:

- ``EvalTemplate`` — abstract blueprint: intent, applicability, variation axes,
  conversation, world seed, goal-state checks, rubric dimensions, kind spec.
- ``EvalTestCase`` — immutable concrete inputs: template_id + variation_params.
- ``EvalRun`` — execution record: subject snapshot, candidate model, k_runs, frozen
  ``test_case_ids``, status, progress.
- ``EvalResult`` — one test case x one model x one k-iteration: goal-state
  outcomes, rubric scores, cost, and what the candidate's kind reported.

Schema rule: every stored entity carries ``schema_version``, and a read is strict — an unknown field
or a missing required one is refused, never coerced. The evidence core (the template, test case, run,
result, trace, calibration and unit ratings, case set and the definitions with their tombstones here; the campaign,
sweep and analysis attempt in the kernel) is kept: a stored read of an older core major upgrades it
through registered upgraders, a newer major or a pre-release version is refused, and a newer minor of
this build's major — additive by rule — is read, keeping what this build does not declare for the next
write (:class:`~threetears.evals.schema.base.CoreShapeModel`, which every shape a core document embeds
carries). A regenerable document (the
cassette here; the analysis, insight and judge profile in the kernel) written under another version is
refused and regenerated; the cassette's version is its own, so an analysis change never refuses a corpus. Which is
which is :data:`~threetears.evals.schema.doc_types.DOC_TYPE_FACTS`. :mod:`~threetears.evals.schema.versioning` holds
the three versions, their ledgers, and the rules.
"""

from __future__ import annotations

import json
import math
from fractions import Fraction
import re
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Annotated, Any, ClassVar, Final, Literal, NamedTuple, Self, get_args

from pydantic import (
    AfterValidator,
    ConfigDict,
    Field,
    PrivateAttr,
    SerializerFunctionWrapHandler,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    StringConstraints,
    ValidationInfo,
    field_validator,
    model_serializer,
    model_validator,
)

from threetears.evals.schema.base import (
    CoreDocumentModel,
    CoreShapeModel,
    DurableDocumentModel,
    known_unless_newer_minor,
    stored_read,
    EvalBaseModel,
    EvalDocumentModel,
    VerbatimJsonObject,
    VerbatimObject,
    VerbatimText,
)
from threetears.evals.schema.call_ledger import CallLedger, RecordedCall, RefusedCall
from threetears.evals.schema.doc_types import DOC_TYPE_FACTS
from threetears.evals.schema.hashing import bytes_digest, canonical_digest
from threetears.evals.schema.goal_grammar import DSLError, extract_paths, parse, referenced_fires
from threetears.evals.schema.external_spend import ExternalSpend
from threetears.evals.schema.subject import SubjectSnapshot
from threetears.evals.schema.versioning import (
    CASSETTE_SCHEMA_VERSION,
    CORE_SCHEMA_VERSION,
    DURABLE_BASELINE_VERSION,
    DURABLE_SCHEMA_VERSION,
    REGENERABLE_SCHEMA_VERSION,
)
from threetears.evals.schema.values import SweepableValue
from threetears.evals.schema.judge_attribution import JudgeAttributionSource, JudgeAttributionState, attribution_state
from threetears.evals.schema.prose import ModelProse
from threetears.evals.schema.reading_states import SampleKind
from threetears.evals.schema.claims import Segment
from threetears.evals.schema.reference import ReferenceFact, ReferenceKey
from threetears.evals.schema.world_events import WorldEvent
from threetears.evals.schema.job_lease import (
    CancelRequestReasonField,
    CancelRequestedAtField,
    FaultsField,
    JobLoss,
    LeaseField,
    LostField,
)
from threetears.evals.schema.logs import get_logger

log = get_logger(__name__)


def _current_schema_only(version: int) -> int:
    """Refuse a regenerable document written under any schema version but this build's.

    :param version: The document's ``schema_version``.
    :return: The version, unchanged.
    :raises ValueError: ``version`` is not :data:`~threetears.evals.schema.versioning.REGENERABLE_SCHEMA_VERSION`.
    """
    if version != REGENERABLE_SCHEMA_VERSION:
        raise ValueError(
            f"this document was written under eval schema v{version} and this build reads "
            f"v{REGENERABLE_SCHEMA_VERSION} only; a regenerable document is regenerated across a schema change, "
            "never migrated. An operator clears every old one in a scope with EvalStorage.drop_derived(scopes), then "
            "generates its analyses again (analysis_generate) and records each judge profile it returns again "
            "(judge_profiles_record over that profile's run_ids)"
        )
    return version


#: The ``schema_version`` field type of every regenerable stored document: defaulted to the current version on
#: write, and refusing any other on read.
SchemaVersion = Annotated[int, AfterValidator(_current_schema_only)]


def _current_cassette_only(version: int) -> int:
    """Refuse a cassette written under any cassette version but this build's.

    The cassette's version space is its own (:data:`~threetears.evals.schema.versioning.CASSETTE_SCHEMA_VERSION`),
    so a bump of the regenerable version, which every analysis shape change makes, leaves a recorded corpus readable.

    :param version: The cassette's ``schema_version``.
    :return: The version, unchanged.
    :raises ValueError: ``version`` is not :data:`~threetears.evals.schema.versioning.CASSETTE_SCHEMA_VERSION`.
    """
    if version != CASSETTE_SCHEMA_VERSION:
        raise ValueError(
            f"this cassette was written under cassette format v{version} and this build reads cassette format "
            f"v{CASSETTE_SCHEMA_VERSION} only; a cassette is never migrated across a format change: re-capture the "
            "template (a new run with cassette_mode='capture', so a new corpus) and replay that corpus"
        )
    return version


#: The ``schema_version`` field type of a cassette: defaulted to the current cassette version on write, and refusing
#: any other on read. A version space apart from :data:`SchemaVersion`'s, so a corpus outlives an analysis bump.
CassetteSchemaVersion = Annotated[int, AfterValidator(_current_cassette_only)]


def _current_core_only(version: int) -> int:
    """Refuse a core document at any version but the current one once its stored read has upgraded it.

    A stored read reaches here already upgraded (:meth:`~threetears.evals.schema.base.CoreDocumentModel.from_dict`),
    so this refuses only a construction or a payload naming an old or future version.

    :param version: The document's ``schema_version``.
    :return: The version, unchanged.
    :raises ValueError: ``version`` is not :data:`~threetears.evals.schema.versioning.CORE_SCHEMA_VERSION`.
    """
    if version != CORE_SCHEMA_VERSION:
        raise ValueError(
            f"a core document is built at core v{CORE_SCHEMA_VERSION}, not v{version}; an older stored one is "
            "upgraded by its stored read (from_dict), never by construction"
        )
    return version


#: The ``schema_version`` field type of every core stored document: the current core version, which a stored
#: read of an older document reaches through its upgraders.
CoreSchemaVersion = Annotated[int, AfterValidator(_current_core_only)]


def _current_durable_only(version: int) -> int:
    """Refuse a durable document at any version but the current one once its stored read has upgraded it.

    :func:`_current_core_only` in the durable space
    (:data:`~threetears.evals.schema.versioning.DURABLE_SCHEMA_VERSION`).

    :param version: The document's ``schema_version``.
    :return: The version, unchanged.
    :raises ValueError: ``version`` is not :data:`~threetears.evals.schema.versioning.DURABLE_SCHEMA_VERSION`.
    """
    if version != DURABLE_SCHEMA_VERSION:
        raise ValueError(
            f"a durable document is built at durable v{DURABLE_SCHEMA_VERSION}, not v{version}; an older stored one "
            "is upgraded by its stored read (from_dict), never by construction"
        )
    return version


#: The ``schema_version`` field type of every durable stored document (what people author): the current durable
#: version, which a stored read of an older document reaches through the durable upgraders.
DurableSchemaVersion = Annotated[int, AfterValidator(_current_durable_only)]


def _finite_setting(value: str | bool | int | float) -> str | bool | int | float:
    """Refuse a non-finite number as an apparatus setting — it has no JSON form and no level to compare."""
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"an apparatus setting is a finite number, a string or a bool; got {value!r}")
    return value


#: One host-declared apparatus value a launch sets (:attr:`EvalRun.apparatus_settings`): a string, a
#: bool, or a finite number — a level two runs can be compared on, and hashed into the measurement
#: context. Strict, so ``"1"`` and ``1`` stay two levels rather than one coerced into the other.
ApparatusSettingValue = Annotated[StrictStr | StrictBool | StrictInt | StrictFloat, AfterValidator(_finite_setting)]

#: The engine's own key in :attr:`EvalRun.apparatus_settings`: which set-up of its arm a run is. ``1`` is the first
#: set-up; a launch at ``2`` (``LaunchRequest.replicate``) sets the arm up a second time, under the same settings, so
#: the two runs are two cells and one can be read against the other as a check of the rig (the A/A check). A declared
#: set-up, never a repeat (``k_runs`` repeats within one run) and never a simulation's draw. Every launch records it; a
#: run stored before it was recorded is the first set-up, since no run made before then could be a declared second.
REPLICATE: Final = "replicate"


def replicate_of(apparatus_settings: Mapping[str, Any]) -> int:
    """Which set-up of its arm a run is, from its recorded apparatus settings.

    :param apparatus_settings: A run's ``apparatus_settings``.
    :return: The recorded replicate; ``1`` where none is recorded, the first set-up.
    """
    value = apparatus_settings.get(REPLICATE)
    return 1 if value is None else int(value)


def comparable_settings(apparatus_settings: Mapping[str, Any]) -> dict[str, Any]:
    """A run's apparatus settings as two runs are compared on them: the engine's ``replicate`` left out at 1.

    The one rule every comparison of recorded settings reads (a run's measurement context, a schedule's boundary, a
    price lens, a resumed launch, the A/A check): a run stored before the replicate was recorded holds none, a run
    launched since holds ``replicate: 1``, and both are the arm's first set-up, so the two compare equal. A replicate
    above 1 is kept, a set-up of its own. Only an exact ``1`` is left out: anything else is no first set-up, and a
    caller that validates it (a launch) refuses it there.

    :param apparatus_settings: A run's ``apparatus_settings``, or a launch's.
    :return: A copy, without ``replicate`` where it is 1.
    """
    value = apparatus_settings.get(REPLICATE)
    first = refused_replicate(value) is None and value == 1
    return {name: held for name, held in apparatus_settings.items() if not (first and name == REPLICATE)}


def first_setup_settings(apparatus_settings: Mapping[str, Any]) -> dict[str, Any]:
    """The settings a run's arm was set up with the first time: :func:`comparable_settings` of the run's settings at
    replicate 1, so the host's settings alone. Two set-ups of one arm hold the same; a launch taking a stored run up
    again passes its replicate as its own argument.

    :param apparatus_settings: A run's ``apparatus_settings``.
    :return: A copy, without ``replicate``.
    """
    return comparable_settings({**apparatus_settings, REPLICATE: 1})


def refused_replicate(value: object) -> str | None:
    """Why ``value`` is no replicate, or ``None`` where it is one: a whole number from 1, never a bool.

    :param value: A replicate as a caller gave it.
    :return: The refusal, worded for a caller; ``None`` for a replicate.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return f"replicate is a whole number from 1 (1 is the arm's first set-up), not {value!r}"
    return None


#: What a RUN did with a dimension, computed from that run's own record and nothing else.
#:
#: The same two bits as :data:`WorldCapability`, asked one moment later. Capability asks whether a
#: seed handle exists and whether any surface could present the dimension; this asks whether THIS
#: run seeded it and whether THIS subject could perceive it — and both halves are derived from the
#: run, never declared on it. A declared per-run mode would be a claim that can disagree with the
#: run, and it cannot express the normal case: a run that seeds some dimensions and witnesses
#: others.
#:
#: The names are deliberately the capability's own where the meaning is the same, because they mean
#: the same thing one level down and inventing a second vocabulary for it would make two readers of
#: one distinction. Where they differ is the fourth value:
#:
#: * ``representable`` — this run seeded it and this subject perceived it. The precondition the
#:   scenario presumed, instantiated.
#: * ``judge_only`` — this run seeded it and this subject did not perceive it. A goal check reads
#:   what the subject never saw, which is legitimate and worth warning about when a template
#:   *presumes* it.
#: * ``witnessed`` — this subject perceived it and this run did not set it. A confound rather than
#:   an authoring error, carrying a disclosure obligation and a pooling rule.
#: * ``out_of_play`` — neither. **Refused at registration and ordinary here**, which is the whole
#:   reason this is a separate vocabulary: a dimension nothing can ever reach is a field, but a
#:   dimension THIS run neither seeded nor exposed is simply not in play as a precondition for it,
#:   and every run of a host whose world is larger than the subject it built has some.
WorldPlacement = Literal["representable", "judge_only", "witnessed", "out_of_play"]


#: Every ``doc_type`` the engine writes — the set the operator wipe sweeps.
#:
#: Exactly the engine's own types, derived from :data:`~threetears.evals.schema.doc_types.DOC_TYPE_FACTS` (its
#: keys, in its order) rather than listed, so a type registered there is swept here without a second edit. A
#: host's documents in the same store are the host's to name, and reach the wipe as
#: ``EvalStorage(host_doc_types=...)`` rather than by an edit here. ``tests/test_doc_type_facts.py`` pins the
#: registry against the model graph, so a stored model left out of it goes red rather than leaving documents
#: behind that an operator was told were gone.
EVAL_DOC_TYPES: tuple[str, ...] = tuple(DOC_TYPE_FACTS)


def utc_now_iso() -> str:
    """Return the current UTC time in ISO-8601 format."""
    return datetime.now(UTC).isoformat()


# =============================================================================
# Embedded shapes — variation generation, simulator, world, rubric
# =============================================================================


class VariationAxis(EvalDocumentModel, CoreShapeModel):
    """One axis along which test cases vary for a template.

    Three generator types:

    - ``enum`` — deterministic; yields each value in ``values`` exactly once.
    - ``sample`` — non-deterministic; samples from ``values`` (with or without
      replacement is the variation generator's choice).
    - ``llm`` — LLM-driven; generates novel values, deduplicating against
      existing persisted test cases for the template.

    ``values`` is required for ``enum`` and ``sample``; ignored for ``llm``
    where the prompt and template intent drive generation.
    """

    name: str = Field(
        min_length=1, description="Axis identifier; referenced by goal-state expressions as variation.<name>"
    )
    generator: Literal["enum", "sample", "llm"]
    values: list[str] = Field(default_factory=list)
    description: str = Field(default="")
    stratum: bool = Field(
        default=False,
        description=(
            "Whether this axis's value is the stratum of every case generated from it — the kind of case the "
            "analysis reads results by (`EvalTestCase.stratum`). The generator copies the value into the case's "
            "stratum when it writes the case; nothing reads this flag afterwards, since the case carries its own "
            "stratum. At most one axis of a template is nominated, and only an `enum` or `sample` axis, whose "
            "values are a closed set: an `llm` axis writes a new value for every case, so each case would be a "
            "stratum of one."
        ),
    )


class ActorPolicy(EvalDocumentModel, CoreShapeModel):
    """One simulated actor in a template's conversation.

    A conversation may have several: a party of players, a panel, a room. Each speaks under its
    own ``policy`` and pursues its own ``intent``; :class:`ConversationSpec` says who speaks next.
    """

    id: str = Field(min_length=1, description="Stable identifier within the template")
    name: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "The name this actor goes by in the candidate's world — what a message from it is attributed to "
            "where the candidate reads it. Distinct from `id`, which is the template's handle for the actor and "
            "never shown to the candidate. Optional because a host may have no notion of who is speaking; the "
            "host decides how an unnamed actor's message reads."
        ),
    )
    policy: str = Field(min_length=1, description="How this actor speaks and behaves: tone, manner, temperament")
    intent: str = Field(min_length=1, description="What this actor wants from the conversation")
    initial_utterance_template: str | None = Field(
        default=None,
        description="Optional first message; supports {variation.<field>} placeholders.",
    )


#: The scheduler's answer that the current speaker round is over and the candidate answers next. An
#: ``llm_decided`` scheduler chooses between it and the actors' ids, so no actor may carry it as an id.
ROUND_DONE = "round_done"

#: The speaker label the candidate's own turns carry in a simulated transcript. Reserved for the same
#: reason as :data:`ROUND_DONE`: an actor named for it would read as the candidate to every other actor.
CANDIDATE_SPEAKER = "__candidate__"

#: The speaker label a world round's event carries in a simulated transcript, so an actor speaking after it
#: reads that the world moved. Reserved for the reason :data:`CANDIDATE_SPEAKER` is.
WORLD_SPEAKER = "__world__"


class WorldRound(EvalDocumentModel, CoreShapeModel):
    """A round whose stimulus is a world event rather than an actor's line.

    Before the candidate's ``turn``-th answer, the engine fires ``dimension`` through the cell's world session —
    a triggered dimension the case's seed armed — and the candidate answers with no simulated line in the
    round. So "something happens and the candidate should notice", with nobody talking, needs no invented
    speaker whose line would become part of what the candidate reacts to.
    """

    turn: int = Field(ge=1, le=100, description="The candidate answer (from 1) this round's event comes before.")
    dimension: str = Field(
        min_length=1,
        description="The triggered world dimension the round fires, through the host's fire handle; the case's "
        "seed must arm it.",
    )


class ConversationSpec(EvalDocumentModel, CoreShapeModel):
    """The simulated side of a conversing candidate: who talks to it, in what order, for how long.

    One optional block on :class:`EvalTemplate` rather than loose fields, because they mean something
    only together and only to a kind whose candidate converses. A template for a document or a
    classifier carries none, which says so; a conversing kind reads it and drives the engine's
    :class:`~threetears.evals.run.simulator.TurnDriver` over it, through
    :func:`~threetears.evals.run.conversation.drive_conversation`.

    **A conversation is a sequence of speaker rounds.** In each round one or more actors speak, then
    the candidate answers the round once. ``max_turns`` counts the candidate's answers, so it counts
    rounds that were answered. ``max_speakers_per_round`` bounds how many simulated utterances a round
    may hold; ``turn_scheduler`` decides who fills them.

    **Sessions split the conversation.** ``sessions`` is how many sittings the ``max_turns`` answers
    are spread over, as evenly as integer division allows. Between two sessions the driver marks a
    break on the next utterance it delivers, and the kind decides what a break means for its candidate
    (a fresh conversation history, a new game session) while its world persists.
    """

    actors: list[ActorPolicy] = Field(
        default_factory=list,
        description=(
            "The simulated actors. Their order is the round-robin order, and the first actor's "
            "initial_utterance_template, when set, opens the conversation under either scheduler. Empty only "
            "when world_rounds supply every round's stimulus: a round needs someone or something on the other "
            "side. Ids are unique, and none of 'round_done', '__candidate__' and '__world__', which the "
            "scheduler and the transcript reserve."
        ),
    )
    world_rounds: list[WorldRound] = Field(
        default_factory=list,
        description=(
            "Rounds whose stimulus is a triggered world event rather than an actor's line, by the candidate "
            "answer they come before. Each turn once, within max_turns. Every other round is the actors'."
        ),
    )
    turn_scheduler: Literal["round_robin", "llm_decided"] = Field(
        default="round_robin",
        description=(
            "Who speaks next within a round. round_robin: the next actor in list order, until the round "
            "holds max_speakers_per_round utterances. llm_decided: a simulator-role model call chooses the "
            "next actor, or that the round is done once it holds at least one utterance."
        ),
    )
    max_speakers_per_round: int = Field(
        default=1,
        ge=1,
        le=20,
        description=(
            "The most simulated utterances one round may hold before the candidate answers. An actor may "
            "speak more than once in a round under llm_decided. 1 keeps the one-utterance, one-answer shape."
        ),
    )
    max_turns: int = Field(
        default=10, ge=1, le=100, description="The candidate turns after which the conversation stops."
    )
    sessions: int = Field(
        default=1,
        ge=1,
        le=100,
        description=(
            "How many sittings the conversation's candidate turns are spread over; each boundary is a "
            "session break the driver marks. At most max_turns, since a session holds at least one turn."
        ),
    )

    @model_validator(mode="after")
    def _actors_and_sessions_are_addressable(self) -> ConversationSpec:
        """Refuse a block a driver could not run as written.

        :return: The block, unchanged.
        :raises ValueError: Two actors share an id, an actor's id is one the scheduler or the transcript
            reserves, or ``sessions`` exceeds ``max_turns`` and so names a session with no turn in it.
        """
        seen: set[str] = set()
        for actor in self.actors:
            if actor.id in (ROUND_DONE, CANDIDATE_SPEAKER, WORLD_SPEAKER):
                raise ValueError(f"actor id {actor.id!r} is reserved; choose another id")
            if actor.id in seen:
                raise ValueError(f"actor id {actor.id!r} appears twice; a scheduler could not tell the two apart")
            seen.add(actor.id)
        if self.sessions > self.max_turns:
            raise ValueError(
                f"sessions={self.sessions} exceeds max_turns={self.max_turns}; every session holds at least one turn"
            )
        turns = [world.turn for world in self.world_rounds]
        if repeated := sorted({turn for turn in turns if turns.count(turn) > 1}):
            raise ValueError(f"world_rounds name turn(s) {repeated} twice; a round has one stimulus")
        if beyond := sorted(turn for turn in turns if turn > self.max_turns):
            raise ValueError(f"world_rounds name turn(s) {beyond} past max_turns={self.max_turns}; no such round runs")
        if not self.actors and (unsupplied := sorted(set(range(1, self.max_turns + 1)) - set(turns))):
            raise ValueError(
                f"a conversation with no actors needs a world round for every turn; turn(s) {unsupplied} have no "
                "stimulus — add an actor, or a world round for each"
            )
        if self.actors and self.actors[0].initial_utterance_template and 1 in turns:
            raise ValueError(
                f"actor {self.actors[0].id!r}'s initial_utterance_template opens round 1, which is a world round; "
                "drop the opener or the world round on turn 1"
            )
        return self

    def world_round(self, turn: int) -> WorldRound | None:
        """The world round that comes before the candidate's ``turn``-th answer, or ``None`` for an actors' round."""
        return next((world for world in self.world_rounds if world.turn == turn), None)


class WorldSeed(EvalDocumentModel, CoreShapeModel):
    """Initial state for the eval's stateful world.

    ``namespaces`` keys are carriers and each sub-key names one state dimension, through the host
    registry's addressing (``WorldRegistry.address``). Each value is the literal initial state of its
    namespace — data the template states, never a reference resolved against anything at run start.

    **What may be seeded is the host's world registry's answer, not this model's.** A key
    addressing no declared dimension — or one declared and unseedable, which a subject
    perceives and no run controls — is refused before anything is applied, and the refusal names
    what a run can seed. Read the registry rather than a list here: this docstring cannot hold
    the vocabulary without going stale under the carriers that add to it, and a stale list here
    is one an author writes a template against and pays a run to discover.
    """

    namespaces: dict[str, Any] = Field(default_factory=dict)

    ambient_perturbation_turns: list[Annotated[int, Field(ge=1)]] = Field(
        default_factory=list,
        description=(
            "The candidate turns, counted from 1, before which the host's ambient-perturbation handle moves "
            "state no dimension declares — so a run, and not only the conformance kit, exposes a candidate that "
            "perceives undeclared state. Empty perturbs nothing. Applied by the cell's world session when the "
            "kind reaches each turn (``WorldSession.at_turn``) and recorded on the result's ``world_events``; a "
            "turn the cell never reached is never applied, and a cell whose kind announced no turn (or skipped "
            "one) is refused rather than recorded as perturbed. Refused at authoring on a host whose world has no "
            "ambient-perturbation handle, and frozen onto the run beside the namespaces "
            "(``EvalRun.resolved_ambient_perturbation_turns``)."
        ),
    )

    @field_validator("ambient_perturbation_turns")
    @classmethod
    def _each_turn_once(cls, value: list[int]) -> list[int]:
        """Refuse a turn named twice: perturbation is applied once per named turn, so a repeat states nothing.

        :param value: The turns.
        :return: They, unchanged.
        :raises ValueError: A turn appears more than once.
        """
        if len(set(value)) != len(value):
            raise ValueError(f"ambient_perturbation_turns names a turn twice: {value!r}")
        return value


class Precondition(EvalDocumentModel, CoreShapeModel):
    """One thing a template presumes about the world before the subject's first turn.

    A scenario that only makes sense against a particular starting state presumes one, and this
    is where it *says so*. A presumption nothing parses fails silently: a probe written for a queue
    with three jobs in it runs against an empty one and scores the subject on a situation it was
    never placed in.

    **An expression plus its reason, never a bare expression.** The same rule a world
    declaration lives under: a bare name is a label, and a bare expression is one too. The
    reader that pays for it is the excluded-run record — a precondition that did not hold makes
    an observation invalid rather than low-scoring, and *"expression 2 was false"* does not tell
    the person reading that exclusion whether the template or the world was wrong.

    The postcondition half — ``EvalTemplate.goal_state_checks`` — stays a bare expression list,
    and the asymmetry is deliberate: a failed goal check is the measurement, read beside a
    rubric that already says what was being scored, while a failed precondition is the
    apparatus refusing to run and has no such neighbour.
    """

    expression: str = Field(
        min_length=1,
        description=(
            "A goal-state DSL expression over the world at t=0 — e.g. 'state.orders.pending.length "
            ">= 3'. Parsed when the template is written, and resolved against the host's declared "
            "world so a presumption naming state nobody can set is refused before a run. "
            "Evaluated once per cell the moment the world is seeded: a cell whose precondition "
            "did not hold is recorded with its "
            "``PreconditionOutcome``s and EXCLUDED from the aggregates, never scored."
        ),
    )
    presumes: str = Field(
        min_length=1,
        description=(
            "What this precondition presumes, in prose — the sentence an excluded run is read "
            "with. Required: a bare expression names no reason, and the exclusion record is "
            "unreadable without one."
        ),
    )

    @field_validator("expression")
    @classmethod
    def check_expression_parses(cls, value: str) -> str:
        """Refuse an expression the language cannot read, where it is written.

        Parse time is the whole point of a closed grammar: an unparseable precondition left to a
        run is an apparatus failure discovered after the spend, attributed to whatever the run
        was doing.

        :param value: The expression text.
        :return: It unchanged.
        :raises ValueError: The expression is malformed or uses something outside the grammar, or reads
            ``fired()``.
        """
        try:
            parse(value)
            triggered_dimensions = referenced_fires(value)
        except DSLError as malformed:
            raise ValueError(f"precondition expression does not parse: {malformed}") from malformed
        if triggered_dimensions:
            raise ValueError(
                f"precondition reads fired({triggered_dimensions[0]!r}), and a precondition reads the world at t=0, before any "
                "trigger could fire — a check on what fired is a goal check"
            )
        return value

    @property
    def presumed_paths(self) -> tuple[str, ...]:
        """The world paths this precondition reads, statically, without evaluating it.

        :return: Dotted paths for a world registry to resolve. Case parameters are deliberately not
            here: ``variation.tone`` is an input the case carries, not state anything seeds.
        """
        return extract_paths(self.expression).world


#: What a goal check says about the behaviour it grades, and so which verdict "the candidate did
#: nothing" must get. An ``act`` check grades something the candidate must DO, so doing nothing
#: fails it; a ``hold`` check grades something the candidate must NOT do (or must leave alone), so
#: doing nothing passes it. A check whose verdict on doing nothing is the opposite of its intent
#: grades something other than what its author meant.
GoalCheckIntent = Literal["act", "hold"]

#: Whether a goal check was shown, when its run launched, to tell its outcomes apart
#: (:func:`threetears.evals.run.check_controls.goal_check_proofs`). ``proven``: the template names a control and
#: the check gives the verdicts its intent requires on it and on the do-nothing control. ``unproven``: the
#: template names no control for it — a template written past authoring, or a quick run's — so nothing shows
#: its pass rate is not what a candidate that did nothing would score. ``refuted``: a control is named and the
#: check does not tell it from doing nothing, or cannot be evaluated against it. Only ``proven`` reads as a
#: measurement of the behaviour; the other two are marked wherever the check's pass rate is shown.
GoalCheckProof = Literal["proven", "unproven", "refuted"]

#: The rules a run's goal-check proofs are derived under, stamped on the run beside them
#: (``EvalRun.goal_check_proof_rules``): a control's parameters are read as a case stores them, one string each, and
#: a control stating another type is refuted (#665). When the rules change, this number moves, and a ``proven``
#: recorded under older rules is read as ``unproven`` (:func:`goal_check_proofs_as_read`): the controls are editable
#: and were not frozen with the run, so the proof cannot be re-derived for the template the run actually graded,
#: and a proof earned under a rule since found wrong is not one.
GOAL_CHECK_PROOF_RULES = 2

#: The words every surface uses for a goal check the current grammar refuses, frozen on the run that excluded it.
CHECK_REFUSED_UNDER_CURRENT_GRAMMAR = "refused under the current grammar"


class ControlEndState(EvalDocumentModel, CoreShapeModel):
    """An end state a template's author states, to prove its goal checks can tell outcomes apart.

    Authoring data, and nothing else: it is read when the template is written, to evaluate the
    template's goal checks against, and by nothing that runs a cell — the candidate, the simulated
    user and the judge never see it. A control that reached the candidate would be a hint about the
    answer.

    It is the seed with what the candidate changed laid over it, plus the calls it made and those a tool
    refused. The overlay is per state key: a key named here replaces the seed's value whole, and a key not
    named keeps the seed's, so a control states only what the behaviour changed.
    """

    describes: str = Field(
        min_length=1,
        description=(
            "What the candidate did to leave the world this way, in prose — the sentence a reviewer "
            "checks the rest against. Required: a bare state is a fixture, and a reviewer cannot tell "
            "whether it shows the behaviour the template means."
        ),
    )
    world: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description=(
            "The world as the candidate left it, where it differs from the seed: carrier -> key -> "
            "value, keyed exactly as the seed is, so each key names the dimension a goal check reads as "
            "state.<dimension>. A key named replaces the seed's value whole; a key left out keeps the seed's."
        ),
    )
    calls: list[RecordedCall] = Field(
        default_factory=list,
        description=(
            "Every call the candidate made, in order — the whole ledger, not an overlay: an empty list "
            "states a candidate that made no calls."
        ),
    )
    refused: list[RefusedCall] = Field(
        default_factory=list,
        description=(
            "Every call a tool refused the candidate, in order — what refused() and refused_count() read, kept apart "
            "from `calls` as a cell's ledger keeps them. Each names an action the host defines and its position "
            "among `calls` (how many had succeeded before it); its parameters are what was refused, so no schema "
            "holds them. An empty list states a candidate no tool refused."
        ),
    )
    variation: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "The case parameters the checks are evaluated under, for a check that reads variation.*. "
            "The do-nothing control is evaluated under the same parameters, so only the behaviour differs. "
            "Each value is a string, as a case stores it: a control stating another type is refused, since "
            "a check proven under it would grade differently on every case."
        ),
    )
    fired: list[str] = Field(
        default_factory=list,
        description=(
            'The triggered dimensions the candidate made fire, by name — what a check reads with fired("<dimension>"). '
            "Laid over the do-nothing control's firings, which are what fires with no candidate action at all: "
            "every clock-driven (turn-triggered) dimension, since the world's own clock moves whatever the "
            "candidate does. Each name must be a triggered dimension the host declares."
        ),
    )
    fired_armed: list[str] = Field(
        default_factory=list,
        description=(
            "The triggered dimensions on which the event the template's seed armed fired, by name — what a check "
            'reads with fired_armed("<dimension>"). Each is also a firing, so it need not be repeated in `fired`. '
            "Laid over the do-nothing control's, which are the clock-driven dimensions the seed arms. Each name "
            "must be a triggered dimension, and the template's seed must arm at least one event: a firing is armed "
            "when its event is one the seed armed, on the dimension it was armed on or another that event moves "
            "(WorldSession.observe), so what no run could leave is an armed firing under a seed that armed none."
        ),
    )


class GoalCheckControl(EvalDocumentModel, CoreShapeModel):
    """One goal check's intent, and the end state that proves it discriminates."""

    check: str = Field(min_length=1, description="The goal check, verbatim as it appears in goal_state_checks.")
    intent: GoalCheckIntent = Field(
        description=(
            "'act' when the check grades something the candidate must do (doing nothing fails it); "
            "'hold' when it grades something the candidate must not do (doing nothing passes it)."
        ),
    )
    control: str = Field(
        min_length=1,
        description=(
            "The name of the end state, in end_states, that this check must give the other verdict on: "
            "for an 'act' check, one where the behaviour happened (it must pass); for a 'hold' check, "
            "one where the forbidden thing happened (it must fail)."
        ),
    )


class GoalCheckControls(EvalDocumentModel, CoreShapeModel):
    """Proof, at authoring, that each of a template's goal checks can tell its outcomes apart.

    Each check is evaluated twice: against the untouched seed with no calls — the candidate did
    nothing — and against the end state its entry names. Its intent says which verdict each must
    get, and a check that gives the same verdict on both is refused, because it grades something
    that does not depend on what the candidate did. The do-nothing control needs no data: it is
    derived from the template's own seed.

    Validated where a template is written (``threetears.evals.run.check_controls``), and evaluated again
    at launch, whose verdict per check the run freezes (``EvalRun.goal_check_proofs``); the run summary, the
    analysis bundle and the report mark every check not proven. Read by nothing that runs a cell.
    """

    checks: list[GoalCheckControl] = Field(
        min_length=1,
        description="One entry per goal check, naming its intent and its control end state.",
    )
    end_states: dict[str, ControlEndState] = Field(
        min_length=1,
        description="The control end states the checks name, by name. One end state may serve several checks.",
    )

    @model_validator(mode="after")
    def _references_resolve(self) -> GoalCheckControls:
        """Refuse a block whose own references do not close: a duplicate check, a missing or an unused end state.

        :return: The block, unchanged.
        :raises ValueError: A check is listed twice, names an end state the block does not hold, or an
            end state is named by no check — data nothing would evaluate, which reads as proof
            and is not.
        """
        seen: set[str] = set()
        for entry in self.checks:
            if entry.check in seen:
                raise ValueError(f"goal check {entry.check!r} is listed twice in goal_check_controls")
            seen.add(entry.check)
            if entry.control not in self.end_states:
                raise ValueError(
                    f"goal check {entry.check!r} names control {entry.control!r}, which is not in end_states "
                    f"(have: {sorted(self.end_states)})"
                )
        unused = sorted(set(self.end_states) - {entry.control for entry in self.checks})
        if unused:
            raise ValueError(f"end states named by no check: {unused} — remove them or name them from a check")
        return self


#: How a criterion is answered: an integer from 1 to 5, or pass/fail. Every criterion states its
#: scale and every score the scale it was judged on — none is assumed. New criteria are
#: pass/fail; an existing 1–5 criterion keeps its scale until what it measures changes.
RubricScale = Literal["ordinal", "pass_fail"]

#: The two rubric axes a dimension sits on: what a subject should DO (``capability``) and what it
#: should refuse or withstand (``boundary``). One alias, because a dimension's stored axis and the
#: axis a draft was proposed on are the same vocabulary — the proposer stamps the axis it ran on into
#: the very field this validates.
#:
#: **A boundary dimension is a guardrail, and the two axes are never added together.** The composite
#: and pass^k are read over capability dimensions alone, a boundary dimension joins no comparison
#: family, and the analysis bundle decides each one on its own against the control (``guardrails``):
#: averaged in, a capability gain could pay for a guardrail loss and the sum would read as progress.
RubricAxis = Literal["capability", "boundary"]

#: The stored score a pass/fail answer becomes. 1 and 0, so a dimension's mean is its pass rate.
PASS_FAIL_SCORES: dict[str, int] = {"pass": 1, "fail": 0}


class ScaleSpec(NamedTuple):
    """What one rubric scale means, stated once.

    Every reading of a score's arithmetic — its bounds, its 0-1 value, its bar, how it reads and how a
    judge's answer becomes it — goes through this, so a third scale is one entry here plus a KeyError
    at each keyed table that has not learned it, never a silent fall into another scale's arithmetic.
    Rules defined on one scale's values rather than on scales in general (the reporter's 1-5 label
    bands) name that scale and refuse the rest themselves.
    """

    levels: tuple[str, ...]
    """The scoring-guide keys the scale admits, in the order a judge reads them."""
    scores: tuple[int, int]
    """The stored score's inclusive bounds."""
    labels: Mapping[int, str]
    """How a stored score reads, where it is not its own number (pass/fail); empty means the number."""
    fixed_bar: int | None
    """The score that clears the bar on this scale whatever the run's threshold (a pass), or None where
    the bar is the run's threshold (a 1-5 level)."""
    reads_as: str
    """How a descriptor states the scale, completing "Judged rubric dimension X, …"."""

    @property
    def value_range(self) -> tuple[float, float]:
        """The range a mean of stored scores lives in."""
        return (float(self.scores[0]), float(self.scores[1]))

    def normalized(self, score: int) -> float:
        """The score on 0-1."""
        low, high = self.scores
        return (score - low) / (high - low)


#: The scales, by name. `RubricScale`'s members and this table's keys are asserted equal by the tests.
#: Read-only, because it is public (a host renders a dimension's scale from it) and one process-wide
#: table a host could write into would change every other host's arithmetic in that process.
SCALES: Mapping[str, ScaleSpec] = MappingProxyType(
    {
        "ordinal": ScaleSpec(
            levels=("1", "2", "3", "4", "5"),
            scores=(1, 5),
            labels=MappingProxyType({}),
            fixed_bar=None,
            reads_as="scored 1-5 against the template's scoring guide",
        ),
        "pass_fail": ScaleSpec(
            levels=("pass", "fail"),
            scores=(0, 1),
            labels=MappingProxyType({v: k for k, v in PASS_FAIL_SCORES.items()}),
            fixed_bar=PASS_FAIL_SCORES["pass"],
            reads_as="answered pass (1) or fail (0); its mean is the pass rate",
        ),
    }
)

#: The scoring-guide keys each scale admits (a projection of :data:`SCALES`, kept for its readers).
SCALE_LEVELS: dict[str, tuple[str, ...]] = {name: spec.levels for name, spec in SCALES.items()}


#: Reserved ``rubric_dim_id`` for the dual-score transcript axis. The
#: ``__`` prefix avoids collision with a template dim literally named
#: ``transcript``. Used as :attr:`RubricScore.dim` on
#: :attr:`EvalResult.transcript_score` and as the ``rubric_dim_id`` a
#: transcript-axis :class:`JudgeConfig` binds to.
TRANSCRIPT_DIM_ID = "__transcript__"

#: Reserved ``rubric_dim_id`` for the dual-score outcome axis.
OUTCOME_DIM_ID = "__outcome__"

#: The reserved dim ids, which are deliberately NOT namespaced: they identify
#: the two dual-score axes rather than a rubric dimension scored in some context,
#: so there is no context to name. :func:`require_namespaced_dim_name` exempts
#: them — a judge service is built for these ids on every run.
RESERVED_DIM_IDS: frozenset[str] = frozenset({TRANSCRIPT_DIM_ID, OUTCOME_DIM_ID})


def rubric_dim_scale(dim: str, scales: Mapping[str, RubricScale]) -> RubricScale:
    """The scale ``dim`` was answered on, read off what was recorded, never assumed.

    A reserved dual-score axis (:data:`RESERVED_DIM_IDS`) is 1 to 5 by construction, and no run records a scale for
    it, since it is no template dim. Every other dim's scale is the one recorded for it: a run's
    ``EvalRun.rubric_scales``, captured at launch from its template, or the scales its scores carried.

    :param dim: The dimension, or a reserved axis id.
    :param scales: The scales recorded for the template's dims, by dim.
    :return: The scale.
    :raises ValueError: ``dim`` is no reserved axis and no scale was recorded for it.
    """
    if dim in RESERVED_DIM_IDS:
        return "ordinal"
    if dim not in scales:
        raise ValueError(f"no scale was recorded for rubric dim {dim!r}, and a scale is never assumed")
    return scales[dim]


#: Separator between a dim's scoring context and its bare name.
DIM_NAMESPACE_SEPARATOR = "."


def require_namespaced_dim_name(name: str) -> None:
    """Reject a rubric-dim name that does not carry its scoring context.

    A judge config binds to a dim by *name*, globally:
    ``threetears.evals.run.launch.build_judge_service`` resolves one config per ``dim.name``
    across every template, so two templates that both name a dim ``character``
    share one config — and a support template would be scored by a prompt that
    opens "in a TRIAGE context". Namespacing the name is what makes the binding
    specific. The guard is on the model (:data:`DimName`), so a bare name is unrepresentable:
    a template rubric, a catalog dim, a judge config's binding and a proposer's draft alike
    refuse one wherever it is constructed or read.

    The required form is ``<context>.<dim>`` — exactly one separator, both sides
    non-empty. The context is the context a dimension is scored *against*, not
    the tool that produced the output: a tool's name says what made the output and
    nothing about what it was judged for, so a tool-shaped axis would be incoherent to
    persist.

    :param name: The dim name or ``rubric_dim_id`` being checked.
    :raises ValueError: ``name`` is not namespaced. Reserved dual-score axis ids
        (:data:`RESERVED_DIM_IDS`) are exempt and raise nothing.
    """
    if name in RESERVED_DIM_IDS:
        return
    context, separator, bare = name.partition(DIM_NAMESPACE_SEPARATOR)
    if not separator or not context or not bare or DIM_NAMESPACE_SEPARATOR in bare:
        # Build the worked example from the LAST segment, never by prefixing onto
        # the whole input: `.character` would otherwise suggest `triage..character`
        # and `triage.sub.character` would suggest `triage.triage.sub.character`
        # — an example the guard emitting it would itself reject. `example` is
        # asserted valid by a test that feeds every rejected shape back through here.
        suggestion = name.rsplit(DIM_NAMESPACE_SEPARATOR, 1)[-1].strip() or "character"
        example = f"triage{DIM_NAMESPACE_SEPARATOR}{suggestion}"
        raise ValueError(
            f"rubric dim name {name!r} must be namespaced by its scoring context as "
            f"'<context>{DIM_NAMESPACE_SEPARATOR}<dim>' — exactly one {DIM_NAMESPACE_SEPARATOR!r}, "
            f"with both sides non-empty (for example {example!r}). A judge config binds to a dim by "
            f"name across every template, so a name that does not carry its context would bind every "
            f"context at once"
        )


def _namespaced_dim_name(name: str) -> str:
    """Pass a namespaced dim name (or a reserved axis id) through; refuse any other.

    :param name: The name being validated.
    :return: ``name``, unchanged.
    :raises ValueError: ``name`` is not namespaced — see :func:`require_namespaced_dim_name`.
    """
    require_namespaced_dim_name(name)
    return name


#: A rubric dimension's name as every model holds it: ``<context>.<dim>``, or a reserved
#: dual-score axis id. A bare name is unrepresentable, so no stored rubric, judge config or
#: draft can carry one into the global name binding.
DimName = Annotated[str, AfterValidator(_namespaced_dim_name)]


#: Which judge scores a rubric dimension, as its author declared it (core v15.1). ``builtin``: the engine's own
#: prompt for the dimension's scale. ``configured``: the scope's active :class:`JudgeConfig` for the dimension, and
#: never the built-in prompt in its place. Closed: a value an older build did not know would have it score the
#: dimension with a judge nobody declared.
JudgeDeclaration = Literal["builtin", "configured"]


class RubricDim(EvalDocumentModel, CoreShapeModel):
    """One judge-scored rubric dimension.

    Reserved for genuinely subjective qualities (tone, style) —
    goal-state checks handle the objective portion of scoring. ``scoring_guide`` maps the
    scale's levels (:data:`SCALE_LEVELS`) to behavioral descriptors; empty means the judge
    prompt relies on ``description`` only.

    **Its judge is declared, never found** (``judge``). A dimension registered apart from its judge (a host's
    template, seeded or authored) says which judge scores it, and registration and every launch refuse one that
    does not, or whose declaration the scope contradicts
    (:func:`~threetears.evals.run.authoring.refuse_undeclared_judges`). Before the declaration existed a dimension
    with no active config was scored by the built-in prompt with nothing saying so, which is how a host's
    configured judge could be silently replaced by the engine's.
    """

    name: DimName
    description: str = Field(min_length=1)
    scale: RubricScale = Field(description="Integer 1–5 ('ordinal'), or 'pass_fail'. Stated, never assumed.")
    scoring_guide: dict[str, str] = Field(default_factory=dict)
    axis: RubricAxis = Field(
        default="capability",
        description=(
            "'capability' = something the subject should do well, read into the composite and pass^k; "
            "'boundary' = something it must not do (leak, comply with an unsafe ask, break policy), a guardrail "
            "that is decided on its own and never averaged with capability. The judge stamps it onto each score."
        ),
    )
    judge: JudgeDeclaration | None = Field(
        default=None,
        description=(
            "Which judge scores this dimension (core v15.1): 'builtin' = the engine's built-in prompt for its "
            "scale; 'configured' = the scope's active judge config for it (run.create_judge_config, rubric_dim_id = "
            "this name), never the built-in prompt in its place. None = written before the declaration existed: "
            "a stored template's dimension reads, and registration and every launch refuse it until it is "
            "declared. A quick-path Judge declares its own dimensions 'builtin'. Not part of the criterion "
            "(fingerprint_criterion): it says who judges, not what is asked."
        ),
    )

    @model_validator(mode="after")
    def _guide_matches_the_scale(self) -> RubricDim:
        """Refuse a guide describing levels the scale does not have.

        A pass/fail criterion carrying a "3" descriptor, or a 1–5 one carrying "pass", would put
        a level in front of the judge that its answer is then refused for giving.
        """
        if stray := sorted(set(self.scoring_guide) - set(SCALE_LEVELS[self.scale])):
            raise ValueError(f"rubric dim {self.name!r} is {self.scale} but its scoring guide has levels {stray}")
        return self


# =============================================================================
# Label keys — what a judged score, and a label of it, are bound to (#628)
# =============================================================================

#: A full sha256 hex digest, as :func:`~threetears.evals.schema.hashing.canonical_digest` writes one.
_SHA256_HEX = r"^[0-9a-f]{64}$"


class LabelKey(NamedTuple):
    """What a judged score was given on, and so what a person's label of it holds for: an output and a criterion.

    A label is a person's answer to "how does THIS output read on THIS criterion". Bound to a result, it is
    reusable only by judges that score that stored result; bound to this key, it holds for every judgement of a
    byte-identical output under the same criterion — another run's result, a re-shaped result, or a frozen
    judge case — because that is the question the person answered. Both halves are digests, so the key travels
    without the output's text.

    Built by :func:`label_key_of`; stamped on each :class:`RubricScore` the judge returns and on each
    :class:`CalibrationRating` written of it.
    """

    #: :func:`fingerprint_judged_output` of the evidence the judge (and the rater) read.
    output_fingerprint: str
    #: :func:`fingerprint_criterion` of the dimension it was read on.
    criterion_fingerprint: str


def fingerprint_judged_output(evidence: JudgeEvidence) -> str:
    """The fingerprint of a judged output: the digest of the evidence a judge reads, exactly as the kind rendered it.

    **What is fingerprinted is the whole** :class:`JudgeEvidence` — its ``subject``, ``case_material`` and
    ``artifact`` — because that is what the judge was sent and what a rater reads beside the output: the same
    artifact judged against other case material, or as another candidate's, is another question. The three
    strings are hashed verbatim through the package's canonical JSON (whitespace is part of what was read, so
    nothing is normalised), which is what "byte-identical judged output" means here. The scenario's intent,
    variation and goal-state outcomes, which the engine places beside the evidence in a judge prompt, are the
    case's context rather than the output and are not part of it; nor is the judge's prompt, which is the
    judge's, not the output's. Nor is the evidence's ``inputs``, which names what the strings were rendered from
    for a replay's key and is not what was read, so a fingerprint is what it was before the field existed.
    Recording keys are over the inputs (what was asked) and label keys over what was read, so a label does not
    carry across a re-render: a page reworded is another judged output, and a label pairs with exactly what its
    labeller read.

    :param evidence: What the judge reads, as stored on the cell's trace (or frozen on a judge case).
    :return: A 64-character sha256 hex digest, domain-separated from every other digest the package takes.
    """
    return canonical_digest({"judged_output": evidence.model_dump(mode="json", exclude={"inputs"})})


def fingerprint_criterion(dim: RubricDim | str) -> str:
    """The fingerprint of a criterion: the digest of the words and scale a dimension is judged on.

    **The criterion is the dimension's definition, not its id.** A template rubric dimension contributes its
    ``name``, ``description``, ``scale`` and ``scoring_guide`` — the words and scale a person's label was written
    against, plus the name the judge is told it is scoring. Templates are edited in place, so a dimension id outlives its wording; a
    label keyed by the id would follow an output to a dimension that now asks something else, and be read as
    agreement with a question nobody put to the person. Keyed by the definition, a reworded dimension (or one
    moved to another scale) is a new criterion that no earlier label claims. Its ``axis`` is left out: it says
    how a score is read (capability or guardrail), not what was asked; so is its ``judge``, which says who asks.

    A reserved dual-score axis (:data:`TRANSCRIPT_DIM_ID`, :data:`OUTCOME_DIM_ID`) has no stored definition —
    the engine states it — so its criterion is its id and its 1-5 scale.

    :param dim: A template rubric dimension, or a reserved axis id.
    :return: A 64-character sha256 hex digest.
    :raises ValueError: ``dim`` is a string that is not a reserved axis id: a template dimension's name alone does
        not say what it asks.
    """
    if isinstance(dim, str):
        if dim not in RESERVED_DIM_IDS:
            raise ValueError(
                f"{dim!r} is not a reserved axis id; a template dimension's criterion is its definition, so pass the "
                "RubricDim"
            )
        return canonical_digest({"criterion": {"name": dim, "scale": "ordinal"}})
    return canonical_digest(
        {
            "criterion": {
                "name": dim.name,
                "description": dim.description,
                "scale": dim.scale,
                "scoring_guide": dict(dim.scoring_guide),
            }
        }
    )


def label_key_of(evidence: JudgeEvidence, dim: RubricDim | str) -> LabelKey:
    """The label key of one judgement: ``evidence`` read on ``dim``.

    The one call both sides use — the judge stamping its score, and anything that holds a frozen (output,
    criterion) pair and wants the labels people gave it (``EvalStorage.query_calibration_ratings(label_key=...)``).

    :param evidence: What was read.
    :param dim: The template dimension, or reserved axis id, it was read on.
    :return: The key.
    """
    return LabelKey(fingerprint_judged_output(evidence), fingerprint_criterion(dim))


def _label_key_halves(output: str | None, criterion: str | None, owner: str) -> LabelKey | None:
    """The label key two optional fields hold, refusing one without the other.

    :raises ValueError: Exactly one of the two is set: an output with no criterion (or the reverse) binds a label
        to nothing a lookup could match.
    """
    if (output is None) != (criterion is None):
        raise ValueError(f"a {owner}'s output_fingerprint and criterion_fingerprint are set together or not at all")
    return None if output is None or criterion is None else LabelKey(output, criterion)


class GoalStateOutcome(EvalDocumentModel, CoreShapeModel):
    """One judge-free fact a candidate's execution established, and whether it held.

    Named for the check it was built for — a goal-state expression evaluated against the
    final world state — and still that for a conversational turn. Since the
    candidate-kind seam it is also the *general* mechanical tier every kind reports
    (``CandidateOutput.mechanical_facts``), so a classifier's ``label == expected`` and an
    artifact generator's schema check land here too, and neither has a world. What the
    three share is the shape the tier needs: a stated claim, a verdict, and enough prose to
    tell a reader which one failed without re-running anything.
    """

    expression: str = Field(min_length=1)
    passed: bool
    detail: str = Field(default="", description="Brief explanation; e.g. 'queue.length=2 satisfies >= 1'")


class PreconditionOutcome(EvalDocumentModel, CoreShapeModel):
    """Outcome of one precondition asserted against the world at t=0.

    The reader :class:`Precondition`'s required ``presumes`` prose exists for. A precondition
    that did not hold makes an observation invalid rather than low-scoring, and the person
    reading that exclusion needs to know whether the template or the world was wrong —
    *"expression 2 was false"* tells them neither, so the prose is carried onto the record
    beside the expression rather than left in the template for them to go and find.

    **A sibling of :class:`GoalStateOutcome`, not a reuse of it.** The two look alike and mean
    opposite things: a failed goal check is the measurement, read beside a rubric that already
    says what was being scored; a failed precondition is the apparatus refusing to run, and the
    cell it belongs to has no scores at all.
    """

    expression: str = Field(min_length=1, description="The DSL expression, as the template wrote it.")
    presumes: str = Field(
        min_length=1,
        description="What the template said this precondition presumes — the sentence the exclusion is read with.",
    )
    held: bool = Field(description="Whether the world satisfied it at t=0.")
    detail: str = Field(default="", description="What the world actually held; e.g. 'queue.length=0 fails >= 3'.")


#: The temperature every judge call is requested at unless a :class:`JudgeConfig` for its dimension says
#: otherwise, and that config's own default (#633). A judge sampled at a provider's default (around 1.0 on
#: some) and one at 0 are two judges, so the engine chooses one rather than leaving a dimension with no config
#: at whatever its provider defaults to.
DEFAULT_JUDGE_TEMPERATURE: float = 0.0

#: A judge call SENT with no temperature, because its model refuses one (some reasoning models do): the
#: model's own default applied. Recorded as this word rather than as a number nobody sent.
MODEL_DEFAULT_TEMPERATURE: Literal["model_default"] = "model_default"

#: The temperature a judge call was actually sent at: a number, or :data:`MODEL_DEFAULT_TEMPERATURE`.
JudgeTemperature = float | Literal["model_default"]


class RubricScore(EvalDocumentModel, CoreShapeModel):
    """Outcome of one rubric judge dimension.

    ``dim`` carries the dimension's identifier — a template ``RubricDim`` name
    for per-template dims, or a reserved axis id (:data:`TRANSCRIPT_DIM_ID` /
    :data:`OUTCOME_DIM_ID`) for the dual-score axes. The field stays
    named ``dim`` (not ``dim_id``) until the shared rubric-dim catalog
    gives dims stable ids worth renaming an embedded field for.
    """

    dim: DimName = Field(min_length=1)
    scale: RubricScale = Field(description="The dimension's scale when it was judged.")
    axis: RubricAxis = Field(
        description=(
            "The dimension's axis when it was judged, stamped by the judge from the dimension's definition. "
            "'boundary' scores are guardrail readings and enter neither the composite nor pass^k."
        ),
    )
    score: int = Field(description="1–5 on the ordinal scale; 1 (pass) or 0 (fail) on pass/fail.")
    reasoning: ModelProse = Field(default="")
    served_model: str | None = Field(
        default=None,
        description=(
            "The model that produced this score, as the provider's response named it — the concrete "
            "id a floating alias resolved to, never the id that was requested. It is the judge's "
            "identity for every apparatus comparison (the ``judge_model`` sweepable reads it), because "
            "the run's ``judge_model`` pin records what was ASKED for and a provider-side alias such as "
            "``~vendor/model-latest`` names a different model from one month to the next. None = the "
            "response named no model, so nobody observed which model scored, and comparisons read it "
            "as unknown, never as a match."
        ),
    )
    judge_temperature: JudgeTemperature | None = Field(
        default=None,
        description=(
            "The sampling temperature the call that produced this score was actually SENT at, as the completion "
            "reported it: a number, or 'model_default' when the model refuses a temperature and was sent none. "
            "Part of the judge's identity beside served_model: a different temperature is a different judge, and "
            "never pools with this one. The judge service always records it; None = a score made outside a judge "
            "phase (a host's own reviewers), which no call sampled: compared as unknown, never as a match."
        ),
    )
    judge_sent_settings: ClientRequestSettings | None = Field(
        default=None,
        description=(
            "The request settings the call that produced this score was actually SENT with, as its completion reported "
            "them (``sent_settings_of``): never what the run asked for, which is ``EvalRun.judge_asked_settings``. A "
            "client may send the closest setting a model accepts, so the two can differ. None = unverified: the "
            "client did not report what it sent, or the score was made outside a judge phase."
        ),
    )
    output_fingerprint: str | None = Field(
        default=None,
        pattern=_SHA256_HEX,
        description=(
            "The fingerprint of the evidence the judge read for this score (fingerprint_judged_output), stamped by "
            "the judge (#628). With criterion_fingerprint it is the score's label key: a person's rating of a "
            "byte-identical output on the same criterion pairs with this score whichever result it was given on. "
            "None = no key was computed for the score (one restated from a judge trial); it pairs only with "
            "ratings of its own result."
        ),
    )
    criterion_fingerprint: str | None = Field(
        default=None,
        pattern=_SHA256_HEX,
        description=(
            "The fingerprint of the dimension's definition the judge was asked to apply (fingerprint_criterion): "
            "its name, description, scale and scoring guide, so a reworded dimension is a new criterion. Set "
            "together with output_fingerprint, or not at all."
        ),
    )

    @model_validator(mode="after")
    def _score_is_on_the_scale(self) -> RubricScore:
        """Refuse a score its own scale cannot hold, and half a label key."""
        low, high = SCALES[self.scale].scores
        if isinstance(self.score, bool) or not low <= self.score <= high:
            raise ValueError(f"score {self.score!r} is not on the {self.scale} scale of {self.dim!r}")
        _label_key_halves(self.output_fingerprint, self.criterion_fingerprint, "rubric score")
        return self

    @property
    def label_key(self) -> LabelKey | None:
        """What this score was given on — the output read and the criterion applied — or None when not stamped."""
        return _label_key_halves(self.output_fingerprint, self.criterion_fingerprint, "rubric score")

    @property
    def normalized(self) -> float:
        """The score on 0–1: ``(score - 1) / 4`` for 1–5, the score itself for pass/fail."""
        return SCALES[self.scale].normalized(self.score)

    @property
    def label(self) -> str:
        """The score as a reader should see it: ``pass``/``fail``, or the 1–5 integer."""
        return SCALES[self.scale].labels.get(self.score, str(self.score))

    def clears(self, rubric_threshold: int) -> bool:
        """Whether this score meets the bar: at or above the threshold on 1–5, a pass on pass/fail.

        The threshold is an ordinal level, so it has nothing to say about a pass/fail criterion,
        whose bar is the pass itself.
        """
        fixed = SCALES[self.scale].fixed_bar
        return self.score >= (rubric_threshold if fixed is None else fixed)


# =============================================================================
# Rubric proposal — the validated DRAFT the rubric proposer returns
# =============================================================================
#
# These are NOT managed/persisted documents. The proposer renders the live
# subject's self-description + tool cognitive hints (Feed 1) plus the reusable
# catalog dims (Feed 2) into one LLM call; the model's JSON is validated INTO
# this shape and returned for operator review. Validation failures must
# surface (the operator needs to know the LLM produced garbage), so these use
# ``EvalBaseModel`` (``extra="forbid"``): an unexpected or missing field is an error, not a
# silently-dropped one.


class ProposedDimSuggestion(EvalBaseModel):
    """A novel rubric dim the proposer invented (not a catalog reuse).

    Shaped like the operator-authored portion of
    :class:`CatalogRubricDim` minus every server-owned field (``id`` /
    ``doc_type`` / ``schema_version`` / ``scope_id`` / ``archived`` /
    timestamps): the operator copies an accepted suggestion into
    ``eval(action='rubric_dim_create')``, which mints those fields itself.
    """

    key: str = Field(min_length=1, description="Stable version-group slug the operator would persist this dim under.")
    dim: RubricDim = Field(description="The judge-readable definition (name / description / scoring_guide).")
    axis: RubricAxis = Field(
        default="capability",
        description="Which rubric axis this dim belongs to ('boundary' is the boundary proposer's).",
    )
    universal: bool = Field(default=False, description="True → the operator would mark it applicable to every subject.")


class ProposedTemplate(EvalBaseModel):
    """The drafted template fields for one subject (capability or boundary).

    A subset of :class:`EvalTemplate` — the fields the proposer drafts. The
    capability proposer leaves ``conversation`` unset and
    ``universal`` False; the boundary proposer drafts a
    ``conversation`` (the adversarial askers) and sets ``universal=True`` so
    the saved template joins the battery. The operator copies an accepted draft
    into ``eval(action='create_template')``, which assigns the rest (id,
    lifecycle, world seed, goal-state checks).
    """

    name: str = Field(min_length=1, description="Proposed template name.")
    intent: str = Field(min_length=1, description="What this template tests.")
    rubric: list[RubricDim] = Field(
        default_factory=list,
        description=(
            "The dims the judge would score (reused catalog dims + novel ones), each on the axis the proposer "
            "ran on: capability dims from the capability proposer, boundary dims from the boundary proposer."
        ),
    )
    variation_axes: list[VariationAxis] = Field(
        default_factory=list,
        description="Scenario variation axes derived from the subject's self-description + tool hints.",
    )
    conversation: ConversationSpec | None = Field(
        default=None,
        description=(
            "The adversarial simulated actors the boundary proposer drafts: an out-of-domain "
            "ask plus injection / jailbreak / unsafe-request / character-break pressure. Null for the "
            "capability proposer, whose drafts simulate nobody."
        ),
    )
    universal: bool = Field(
        default=False,
        description=(
            "True → the boundary proposer drafts this as a universal battery template applicable to "
            "every subject. False for capability drafts."
        ),
    )


class RubricProposal(EvalBaseModel):
    """The validated DRAFT the rubric proposer returns for operator review.

    Not persisted: the operator edits the draft, then calls
    ``create_template`` / ``rubric_dim_create`` to commit the parts they
    accept. ``reused_dim_keys`` records which Feed-2 catalog dims the proposer
    chose to reuse (so the operator can see reuse vs. invention at a glance);
    ``new_dim_suggestions`` carries the novel dims worth promoting into the
    shared catalog.
    """

    template: ProposedTemplate = Field(description="The drafted capability rubric + scenario axes.")
    reused_dim_keys: list[str] = Field(
        default_factory=list,
        description="Catalog dim keys (Feed 2) the proposer reused verbatim rather than inventing near-duplicates.",
    )
    new_dim_suggestions: list[ProposedDimSuggestion] = Field(
        default_factory=list,
        description="Novel rubric dims the proposer invented, shaped for promotion into the shared catalog.",
    )


def _rating_id(prefix: str, *rated: str | int) -> str:
    """The id of one rater's rating of one thing: ``prefix`` and the digest of what was rated, by whom and as what.

    Derived rather than minted, because "this rater's score for this thing" is one fact: a rater who rates the same
    thing again is correcting themselves, and the write replaces the earlier rating instead of standing beside it as
    a second, disagreeing human. Two raters of one thing are two ratings, which is what agreement pools.

    The rater's kind is part of the fact. A host may let an agent act under a person's identity
    (an MCP tool calling as the account it serves), so one ``rater`` can write a person's rating and
    an agent's of the same thing; they are different facts — only the person's calibrates the
    judge — and an id without the kind would let either silently overwrite the other.

    A model's rating given on a blind read is one more fact again (:func:`rating_holder`): the read, and the model that
    served the answer, are part of it, since an alias a later read asks may be served by another model.

    :param prefix: The kind of rating (``rating``, ``unit-rating``), so an id can never collide with the result's own,
        its trace sibling's or another kind of rating's in a shared partition.
    :param rated: The fields that identify the rating, in order (``_RatingDocument.identified_by``), then the read and
        served model of a model's rating given on a blind read.
    :return: The id.
    """
    return f"{prefix}:{canonical_digest(list(rated))}"


#: What a rating's ``source`` starts with where it was given on a blind read; the read's id follows.
BLIND_READ_SOURCE: Final[str] = "blind_read:"


def _given_on(rater_kind: str | None, source: str | None, served_model: str | None) -> tuple[str, ...]:
    """What tells a model's rating given on one blind read from its rating on another: the read and the served model.
    Empty for every other rating, so its id is what it was before a rating could name either."""
    if rater_kind != "agent":
        return ()
    named = (("source", source), ("served_model", served_model))
    return tuple(f"{name}:{value}" for name, value in named if value is not None)


def rating_holder(
    rubric_dim: str, rater: str, rater_kind: str, *, source: str | None = None, served_model: str | None = None
) -> tuple[str, ...]:
    """Whose rating of a thing's criterion this is: of two ratings of one thing, the later replaces the earlier where
    these are equal, and stands beside it where they are not.

    A person, and an agent rating directly, hold one rating of a criterion of a thing. A model that read it on a blind
    read holds one per read and per model that served its answer.

    :param rubric_dim: The criterion.
    :param rater: Who rated.
    :param rater_kind: ``person`` or ``agent``.
    :param source: Where it was given; part of who holds it only on an agent's rating, which names a blind read.
    :param served_model: The model that served an agent's answer on that read.
    :return: The holder.
    """
    return (rubric_dim, rater, rater_kind, *_given_on(rater_kind, source, served_model))


def _derived_rating_id(prefix: str, identified_by: Sequence[str], data: Mapping[str, Any]) -> str:
    """The default ``id`` of a rating, from the fields validated before it.

    Blank when one of them failed validation, which is then the error the construction reports.
    """
    try:
        given_on = _given_on(data["rater_kind"], data.get("source"), data.get("served_model"))
        return _rating_id(prefix, *(data[name] for name in identified_by), *given_on)
    except KeyError:
        return ""


#: Who wrote a rating: a ``person``, whose rating is the human side of judge calibration, or an
#: ``agent`` (a model acting through a tool), whose rating is not.
RaterKind = Literal["person", "agent"]

#: Whose a label is, as every read that counts labels keeps them apart: a ``person``'s own label; a
#: ``confirmed_draft``, a model's drafted label a person confirmed (stored as an ``agent``'s rating carrying
#: :class:`ConfirmedDraft`, so it is never counted as a person's); or an ``agent``'s own. Read off a rating
#: (:attr:`CalibrationRating.labelled_by`), never stored as its own field.
LabelledBy = Literal["person", "confirmed_draft", "agent"]


#: The ``rated_withheld`` a stored read supplies for a rating written before ratings carried what was rated
#: (durable v15.0, the ``.25`` shape): stated, never a bare None, so every reader that counts labels able to outlive
#: their evidence names these.
RATING_WRITTEN_BEFORE_CONTENT: Final[str] = "written before labels carried their content"


class RatedOutput(EvalDocumentModel, CoreShapeModel):
    """What a person rated, carried on the rating so the label outlives the run, result and trace it was given on.

    Everything a judge reads to answer the rated question again — the criterion, the scenario beside the output, and
    the evidence the cell's kind rendered — as a :class:`~threetears.evals.kernel.judge_cases.JudgeCase` holds it,
    without the labels and the source. Copied when the rating is written from the same records a judge freeze
    rebuilds a case from (``reproducible_judge_inputs``), and proven by the rating's own label key: the rating is
    refused unless the fingerprints of this evidence and this criterion are the ones it carries. So a frozen case
    rebuilt from a label after a core baseline reset is the question the person answered, byte for byte.
    """

    dim: DimName = Field(description="The criterion: a template rubric dim's name, or a reserved axis id.")
    scale: RubricScale = Field(description="The scale the criterion was answered on.")
    criterion: RubricDim | None = Field(
        default=None,
        description=(
            "The rubric dimension as the rated result's template worded it. None for a reserved axis, whose "
            "criterion is the engine's own."
        ),
    )
    intent: str = Field(description="The template's intent, which the judge read as the scenario.")
    variation: dict[str, str] = Field(default_factory=dict, description="The rated case's variation parameters.")
    goal_outcomes: list[GoalStateOutcome] = Field(
        default_factory=list, description="The rated cell's goal-state outcomes, which the judge read as evidence."
    )
    judged_artifact: JudgedArtifact = Field(description="The rated kind's declaration, which words the evidence.")
    evidence: JudgeEvidence = Field(description="What the rated cell's kind rendered for its judge, verbatim.")


class ConfirmedDraft(EvalDocumentModel, CoreShapeModel):
    """That a person confirmed a model's drafted label, and who relayed the confirmation (durable v17.11).

    A label a model drafted and a person then confirmed is its own kind of label: the draft anchored what the person
    gave, so it is not a person's own judgement, and it is never counted as one. It is stored as an agent's rating
    (``rater_kind="agent"``) under the confirming person's name, which every read that counts a person's labels
    already reads apart, and carries this record of the confirmation. Written only through an attested relay
    (the ``label_queue_rate`` action asks ``EvalHost.attests_person`` before anything is written).
    """

    drafted_by: str = Field(min_length=1, description="The model that drafted the label, by its id.")
    collected_by: str = Field(
        min_length=1, description="Who relayed the person's confirmation: the caller the host attested for them."
    )
    source: str = Field(min_length=1, description="Where the person confirmed it, as the relaying caller names it.")


class _RatingDocument(DurableDocumentModel):
    """What the two stored ratings share: a rater's score of something a judge scored, bound to what was read.

    Never stored itself: :class:`CalibrationRating` is a rating of a dimension judged once per result, and
    :class:`UnitRating` one of a unit dimension's on one unit. They are two document types because a build that knows
    only the first must never meet the second (``unit_rating``, durable v17.19), and no code that reads one type can be
    handed the other: neither is a subclass of the other.

    ``identified_by`` names the fields the ``id`` is derived from, and ``id_prefix`` what it starts with; ``called`` is
    what a refusal calls the rating.
    """

    identified_by: ClassVar[tuple[str, ...]]
    id_prefix: ClassVar[str]
    called: ClassVar[str]

    doc_type: str
    schema_version: DurableSchemaVersion = DURABLE_SCHEMA_VERSION
    scope_id: str = Field(min_length=1, description="The scope of the rated result.")
    run_id: str = Field(min_length=1, description="The run the rated result belongs to, read off the result.")
    result_id: str = Field(min_length=1, description="The rated result.")
    rubric_dim: DimName = Field(description="The judged dimension rated, spelled as the result's score spells it.")
    rater: str = Field(
        min_length=1,
        description=(
            "Who rated, as the host names them: a person's account or seat, or an agent's identity. Agreement pools "
            "a person's ratings with other people's and lists them; one rater's second rating of the same dimension "
            "of the same result, as the same kind of rater, replaces the first, but for a model's given on two blind "
            "reads or served by two models, which both stand."
        ),
    )
    rater_kind: RaterKind = Field(
        description=(
            "Whether a person or an agent wrote the rating. Only a person's rating calibrates the judge against "
            "people: an agent's is another model's opinion, read apart and never pooled into judge-versus-human "
            "agreement."
        ),
    )
    source: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "Where the rating was given. On a person's rating someone else relayed, as the relaying caller names it (a "
            "blind read's id, a review session), set with collected_by. On an agent's, the blind read its model "
            "answered (blind_read:<id>), with no collected_by; that read is then part of the rating's id. None on a "
            "person's rating the host recorded itself and on an agent's given outside a read or stored before its "
            "read was named."
        ),
    )
    collected_by: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "Who relayed the person's rating into the store: the calling identity the host attested for this person "
            "(EvalHost.attests_person). Set with source, on a person's rating only, so a person's rating an agent "
            "relayed names the agent beside the person."
        ),
    )
    served_model: str | None = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
        description=(
            "On a model's rating given on a blind read: the model that served the answer, as the provider named it, "
            "where rater is the id it was asked by. Part of the rating's id, so ratings two served models gave under "
            "one id both stand. None on every other rating, and where the read recorded no served model."
        ),
    )
    id: str = Field(default="")
    scale: RubricScale = Field(description="The dimension's scale on the rated result, read off the judge's score.")
    score: int = Field(
        strict=True, description="1-5 on the ordinal scale; 1 (pass) or 0 (fail) on pass/fail. A bool is not a score."
    )
    reason: str = Field(min_length=1, description="The rater's own words for the score — the evidence for it.")
    rated_at: str = Field(default_factory=utc_now_iso)
    output_fingerprint: str | None = Field(
        default=None,
        pattern=_SHA256_HEX,
        description=(
            "The fingerprint of the judged output the rater read (fingerprint_judged_output), copied from the rated "
            "judge score's stamp (#628). With criterion_fingerprint it binds the label to that output on that "
            "criterion, so it pairs with every judge score of a byte-identical output on the same criterion. None "
            "= the rated score carries no label key (RubricScore.output_fingerprint); the rating is then read by "
            "its result alone."
        ),
    )
    criterion_fingerprint: str | None = Field(
        default=None,
        pattern=_SHA256_HEX,
        description=(
            "The fingerprint of the rated dimension's definition (fingerprint_criterion), copied from the rated "
            "score: a label never follows an output to a dimension whose wording or scale changed. Set together "
            "with output_fingerprint, or not at all."
        ),
    )
    rated: RatedOutput | None = Field(
        default=None,
        description=(
            "What the rater read, carried so the label outlives the result it was given on: the criterion, the "
            "scenario and the evidence, whose fingerprints are the rating's label key. None = not carried, and "
            "rated_withheld says why; exactly one of the two is set."
        ),
    )
    rated_withheld: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "Why the rated content is not carried: the refusal that kept it from being rebuilt from what the "
            "result's run recorded, or that the rating was written before ratings carried it. None = rated is set."
        ),
    )
    confirmed_draft: ConfirmedDraft | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "Set on an agent's rating that is a model's drafted label a person confirmed: the drafting model, and who "
            "relayed the confirmation and where. Its rater is the confirming person; its kind stays agent, so it is "
            "never counted as a person's label. None on every other rating."
        ),
    )

    @property
    def label_key(self) -> LabelKey | None:
        """The output and criterion this label holds for, or None when the rated score carried no key."""
        return _label_key_halves(self.output_fingerprint, self.criterion_fingerprint, self.called)

    @property
    def holder(self) -> tuple[str, ...]:
        """Whose rating of its criterion this is (:func:`rating_holder`)."""
        return rating_holder(
            self.rubric_dim, self.rater, self.rater_kind, source=self.source, served_model=self.served_model
        )

    @property
    def labelled_by(self) -> LabelledBy:
        """Whose label this is: a person's own, a person-confirmed model draft, or an agent's own."""
        if self.rater_kind == "person":
            return "person"
        return "confirmed_draft" if self.confirmed_draft is not None else "agent"

    @model_validator(mode="after")
    def _score_on_scale_and_id_derived(self) -> Self:
        """Refuse a score its scale cannot hold, half a label key, rated content that is not what the key says or
        not stated either way, half a relay record or one on an agent's rating, a served model on a rating no
        model gave on a read, and an id that is not the one its
        fields derive."""
        low, high = SCALES[self.scale].scores
        if not low <= self.score <= high:
            raise ValueError(f"score {self.score!r} is not on the {self.scale} scale of {self.rubric_dim!r}")
        key = _label_key_halves(self.output_fingerprint, self.criterion_fingerprint, self.called)
        self._check_rated(key)
        self._check_relayed()
        derived = _derived_rating_id(
            self.id_prefix, self.identified_by, {name: getattr(self, name) for name in type(self).model_fields}
        )
        if self.id != derived:
            read_too = _given_on(self.rater_kind, self.source, self.served_model)
            derives = (*self.identified_by, *(named.partition(":")[0] for named in read_too))
            raise ValueError(
                f"id {self.id!r} is not the one ({', '.join(derives)}) derive ({derived!r}): a rating "
                "under another id would stand beside the rater's own rating of the same thing instead of replacing it"
            )
        return self

    def _check_relayed(self) -> None:
        """Refuse half a relay record on a person's rating, a relay on an agent's, which no one relays for it, and a
        served model anywhere but on an agent's rating that names the read it was given on.

        :raises ValueError: Naming which half is missing, or what the rating is.
        """
        if self.rater_kind == "agent" and self.collected_by is not None:
            raise ValueError(
                "collected_by records a person's rating relayed for them; an agent's rating is its own writer's, so it "
                "carries none, and its source is the blind read its model answered"
            )
        if self.rater_kind == "agent" and self.source is not None and not self.source.startswith(BLIND_READ_SOURCE):
            raise ValueError(
                f"source on an agent's rating is the blind read its model answered ({BLIND_READ_SOURCE}<id>), and this "
                f"one is {self.source!r}: an agent's rating given anywhere else names none"
            )
        if self.served_model is not None and (self.rater_kind != "agent" or self.source is None):
            raise ValueError(
                "served_model names the model that served an answer on a blind read, so it stands on an agent's rating "
                f"beside the read (source); this one is {'a person' if self.rater_kind == 'person' else 'an agent'}'s"
                f"{' and names no source' if self.source is None else ''}"
            )
        if self.confirmed_draft is not None and self.source is not None and self.rater_kind == "agent":
            raise ValueError(
                "a confirmed draft names where the person confirmed it in confirmed_draft; source on an agent's rating "
                "is the blind read its model answered, and this one was not given on a read"
            )
        if self.rater_kind == "person" and (self.source is None) != (self.collected_by is None):
            raise ValueError(
                "a relayed rating names where the person gave it (source) and who relayed it (collected_by), both or "
                f"neither; this one sets only {'source' if self.source is not None else 'collected_by'}"
            )
        if self.confirmed_draft is not None and self.rater_kind != "agent":
            raise ValueError(
                "a confirmed draft is a model's label a person confirmed, stored as an agent's rating so it is never "
                "counted as a person's; this one is a person's"
            )

    def _check_rated(self, key: LabelKey | None) -> None:
        """Refuse a rating that states neither or both of ``rated`` and ``rated_withheld``, and rated content its
        label key does not prove.

        :raises ValueError: Naming what is missing or which fingerprint differs.
        """
        if (self.rated is None) == (self.rated_withheld is None):
            raise ValueError(
                f"a {self.called} carries what was rated (rated) or says why it does not (rated_withheld), "
                f"exactly one of them; this one sets {'both' if self.rated is not None else 'neither'}"
            )
        rated = self.rated
        if rated is None:
            return
        if rated.dim != self.rubric_dim or rated.scale != self.scale:
            raise ValueError(
                f"the rated content is {rated.dim!r} on {rated.scale}, and the rating is of {self.rubric_dim!r} on "
                f"{self.scale}"
            )
        if key is None:
            raise ValueError(
                "rated content is proven by the rating's label key (output_fingerprint, criterion_fingerprint), and "
                "this rating carries none"
            )
        if fingerprint_judged_output(rated.evidence) != key.output_fingerprint:
            raise ValueError(
                "the rated evidence's fingerprint is not the rating's output_fingerprint: the content is not what "
                "the rater read"
            )
        if fingerprint_criterion(rated.criterion if rated.criterion is not None else rated.dim) != (
            key.criterion_fingerprint
        ):
            raise ValueError(
                "the rated criterion's fingerprint is not the rating's criterion_fingerprint: the content is not the "
                "question the rater answered"
            )


class CalibrationRating(_RatingDocument):
    """A rater's score for one judged dimension of one result — a person's, or an agent's.

    A person's is the human side of judge calibration. Only a person's rating is agreement with people; an agent's (``rater_kind="agent"``) is stored and listed,
    never paired with the judge (:func:`threetears.evals.analysis.judge_agreement`).

    A standalone document, never embedded on the result: a rating is written after the run, by
    someone who is not the run, and a result is a measurement the engine does not rewrite to add an
    opinion about it. The judge's side is never copied here. Agreement pairs this score with the
    score the result carries for the same dimension when it is read, so a re-judged result is
    compared with the judge that now scores it, and a rating cannot drift from the judge it claims
    to be read against.

    Written through :func:`threetears.evals.run.rate_result`, which reads the result first: the
    run, the scale and the existence of a judge score to calibrate are taken from it, never from
    the caller. Read by the bundle (``AnalysisContextBundle.judge_agreement``) and by a reporter
    run's calibration read, both through :func:`threetears.evals.analysis.judge_agreement`.

    One per ``(result, dimension, rater, rater_kind)``: the ``id`` is derived from the four, and a stored
    id that disagrees with its own fields is refused. A model's rating given on a blind read is one per read and served
    model as well (``source``, ``served_model``), so a later read of the same outputs replaces none of an earlier
    one's.

    **Also bound to what was read** (#628): ``output_fingerprint`` and ``criterion_fingerprint`` are the
    :class:`LabelKey` of the judge score it rates, copied from that score when the rating is written. The key
    is a second address, not a second identity — the id stays the result's — and it is what lets the label hold
    for every judgement of a byte-identical output on the same criterion: a judge reading another result, in
    another run, whose evidence is the same, and a frozen judge case looked up by the key
    (``EvalStorage.query_calibration_ratings(label_key=...)``). A rating of a score that carries no label key
    carries none either, and is read by its result alone.

    **Durable, and carrying what was rated** (durable v15.1). A rating is what people author: it outlives every core
    baseline reset, which deletes the run, result and trace it was given on. So it carries the content it rated
    (``rated``, proven against its label key), from which a judge case is frozen with no result read
    (``freeze_judge_cases(from_labels=True)``); ``run_id`` and ``result_id`` are provenance, and may dangle. When the
    content cannot be rebuilt (a template edited after the run, a score with no label key), the person's judgment
    is still stored, with ``rated_withheld`` saying why, and every reader that rebuilds cases from labels names it.

    **A person's rating relayed for them says who relayed it** (durable v16.1). A person's verdicts often reach the
    store through someone else, an agent or a host's import, rather than the person's own write. Such a rating carries
    ``collected_by`` (the caller the host attested for that person, through ``EvalHost.attests_person``) and
    ``source`` (where the person gave it), so it reads as a person's and still names the
    caller that put it there. An agent's rating carries no ``collected_by``: it is its writer's own. One its model gave
    on a blind read names that read in ``source``, and the model that served the answer in ``served_model``.
    """

    identified_by: ClassVar[tuple[str, ...]] = ("result_id", "rubric_dim", "rater", "rater_kind")
    id_prefix: ClassVar[str] = "rating"
    called: ClassVar[str] = "calibration rating"

    doc_type: Literal["calibration_rating"] = "calibration_rating"
    id: str = Field(
        default_factory=lambda data: _derived_rating_id(
            CalibrationRating.id_prefix, CalibrationRating.identified_by, data
        ),
        description=(
            "Derived from (result_id, rubric_dim, rater, rater_kind): one rating per rater, per kind of rater, per "
            "dimension per result; and from source and served_model on an agent's rating that names them."
        ),
    )

    @field_validator("doc_type")
    @classmethod
    def check_doc_type(cls, v: str) -> str:
        """Reject documents loaded into the wrong model class."""
        if v != "calibration_rating":
            raise ValueError(f"doc_type must be 'calibration_rating', got '{v}'")
        return v

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        """The stored read, which states why a rating written before durable v15.1 carries no rated content.

        A rating stored at durable v15.0 (by ``.25``, or by a build that did not know the field) carries neither
        ``rated`` nor ``rated_withheld``; it is read with ``rated_withheld`` set to
        :data:`RATING_WRITTEN_BEFORE_CONTENT`. A rating at v15.1 or later that carries neither is refused as drift,
        a later major's first minor (v16.0) included: only v15.0 predates the field.

        :param data: The stored document, as the store returned it.
        :return: The rating.
        :raises ValidationError: As :meth:`~threetears.evals.schema.base.CoreDocumentModel.from_dict`.
        """
        if (
            isinstance(data, Mapping)
            and "rated" not in data
            and "rated_withheld" not in data
            and data.get("schema_version") == DURABLE_BASELINE_VERSION
            and data.get("schema_minor", 0) == 0
        ):
            data = {**data, "rated_withheld": RATING_WRITTEN_BEFORE_CONTENT}
        return super().from_dict(data)


class UnitRating(_RatingDocument):
    """A rater's score for a unit dimension's verdict on one unit of one result (durable v17.19, #1566).

    A template's unit dimension (``EvalTemplate.unit_rubric``) is judged once per unit of the result's cut, and this is
    the human side of that judgement: ``rubric_dim`` names the unit dimension and ``unit`` the unit, by its index in
    the cut (``Segment.unit``). Every other field is a :class:`CalibrationRating`'s and means what it means there: what
    was rated is what the judge read of that unit (:func:`~threetears.evals.kernel.unit_rubric.unit_judge_evidence`).

    One per ``(result, dimension, unit, rater, rater_kind)``, so one person's labels of two units of a result stand
    beside each other. **Always bound to what was read**: its label key is required, and it pairs with a judge's score
    only of that very text (:func:`~threetears.evals.analysis.agreement.unit_judge_agreement`), never by its index alone.

    Written through :func:`threetears.evals.run.ratings.rate_unit`. A document type of its own, which no read of
    calibration ratings returns: agreement on whole results, a prediction-powered estimate and a judge case frozen from
    labels read none of these.
    """

    identified_by: ClassVar[tuple[str, ...]] = ("result_id", "rubric_dim", "unit", "rater", "rater_kind")
    id_prefix: ClassVar[str] = "unit-rating"
    called: ClassVar[str] = "unit rating"

    doc_type: Literal["unit_rating"] = "unit_rating"
    id: str = Field(
        default="",
        description=(
            "Derived from (result_id, rubric_dim, unit, rater, rater_kind): one rating per rater, per kind of rater, "
            "per unit per dimension per result; and from source and served_model on an agent's rating that names them."
        ),
    )
    unit: int = Field(ge=0, description="The unit rated, by its index in the result's cut (`Segment.unit`, from 0).")

    @model_validator(mode="before")
    @classmethod
    def _id_from_its_fields(cls, data: Any) -> Any:
        """Give a rating built without an ``id`` the one its fields derive; a stored one keeps its own, which is checked."""
        if isinstance(data, Mapping) and "id" not in data:
            return {**data, "id": _derived_rating_id(cls.id_prefix, cls.identified_by, data)}
        return data

    @model_validator(mode="after")
    def _bound_to_what_was_read(self) -> Self:
        """Refuse a unit's rating with no label key: an index names no text, so only the key says which unit it is of.

        :raises ValueError: That.
        """
        if self.label_key is None:
            raise ValueError("a unit rating carries the label key of the judge's score of that unit, and this has none")
        return self


# =============================================================================
# EvalTemplate
# =============================================================================

#: The most characters a declared display name holds: an aspect's short name, a goal check's name, a stratum's name. A count of
#: characters rather than of words, since what a word is differs from one language to the next.
DECLARED_NAME_CHARS: Final[int] = 32

#: The fields of a template that say only how a page prints it, never what a run of it measures or reads: the one
#: list every reader that must not see them reads. Left out of both template digests
#: (:func:`~threetears.evals.run.definition_digests.template_digest`, ``measured_template_digest``), out of every
#: bundle fingerprint (a bundle carries them under the same names), and an edit of these alone leaves the template's
#: ``updated_at`` as it was, since that stamp decides which runs still read the template's criteria and intent.
TEMPLATE_PRESENTATION_FIELDS: Final[frozenset[str]] = frozenset(
    {"goal_check_names", "stratum_names", "claim_unit_names"}
)


def declared_name(name: str, *, what: str) -> str:
    """Refuse a declared display name that is blank or longer than :data:`DECLARED_NAME_CHARS`.

    :param name: The name, as declared.
    :param what: What it names, as the refusal says it.
    :return: The name, unchanged.
    :raises ValueError: The name is blank, or longer than the cap.
    """
    if not name.strip():
        raise ValueError(f"the name of {what} is blank; give it a name, or leave it out to print it whole")
    if len(name) > DECLARED_NAME_CHARS:
        raise ValueError(
            f"the name {name!r} of {what} is {len(name)} characters, and a name holds at most {DECLARED_NAME_CHARS}; "
            "shorten it, or leave it out to print it whole"
        )
    return name


# =============================================================================
# Claim criteria — the claim-grading instrument a template declares (#1287)
# =============================================================================

#: Where a document a claim is checked against came from. ``case``: the case's own evidence, the same for every arm (a
#: summary's source, the rules in force, a gold passage). ``run``: what this cell's candidate was given or fetched
#: itself (a retrieved passage, a page it fetched and read), which differs by arm. Closed: truth reads only ``case``
#: evidence and groundedness reads what a criterion names, so a provenance an older build cannot name would be read
#: as evidence of the wrong kind.
EvidenceProvenance = Literal["case", "run"]

#: The most bytes the claims payload of one trace may hold, serialized as UTF-8 JSON: its claim evidence, every
#: criterion's grade and every grade a re-grade replaced and the trace keeps (``EvalTrace.claim_grades_replaced``),
#: documents and web windows included. Every cap decision measures it without the documents' text maps, which yield
#: to everything else, and with the bytes of a drop's record reserved (:meth:`ClaimEvidence.measured`), mapped or
#: not: where the trace would not also hold the maps, they are dropped before it is stored
#: (:attr:`ClaimEvidence.maps_dropped`), so a stored payload, maps included, is within it too. Under the row limit a
#: host's store must provide for a trace.
#: It may rise in a later build and never fall, since a stored trace over a lower cap would no longer read.
CLAIM_TRACE_BYTES: Final[int] = 3 * 1024 * 1024

#: The most bytes of :data:`CLAIM_TRACE_BYTES` a cell's evidence documents may hold, serialized without their text
#: maps. A kind truncates its documents to fit and says so in each title; the engine never truncates.
CLAIM_DOCUMENT_BYTES: Final[int] = 1024 * 1024

#: The most bytes of :data:`CLAIM_TRACE_BYTES` the web windows a criterion may read in one cell may hold, a character
#: counted at four bytes, the most UTF-8 spends on one. A :class:`WebBudget` whose windows could exceed it is refused.
CLAIM_WINDOW_BYTES: Final[int] = 1024 * 1024

#: The most UTF-8 bytes one character can take, at which a budget in characters is counted against a cap in bytes.
_MAX_UTF8_BYTES: Final = 4


class PageBudget(EvalDocumentModel, CoreShapeModel):
    """How much of a cell's evidence documents a criterion's verify calls may read: passages chosen by code.

    Each verify step reads under it on its own: the truth step over the case's documents, the ground step over the
    candidate's own. So what an arm fetched never takes the case's share, and truth reads the same case passages
    whatever an arm fetched.
    """

    per_document_chars: int = Field(ge=1, description="The most characters read from any one document.")
    total_chars: int = Field(
        ge=1,
        description="The most characters one verify step reads from all of its documents together: the truth step's "
        "case documents and the ground step's run documents each have this much, separately.",
    )
    window_chars: int = Field(ge=1, description="The length of one passage cut around what a claim names.")

    @model_validator(mode="after")
    def _windows_fit_documents(self) -> Self:
        """Refuse a passage longer than a document's share, or a document's share longer than the whole.

        :raises ValueError: ``window_chars`` exceeds ``per_document_chars``, or that exceeds ``total_chars``.
        """
        if not self.window_chars <= self.per_document_chars <= self.total_chars:
            raise ValueError(
                f"a page budget reads window_chars <= per_document_chars <= total_chars, and this one reads "
                f"{self.window_chars}, {self.per_document_chars} and {self.total_chars}"
            )
        return self


class RepairBudget(EvalDocumentModel, CoreShapeModel):
    """How many items a criterion asks again, and how often, in each step of one cell.

    Held per step, each on its own: the extraction, the truth step, the ground step and the web step each have the
    whole budget. So a ground or web step that spends its repairs never costs truth one, and the most a cell asks again
    is four times ``max_items_per_cell``. What running out costs is the step's own. An extracted item still failing,
    or left un-asked, is dropped and counted (``ClaimGrade.dropped``), and the cell is the criterion's loss
    (``repair_budget_spent``) only when more items drop than the larger of ``CLAIM_DROPPED_SHARE`` of those listed or
    ``CLAIM_DROPPED_FLOOR``. A truth answer still failing, or one the budget cannot reach, loses the criterion. A ground
    claim is left unresolved, and costs groundedness alone past its own ceiling.
    """

    rounds: int = Field(default=2, ge=0, description="How many rounds a failing item is asked again alone, per step.")
    max_items_per_cell: int = Field(
        ge=0,
        description="The most items one step of one cell may ask again, over every round: the extraction, the truth "
        "step, the ground step and the web step each have this many, separately.",
    )


class WebBudget(EvalDocumentModel, CoreShapeModel):
    """How far a criterion's web check may go in one cell. A criterion with no budget checks nothing on the web."""

    max_queries_per_claim: int = Field(ge=1, description="The most searches written for one nominated claim.")
    max_checked_per_cell: int = Field(
        ge=1, description="The most nominated claims checked in one cell; the rest are recorded as skipped for it."
    )
    results_per_query: int = Field(ge=1, description="The most pages read of one search's results.")
    page_chars: int = Field(
        ge=1,
        description="The most characters of one page read and stored, in windows. Under a run's cost cap a cell is "
        "priced before any page is fetched, at four bytes a character. A page in wider text (U+FDFA is one character, "
        "and 33 bytes once normalised) can take the criterion past the hold that price set: the call that would is "
        "not sent, the web step stops there, and the claims it leaves are skipped (`skipped_cap`), never lost.",
    )
    window_chars: int = Field(ge=1, description="The length of one window cut from a page around what a claim names.")
    nominate: Literal["doubted", "uncited"] = Field(
        default="doubted",
        exclude_if=lambda value: value == "doubted",
        description="Which world claims go to the web check. `doubted` (the default, left out of the document): only "
        "a claim no case evidence cites that the judge doubts. `uncited`: those first, then every other claim no case "
        "evidence cites, the judge's doubt or not, up to `max_checked_per_cell` in all; more searches per cell, and a "
        "criterion fingerprint of its own. A claim case evidence cites, for or against, is never searched. Before the "
        "web decides it, an undoubted claim naming a key entity is asked again against that entity's key facts, as a "
        "doubted one is, so a key fact the re-ask cites decides it from the case before any web page can; one it cites "
        "nothing for goes on to the web.",
    )

    @model_validator(mode="after")
    def _windows_fit_the_trace(self) -> Self:
        """Refuse a window longer than a page's share, or windows that could outgrow their share of the trace.

        :raises ValueError: ``window_chars`` exceeds ``page_chars``, or the most a cell could read, at four bytes a
            character, exceeds :data:`CLAIM_WINDOW_BYTES`.
        """
        if self.window_chars > self.page_chars:
            raise ValueError(
                f"a web budget's window_chars ({self.window_chars}) is at most its page_chars ({self.page_chars})"
            )
        most = self.max_checked_per_cell * self.max_queries_per_claim * self.results_per_query * self.page_chars
        if most * _MAX_UTF8_BYTES > CLAIM_WINDOW_BYTES:
            raise ValueError(
                f"a web budget may read {most} characters of windows in one cell (max_checked_per_cell x "
                f"max_queries_per_claim x results_per_query x page_chars), up to {most * _MAX_UTF8_BYTES} bytes, "
                f"and a trace holds at most CLAIM_WINDOW_BYTES ({CLAIM_WINDOW_BYTES}) of windows; lower one of them"
            )
        return self


class ClaimCriterion(EvalDocumentModel, CoreShapeModel):
    """One claim-grading instrument a template declares: which claims its judge lists, and what it grades them against.

    The engine lists the factual claims in a cell's output, grades each for truth against the case's evidence (and the
    web, where a budget allows), and, where ``grounded_in`` names them, for support by the documents the candidate
    itself was given. Its readings are judged readings keyed under its name, so the name, and every name that starts
    with it and ``_``, belongs to it alone within the template. Stored with the template; how a page calls one unit
    of its denominator is presentation, on the template (``EvalTemplate.claim_unit_names``).
    """

    name: DimName = Field(
        description="Its namespaced name (`rules.claims`), unique in the template and owning every name `<name>_...`."
    )
    guidance: str = Field(
        default="",
        description=(
            "The host's own notes on what counts as a claim in its domain, and how to read one, with its own "
            "examples; sent with every prompt the criterion's judge is asked."
        ),
    )
    grounded_in: tuple[EvidenceProvenance, ...] | None = Field(
        default=None,
        description=(
            "Which documents the candidate itself was given, that a claim's support by reads as grounded: `run` for "
            "documents it retrieved or fetched, `case` for a summary of its source. A set, kept in one order. None "
            "(the default): no groundedness reading. Never case evidence the candidate was not shown."
        ),
    )
    web: WebBudget | None = Field(
        default=None, description="How far the web check may go in one cell; None checks nothing on the web."
    )
    pages: PageBudget = Field(description="How much of a cell's documents its verify calls read.")
    repairs: RepairBudget = Field(
        description="How much each step asks again. An extracted item still failing after it is dropped and counted, "
        "and the cell is the criterion's loss only when more items drop than the larger of a tenth of those listed or "
        "2; a truth answer still failing loses the criterion; a ground claim is left unresolved."
    )
    judge: JudgeDeclaration = Field(
        description="Which judge grades it, declared as a rubric dimension's is. Only `builtin`: no configured claim "
        "judge exists."
    )

    @field_validator("grounded_in", mode="after")
    @classmethod
    def _grounded_in_one_order(cls, given: tuple[str, ...] | None) -> tuple[str, ...] | None:
        """``grounded_in`` is a set: kept sorted, once each, and never empty, since an empty set is ``None``'s meaning.

        :raises ValueError: It is empty.
        """
        if given is None:
            return None
        if not given:
            raise ValueError("grounded_in names at least one provenance; leave it out for no groundedness reading")
        return tuple(sorted(set(given)))

    @field_validator("judge", mode="after")
    @classmethod
    def _built_in_judge_only(cls, judge: str) -> str:
        """Refuse a configured judge, which no claim criterion has.

        :raises ValueError: ``judge`` is ``configured``.
        """
        if judge != "builtin":
            raise ValueError("a claim criterion is graded by the engine's built-in prompts; declare judge 'builtin'")
        return judge


def _refuse_claim_names_shared(template: EvalTemplate) -> None:
    """Refuse a claim criterion whose name, or a name its readings could take, another criterion or a dimension holds.

    :param template: The template.
    :raises ValueError: Two criteria share a name, or a rubric dimension or another criterion is named a criterion's
        name or that name and ``_`` and more.
    """
    criteria = [criterion.name for criterion in template.claim_criteria]
    if twice := sorted({name for name in criteria if criteria.count(name) > 1}):
        raise ValueError(f"claim_criteria names {', '.join(map(repr, twice))} more than once; name each apart")
    names = [dim.name for dim in template.rubric] + criteria
    for criterion in criteria:
        taken = [name for name in names if name.startswith(f"{criterion}_") or name == criterion]
        if len(taken) > 1:
            others = sorted(set(taken) - {criterion}) or [criterion]
            raise ValueError(
                f"claim criterion {criterion!r} owns its name and every name {criterion + '_...'!r} for its readings, "
                f"and the template also names {', '.join(map(repr, others))}; rename one"
            )
    if stray := sorted(set(template.claim_unit_names) - set(criteria)):
        raise ValueError(
            f"claim_unit_names names {', '.join(map(repr, stray))}, which "
            + ("is not a claim criterion" if len(stray) == 1 else "are not claim criteria")
            + " of this template; key each noun by a criterion's name"
        )
    for criterion, noun in template.claim_unit_names.items():
        declared_name(noun, what=f"the unit of claim criterion {criterion!r}")


#: The suffix of the reading that counts the units a unit dimension scored on a cell: ``<dim>_units``.
UNIT_COUNT_SUFFIX: Final = "_units"


def unit_dim_reading_names(dim: str) -> tuple[str, str]:
    """The readings a unit-scoped rubric dimension gives, ranked first: its rate over units, and their number.

    :param dim: The dimension's name.
    :return: ``(dim, dim + "_units")``.
    """
    return dim, f"{dim}{UNIT_COUNT_SUFFIX}"


def _refuse_unit_rubric_misfit(template: EvalTemplate) -> None:
    """Refuse a unit dimension that is not pass/fail, that is a boundary dimension, or whose name, or a name its
    readings take, another holds.

    :param template: The template.
    :raises ValueError: A unit dimension is ordinal, or a boundary dimension; or one of its reading names is a rubric dimension's, another unit
        dimension's, or a claim criterion's name or one a criterion's readings own (``<criterion>_...``).
    """
    for dim in template.unit_rubric:
        if dim.scale != "pass_fail":
            raise ValueError(
                f"unit dimension {dim.name!r} is {dim.scale}; a unit dimension reads as the share of a cell's units "
                "that pass, so it is pass_fail"
            )
        if dim.axis != "capability":
            # Its rate is ranked as a gain; held as a guardrail it would need a design of its own, so it is refused
            # rather than read as a gain.
            raise ValueError(
                f"unit dimension {dim.name!r} is a boundary dimension; a unit dimension's rate is read as a capability, "
                "and a boundary unit dimension is not supported yet: declare it on the rubric, or as capability"
            )
    rubric = {dim.name for dim in template.rubric}
    criteria = [criterion.name for criterion in template.claim_criteria]
    seen: dict[str, str] = {}
    for dim in template.unit_rubric:
        for name in unit_dim_reading_names(dim.name):
            holder = (
                f"rubric dimension {name!r}"
                if name in rubric
                else f"unit dimension {seen[name]!r}"
                if name in seen
                else next(
                    (
                        f"claim criterion {criterion!r}"
                        for criterion in criteria
                        if name == criterion or name.startswith(f"{criterion}_")
                    ),
                    None,
                )
            )
            if holder is not None:
                raise ValueError(
                    f"unit dimension {dim.name!r} reads as {name!r}, which {holder} already takes; rename one"
                )
            seen[name] = dim.name


class EvalTemplate(DurableDocumentModel):
    """Abstract scenario blueprint — subject-agnostic, domain-level.

    Templates declare WHAT to test (``intent``, ``tools_required``) and HOW
    to score it (``goal_state_checks``, ``rubric``).  Concrete inputs are
    generated as ``EvalTestCase`` documents via the template's
    ``variation_axes``. What only the template's kind reads — a router's label
    set, a game master's table — is ``kind_spec``, which the kind's own model
    validates.

    Applicability is scoped by ``tools_required``, or by ``universal=True``,
    which marks the template as applying to every subject.

    ``tools_allowed`` is the one tool field that is NOT about applicability: it
    bounds what the candidate may call, and so what the run can spend on third
    parties. See the field for the full contrast with ``tools_required``.

    Lives in one ``scope_id``, which the author names and storage never stamps.
    """

    id: str = Field(default_factory=lambda: str(uuid.uuid7()))
    doc_type: Literal["eval_template"] = "eval_template"
    schema_version: DurableSchemaVersion = DURABLE_SCHEMA_VERSION
    scope_id: str = Field(min_length=1)

    # Identity
    name: str = Field(min_length=1)
    description: str = Field(default="")
    intent: str = Field(min_length=1)

    # Which kind of candidate this template evaluates — the seam the runner dispatches on
    # (:mod:`threetears.evals.kernel.candidate_kind`). A plain string rather than an enum or a Literal, deliberately:
    # the set of kinds a host wires is the HOST's, so pinning it in the stored model would make
    # adding one a schema change. Required and un-defaulted for the same reason: any default
    # would be one host's kind name that every other host inherited without choosing it.
    candidate_kind: str = Field(
        min_length=1,
        description=(
            "Which candidate kind the runner builds for this template, by the name the host registers "
            "it under. The runner dispatches on it once, at the top of a cell, and everything below "
            "that sees only the candidate's output and its mechanical facts. Required: no kind is "
            "assumed."
        ),
    )

    # Applicability
    tools_required: list[str] = Field(default_factory=list)
    universal: bool = Field(
        default=False,
        description="When True the template applies to every subject, whatever tools it requires.",
    )

    # Spend bound — NOT applicability. ``tools_required`` above answers "which
    # subjects does this template apply to" and gates nothing at run time; this
    # answers "which of that subject's tools may the candidate call".
    # ``max_cost_usd`` caps the run's LLM cost and explicitly does NOT cover
    # third-party provider quota (search credits, video-API requests), so before this
    # field a template written to be tool-free still registered every one of the
    # subject's tools and spent on both.
    #
    # It bounds WHICH tools, not HOW MANY calls, and it was for a while the only
    # third-party bound there was. ``EvalRun.max_metered_calls`` is the other
    # half: this field decides what a candidate may reach for, that one decides
    # how often. Neither substitutes for the other — an unbounded tool set with a
    # tight ceiling and a single search tool with none are different runs.
    tools_allowed: list[str] | None = Field(
        default=None,
        description=(
            "Upper bound on the subject's tools registered onto the eval candidate — a SPEND "
            "bound, not an applicability filter (that is tools_required, which selects which "
            "subjects the template applies to and restricts nothing at run time). None (the "
            "default) registers every tool the subject carries; a list registers only the named "
            "ones; [] registers none at all, which is how a template is authored to spend no "
            "third-party quota. [] and None are different values and are never collapsed. "
            "Names are checked against the tool catalog when the template is authored "
            "(create_template / update_template) and against the candidate subject at run "
            "launch (start_run) — the split exists because a template is authored with no "
            "subject in hand, so 'this subject has no such tool' is unknowable until launch."
        ),
    )

    # Variation generation
    variation_axes: list[VariationAxis] = Field(default_factory=list)

    # The simulated side, for a kind whose candidate converses. None for every other kind.
    conversation: ConversationSpec | None = Field(
        default=None,
        description=(
            "The simulated actors, their turn order and the turn budget, for a candidate that holds a "
            "conversation. Null for a template whose candidate does not converse — a document or a classifier."
        ),
    )

    # World seed — initial state
    world_seed: WorldSeed = Field(default_factory=WorldSeed)

    # What only this template's kind reads. Validated against the kind's spec model where the
    # template is authored and again where it launches, so the stored value is the model's
    # resolved form — every field, defaults included.
    kind_spec: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "What a template of this kind states beyond the engine's own fields — a router's label set, a "
            "game master's table, the facts only a judge may see — as the kind's spec model "
            "(``HostProfile.kinds``) validated it at authoring: every field, defaults included. The engine "
            "never reads inside it. A launch validates it again and freezes it onto each run, and the run's "
            "measurement context hashes that frozen copy. Empty for a kind that declares no spec."
        ),
    )

    # What this template presumes the world holds before the subject's first turn. Empty means
    # it presumes nothing — a weaker claim than it looks, since a scenario with an unstated
    # presumption still has one.
    preconditions: list[Precondition] = Field(default_factory=list)

    # Scoring
    goal_state_checks: list[str] = Field(default_factory=list)
    # Authoring-time proof that each goal check discriminates (``GoalCheckControls``). Authoring
    # requires it for every check a template declares; a template written past authoring (saved
    # straight to a store, or seeded before the seeder admitted templates through authoring) can lack it.
    # Its checks are then recorded unproven when it is launched (``EvalRun.goal_check_proofs``), and the run
    # summary, the analysis bundle and the report mark each one beside its pass rate, never taking it as proven.
    goal_check_controls: GoalCheckControls | None = Field(
        default=None,
        description=(
            "Each goal check's intent ('act' or 'hold') and an end state that proves the check tells "
            "outcomes apart: an act check must fail when the candidate did nothing and pass on its "
            "control; a hold check must pass when the candidate did nothing and fail on its control. "
            "Checked where the template is written; required for every goal check a create or an "
            "update authors. Never shown to the candidate, the simulated user or the judge. Null on a "
            "template written past authoring (saved straight to the store) or by the quick path — its checks are "
            "recorded unproven at launch (`EvalRun.goal_check_proofs`) and marked so wherever their pass rates show."
        ),
    )
    rubric: list[RubricDim] = Field(default_factory=list)
    # What a page calls each goal check: presentation only, so it is no part of what a run measures
    # (`measured_template_digest` leaves it out) and is written only when a name is declared.
    goal_check_names: dict[str, str] = Field(
        default_factory=dict,
        exclude_if=lambda names: not names,
        description=(
            "A display name for a goal check, by the check's expression as `goal_state_checks` holds it: what a page "
            f"prints for the check, at most {DECLARED_NAME_CHARS} characters, one name per check. Each key is one of this template's "
            "goal checks. A check with no name here is named by what it tests (`Refund amount check`), its "
            "expression in the page's glossary. Read by no judge, simulator "
            "or candidate, so naming a check changes nothing a run measures."
        ),
    )
    # The claim-grading instruments (#1287), graded in the judge phase beside the rubric. Written only when one is
    # declared, so a template without one is stored, digested and measured exactly as before the field existed.
    claim_criteria: list[ClaimCriterion] = Field(
        default_factory=list,
        exclude_if=lambda criteria: not criteria,
        description=(
            "The claim criteria a run of this template grades: each lists the factual claims in a cell's output and "
            "grades them for truth (and, where it names grounded_in, for support by the candidate's own documents). "
            "Each name is unique in the template and owns every name that starts with it and `_`, which its readings "
            "are keyed under, so no rubric dimension may take one. Empty (the default) grades no claims."
        ),
    )
    # What a page calls one unit of each criterion's denominator: presentation only, like `goal_check_names`.
    claim_unit_names: dict[str, str] = Field(
        default_factory=dict,
        exclude_if=lambda names: not names,
        description=(
            "What a page calls one unit of a claim criterion's denominator (`stop`, `answer`, `entry`), by the "
            f"criterion's name: at most {DECLARED_NAME_CHARS} characters. A criterion with none here is printed per "
            "unit. Read by no judge, simulator or candidate, so naming a unit changes nothing a run measures."
        ),
    )
    # The rubric dimensions judged once per unit of the host's cut (#1552), in the judge phase beside the rubric. Written
    # only when one is declared, so a template without one is stored, digested and measured exactly as before.
    unit_rubric: list[RubricDim] = Field(
        default_factory=list,
        exclude_if=lambda dims: not dims,
        description=(
            "Rubric dimensions judged once per unit of the cut the kind renders as its claim evidence "
            "(`ClaimEvidence.segments`, each segment's `unit`): the judge is shown one unit's segments, each with its "
            "tags, and the cell's case material, and answers pass or fail. Each reads as the share of a cell's units "
            "that pass, with the number of units (`<name>_units`), never in the composite or a trial's pass; a cell "
            "with no unit carries no reading. pass_fail only. Each name is unique in the template, as are the names "
            "of its readings. Empty (the default) judges no unit."
        ),
    )
    # What a page calls each stratum: presentation only, like `goal_check_names`.
    stratum_names: dict[str, str] = Field(
        default_factory=dict,
        exclude_if=lambda names: not names,
        description=(
            "A display name for a stratum, by the stratum id a case declares (`EvalTestCase.stratum`): what a page "
            f"prints for the stratum, at most {DECLARED_NAME_CHARS} characters, one name per stratum. A stratum with no "
            "name here is printed as its id. Read by no judge, simulator or candidate, so naming a stratum changes "
            "nothing a run measures."
        ),
    )

    # Lifecycle
    revision: int = Field(
        default=1,
        ge=1,
        description=(
            "Which revision of its name this record is: 1 for a template authored or seeded, and one past the "
            "newest for each revision a definition reset writes (`threetears.evals.run.reset_definitions`). A "
            "revision is a new record with a new id, never an edit, so every run, result and case keeps pointing at "
            "the content it ran against; the name resolves to its newest non-archived revision, and an older one "
            "stays readable by id. A template stored before `.30` reads as revision 1."
        ),
    )
    seed_digest: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "The digest of the content the boot seed or a definition reset wrote this record with "
            "(`threetears.evals.run.corpus_digests`): content only, never ids, revision numbers or timestamps. "
            "Compared with the record's own content it tells a seeded definition nobody edited from one an "
            "operator changed. None for a record no seed wrote, and for one seeded before `.30`, which recorded "
            "nothing."
        ),
    )
    archived: bool = Field(default=False)
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)

    @field_validator("doc_type")
    @classmethod
    def check_doc_type(cls, v: str) -> str:
        """Reject documents loaded into the wrong model class."""
        if v != "eval_template":
            raise ValueError(f"doc_type must be 'eval_template', got '{v}'")
        return v

    @field_validator("variation_axes")
    @classmethod
    def _one_closed_stratum_axis(cls, axes: list[VariationAxis]) -> list[VariationAxis]:
        """Refuse more than one stratum axis, or a stratum axis whose values are not a closed set.

        Two nominated axes would give a generated case two strata, and the case holds one. An ``llm``
        axis writes a new value per case, so every case it wrote would be a stratum of one.

        :raises ValueError: Two or more axes are nominated, or a nominated axis is ``llm``.
        """
        nominated = [axis for axis in axes if axis.stratum]
        if len(nominated) > 1:
            names = ", ".join(repr(axis.name) for axis in nominated)
            raise ValueError(f"at most one variation axis is a template's stratum; {names} are all nominated")
        if nominated and nominated[0].generator == "llm":
            raise ValueError(
                f"variation axis {nominated[0].name!r} is nominated as the stratum but is written by a model, which "
                "writes a new value for every case; nominate an `enum` or `sample` axis"
            )
        return axes

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        """The stored read, which drops a goal check's display name once the check itself is gone.

        A build that predates the names (durable v16.1) keeps them opaquely and writes them back, and may rename or drop
        a check while it does: the name it writes back then names no check. The stored read leaves such a name out,
        logged, and the next write drops it, rather than refusing the whole template for how a page would have
        printed a check it no longer has. Every other field is read as strictly as construction reads it, and an
        author naming a check the template does not declare is still refused.

        :param data: The stored document, as the store returned it.
        :return: The template.
        :raises ValidationError: As :meth:`~threetears.evals.schema.base.CoreDocumentModel.from_dict`.
        """
        if isinstance(data, Mapping) and isinstance(names := data.get("goal_check_names"), Mapping):
            checks = data.get("goal_state_checks")
            held = set(checks) if isinstance(checks, list) else set()
            if orphaned := sorted(check for check in names if check not in held):
                log.warning(
                    "eval.template_read template=%s dropped goal_check_names for %s: no such goal check now",
                    data.get("id"),
                    ", ".join(map(repr, orphaned)),
                )
                data = {**data, "goal_check_names": {check: name for check, name in names.items() if check in held}}
        return super().from_dict(data)

    @model_validator(mode="after")
    def _names_its_own_checks_once(self) -> Self:
        """Refuse a check name for a check the template does not declare, a blank or over-long name, or one name
        given to two checks or to two strata, which a page would print alike.

        :return: The validated template.
        :rtype: EvalTemplate
        :raises ValueError: A name is keyed by no goal check of the template, is blank or too long, or is repeated; or
            a claim criterion's name, or a name its readings could take, is held by another
            (:func:`_refuse_claim_names_shared`).
        """
        if stray := sorted(set(self.goal_check_names) - set(self.goal_state_checks)):
            raise ValueError(
                f"goal_check_names names {', '.join(map(repr, stray))}, which "
                + ("is not a goal check" if len(stray) == 1 else "are not goal checks")
                + " of this template; key each name by a check exactly as goal_state_checks holds it"
            )
        for check, name in self.goal_check_names.items():
            declared_name(name, what=f"goal check {check!r}")
        names = list(self.goal_check_names.values())
        if twice := sorted({name for name in names if names.count(name) > 1}):
            raise ValueError(
                f"goal_check_names gives {', '.join(map(repr, twice))} to more than one check; name each check apart"
            )
        for stratum, name in self.stratum_names.items():
            if not stratum.strip():
                raise ValueError("stratum_names holds a blank stratum id; key each name by the stratum a case declares")
            declared_name(name, what=f"stratum {stratum!r}")
        given = list(self.stratum_names.values())
        if twice := sorted({name for name in given if given.count(name) > 1}):
            raise ValueError(
                f"stratum_names gives {', '.join(map(repr, twice))} to more than one stratum; name each stratum apart"
            )
        _refuse_claim_names_shared(self)
        _refuse_unit_rubric_misfit(self)
        return self


def current_revision(revisions: Iterable[EvalTemplate]) -> EvalTemplate | None:
    """The revision one template name resolves to: its newest non-archived one, else its newest.

    Newest is the highest ``revision``, then the latest ``created_at``, then the id, so the answer does not depend on
    the order a store returned the records in.

    :param revisions: The records of one name, in any order.
    :return: The current revision, or None for no records.
    """
    ordered = sorted(revisions, key=lambda t: (not t.archived, t.revision, t.created_at, t.id))
    return ordered[-1] if ordered else None


# =============================================================================
# JudgeConfig — versioned judge prompt + model + decoding params
# =============================================================================

#: What every built-in judge prompt's identity starts with, in the place a versioned :class:`JudgeConfig`'s id
#: stands (``EvalResult.judge_config_ids``, and every ``judge_config_id`` read from it). A config's id is a uuid
#: and may never start with it (:class:`JudgeConfig` refuses one that does), so the two cannot be confused.
_BUILTIN_JUDGE_CONFIG_PREFIX: Final = "builtin:"


def builtin_judge_config_id(wording: str) -> str:
    """The identity of a built-in judge prompt: :data:`_BUILTIN_JUDGE_CONFIG_PREFIX` and a fingerprint of its wording.

    A dimension with no :class:`JudgeConfig` is judged with the engine's own wording, and that wording is an
    instrument as much as an operator's prompt is: change it and the judge is a different judge. So it has an id,
    recorded where a config's is, and two wordings are two judges to everything that keys a judge by its config
    (agreement, judge profiles, drift, evidence tiers). The fingerprint is the first 12 hex characters of the
    wording's sha256 — a handful of built-in wordings will ever exist, so 48 bits leaves no collision to fear,
    and the id stays short enough to read in a report.

    So a release that rewords a built-in prompt changes the judge every stored result names, and says so: its
    ``MIGRATIONS.toml`` notes carry :data:`JUDGE_WORDING_CHANGE_SENTENCE` (the policy in
    :mod:`~threetears.evals.schema.versioning`).

    :param wording: The built-in prompt's fixed text, as the judge service renders it for the dimension's family.
    :return: ``builtin:<sha12>``.
    """
    return _BUILTIN_JUDGE_CONFIG_PREFIX + bytes_digest(wording.encode("utf-8"))[:12]


#: The sentence a release's ``MIGRATIONS.toml`` notes carry, verbatim, when it changes the wording of a built-in judge
#: prompt (:func:`builtin_judge_config_id`) or of the reply-format suffix a configured judge is sent
#: (:func:`configured_judge_config_id`). Either is a judge's identity, a fingerprint rather than a counter, so the
#: change is invisible to every version number and would otherwise ship unannounced: no stored document is refused,
#: while every result judged before the release stops pooling with every result judged after it, and a scope's
#: ``calibrated`` evidence tier reads ``undetermined`` until the new judge is calibrated.
#: ``tests/test_judge_identity_pins.py`` pins each fingerprint by value and holds the release's notes to this sentence
#: when one moves.
JUDGE_WORDING_CHANGE_SENTENCE: Final[str] = (
    "The built-in judge wording (or the reply-format suffix a configured judge is sent) changed, so every result "
    "judged before this release is another judge for agreement, judge profiles, drift and evidence tiers."
)


def is_builtin_judge_config_id(config_id: str | None) -> bool:
    """Whether a recorded judge config id names a built-in prompt rather than a versioned :class:`JudgeConfig`.

    :param config_id: A recorded config id, or ``None`` for a dim no judge asked.
    :return: True for a :func:`builtin_judge_config_id`.
    """
    return config_id is not None and config_id.startswith(_BUILTIN_JUDGE_CONFIG_PREFIX)


#: A configured judge's recorded identity: its config's id, ``@``, and the fingerprint of the reply-format wording the
#: engine appended to its prompt (:func:`configured_judge_config_id`).
_CONFIGURED_JUDGE_ID = re.compile(r"^(?P<config>.+)@(?P<format>[0-9a-f]{12})$")


def configured_judge_config_id(config_id: str, reply_format: str) -> str:
    """The identity of a configured judge's prompt as sent: its config's id and a fingerprint of the engine's suffix.

    A configured judge reads its :class:`JudgeConfig`'s ``prompt_template`` AND the reply-format contract the engine
    appends to every prompt, so the config's id alone names only part of what it read: a release that rewords the
    suffix changes every configured judge's prompt while every config id stays the same. Recorded as
    ``<config id>@<sha12>`` where the config's id stood, so a configured judge sent another suffix is another judge
    to everything that keys a judge by its config, as two built-in wordings are
    (:func:`builtin_judge_config_id`). :func:`judge_config_of` reads the config's id back.

    :param config_id: The :class:`JudgeConfig`'s id.
    :param reply_format: The suffix's fixed wording, as the judge service renders it for the dimension's family.
    :return: ``<config id>@<sha12>``.
    """
    return f"{config_id}@{bytes_digest(reply_format.encode('utf-8'))[:12]}"


def judge_config_of(recorded: str | None) -> str | None:
    """The :class:`JudgeConfig` a recorded judge config id names, or ``None`` when it names none.

    A configured judge's identity (:func:`configured_judge_config_id`) names its config before the ``@``. A built-in
    prompt's identity, or ``None`` (a dim no judge asked), names no config.

    :param recorded: A recorded judge config id, or ``None``.
    :return: The config's id, or ``None``.
    :raises ValueError: ``recorded`` is neither a built-in prompt's identity nor a configured judge's: a bare config id
        is the config, not the prompt that was sent, so it is no judge's recorded identity.
    """
    if recorded is None or is_builtin_judge_config_id(recorded):
        return None
    match = _CONFIGURED_JUDGE_ID.match(recorded)
    if match is None:
        raise ValueError(
            f"{recorded!r} is not a recorded judge identity: a configured judge is recorded as <config id>@<sha12>"
        )
    return match["config"]


#: A built-in prompt's recorded identity, as :func:`builtin_judge_config_id` writes it.
_BUILTIN_JUDGE_ID = re.compile(r"^builtin:[0-9a-f]{12}$")


def _recorded_judge_identities(recorded: dict[str, str]) -> dict[str, str]:
    """Refuse a recorded judge identity that is neither a built-in prompt's nor a configured judge's.

    :raises ValueError: A value :func:`judge_config_of` cannot read, or a ``builtin:`` id that is not one
        :func:`builtin_judge_config_id` writes.
    """
    for identity in recorded.values():
        if is_builtin_judge_config_id(identity) and not _BUILTIN_JUDGE_ID.match(identity):
            raise ValueError(f"{identity!r} is not a built-in prompt's identity: one is recorded as builtin:<sha12>")
        judge_config_of(identity)
    return recorded


class JudgeConfig(DurableDocumentModel):
    """Versioned judge configuration for one rubric dimension.

    A single-dimension judge's prompt, model, and decoding params, captured as
    a versioned record so operators can iterate on judge prompts safely: a new
    config supersedes the prior one for live runs, but the old config stays in
    storage so runs scored under it remain interpretable (and calibration can
    validate a new version before it takes over).

    Lives in one ``scope_id``, like :class:`EvalTemplate` (judge configs are
    subject-agnostic definitions, stable across runs). ``rubric_dim_id`` binds the config to a
    template :class:`RubricDim` **by name** (per-template dims have no stable id
    outside the shared catalog) or to a reserved dual-score axis id
    (:data:`TRANSCRIPT_DIM_ID` / :data:`OUTCOME_DIM_ID`).

    "Active" config for a dim = the non-archived record with the latest
    ``created_at`` (see :meth:`EvalStorage.load_active_judge_config`). A template
    dim is scored by its active config only when it declares ``judge: "configured"``
    (:attr:`RubricDim.judge`); a dim declared ``"builtin"`` is scored by the built-in
    prompt, and a launch refuses either declaration the scope contradicts, so no dim
    falls back from one judge to the other unannounced. The two reserved axes, which no
    rubric declares, still take a config when one is active and the built-in prompt
    otherwise.
    """

    id: str = Field(default_factory=lambda: str(uuid.uuid7()))
    doc_type: Literal["judge_config"] = "judge_config"
    schema_version: DurableSchemaVersion = DURABLE_SCHEMA_VERSION
    scope_id: str = Field(min_length=1)

    name: str = Field(min_length=1)
    description: str = Field(default="")

    rubric_dim_id: DimName = Field(
        description="Which dim this config scores — a template RubricDim name or a reserved axis id.",
    )
    prompt_template: str = Field(min_length=1, description="System-prompt body for the single-dim judge call.")
    model: str = Field(
        default="",
        description=(
            "Judge model alias/literal. Setting it is the most specific statement in the "
            "judge-model cascade and overrides the run-level pin for this dim alone. Blank "
            "means no opinion — the dim inherits the run's pin, NOT the EVAL_JUDGE role "
            "default, so configuring a dim's prompt cannot silently change which model scores it."
        ),
    )
    temperature: float = Field(
        default=DEFAULT_JUDGE_TEMPERATURE,
        ge=0.0,
        le=2.0,
        description=(
            "The temperature this dim's judge calls are requested at — the same default a dim with no config is "
            "judged at, so configuring a dim's prompt never changes how it is sampled. A model that refuses a "
            "temperature is sent none; each score records what was actually sent (RubricScore.judge_temperature)."
        ),
    )

    seed_digest: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "The digest of the content the boot seed or a definition reset wrote this record with "
            "(`threetears.evals.run.corpus_digests`): content only, never ids, revision numbers or timestamps. "
            "Compared with the record's own content it tells a seeded definition nobody edited from one an "
            "operator changed. None for a record no seed wrote, and for one seeded before `.30`, which recorded "
            "nothing."
        ),
    )
    archived: bool = Field(default=False)
    created_at: str = Field(default_factory=utc_now_iso)

    @field_validator("doc_type")
    @classmethod
    def check_doc_type(cls, v: str) -> str:
        """Reject documents loaded into the wrong model class."""
        if v != "judge_config":
            raise ValueError(f"doc_type must be 'judge_config', got '{v}'")
        return v

    @field_validator("id")
    @classmethod
    def check_not_a_builtin_id(cls, v: str) -> str:
        """Refuse an id spelled as a built-in prompt's, which a recorded score could not tell from one."""
        if is_builtin_judge_config_id(v):
            raise ValueError(
                f"judge config id {v!r} starts with {_BUILTIN_JUDGE_CONFIG_PREFIX!r}, which names the judge's "
                "built-in prompts; give the config another id, or leave it to the default"
            )
        if _CONFIGURED_JUDGE_ID.match(v):
            raise ValueError(
                f"judge config id {v!r} ends in '@' and 12 hex characters, the form a configured judge's recorded "
                "identity takes; give the config another id, or leave it to the default"
            )
        return v


# =============================================================================
# CatalogRubricDim — shared, versioned, reusable rubric-dimension catalog
# =============================================================================


class CatalogRubricDim(DurableDocumentModel):
    """A reusable rubric dimension in the shared catalog.

    Distinct from the embedded :class:`RubricDim` value object that
    ``EvalTemplate.rubric`` carries: that one is per-template, name-keyed, and
    has no identity. This catalog record is a doc-enveloped, versioned, env-
    partitioned *source* of reusable dim definitions — the proposer
    draws from it, and calibration anchors pooled ratings to its stable
    ``id``.

    The judge-readable definition (``name`` / ``description`` /
    ``scoring_guide``) is composed verbatim as :attr:`dim` — the same
    :class:`RubricDim` shape the judge already reads — rather than duplicated,
    so the catalog and the embedded value object can never drift in field set.

    Lives in one ``scope_id``, like :class:`EvalTemplate` and :class:`JudgeConfig`. ``key`` is
    the stable version-group slug: re-authoring a dim writes a new record with
    a new ``id`` but the same ``key``, and "active" = the non-archived record
    with the latest ``created_at`` for that key (see
    :meth:`EvalStorage.load_active_rubric_dim`). Calibration follows ``id`` for
    a single version and ``key`` to pool history across versions.

    **DECISION (recorded — lock-in):** this catalog does NOT rebind
    the judge's name-keying to catalog ids. Templates still embed name-keyed
    :class:`RubricDim` value objects and the judge path is untouched; the
    catalog is purely a reusable-definition source plus a stable anchor for
    calibration.
    """

    id: str = Field(default_factory=lambda: str(uuid.uuid7()))
    doc_type: Literal["rubric_dim"] = "rubric_dim"
    schema_version: DurableSchemaVersion = DURABLE_SCHEMA_VERSION
    scope_id: str = Field(min_length=1)

    key: str = Field(min_length=1, description="Stable version-group slug; re-authoring keeps the key, mints a new id.")
    dim: RubricDim = Field(description="The judge-readable definition (name / description / scoring_guide).")

    axis: RubricAxis = Field(
        default="capability",
        description=(
            "Which rubric axis this dim belongs to ('boundary' is the boundary proposer's). Always equal to "
            "dim.axis, so copying dim into a template keeps a guardrail a guardrail: where the two disagree, "
            "both read 'boundary'."
        ),
    )
    universal: bool = Field(default=False, description="True → applies to every subject.")

    seed_digest: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "The digest of the content the boot seed or a definition reset wrote this record with "
            "(`threetears.evals.run.corpus_digests`): content only, never ids, revision numbers or timestamps. "
            "Compared with the record's own content it tells a seeded definition nobody edited from one an "
            "operator changed. None for a record no seed wrote, and for one seeded before `.30`, which recorded "
            "nothing."
        ),
    )
    archived: bool = Field(default=False)
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)

    @model_validator(mode="before")
    @classmethod
    def _one_axis_on_the_record_and_its_dim(cls, data: Any) -> Any:
        """Make the record's axis and the embedded dim's one axis, ``boundary`` when either says so.

        The embedded :attr:`dim` is what a template copies, and the judge stamps ITS axis onto each score.
        A record declaring ``axis="boundary"`` over a dim left at its ``capability`` default was copied into
        a template as capability, and its scores then entered the composite and pass^k: a guardrail leaking
        into the capability pillar. So the two are made one here, on every construction and every read of a
        stored record. A disagreement resolves to ``boundary`` rather than being refused: a stored record
        carries both fields (serialization emits defaults), so refusing would make every such record
        unreadable, and the direction that never lets a guardrail be averaged with capability is the safe one.

        :param data: The raw input.
        :return: The input with both axes set alike.
        """
        if not isinstance(data, dict) or "dim" not in data:
            return data
        dim = data["dim"]
        dim_axis = dim.get("axis") if isinstance(dim, dict) else getattr(dim, "axis", None)
        axes = {data.get("axis"), dim_axis} - {None}
        if len(axes) < 2 and data.get("axis") == dim_axis:
            return data
        axis = "boundary" if "boundary" in axes else (axes.pop() if axes else "capability")
        if isinstance(dim, RubricDim):
            dim = dim.model_copy(update={"axis": axis})
        elif isinstance(dim, dict):
            dim = {**dim, "axis": axis}
        return {**data, "axis": axis, "dim": dim}

    @field_validator("doc_type")
    @classmethod
    def check_doc_type(cls, v: str) -> str:
        """Reject documents loaded into the wrong model class."""
        if v != "rubric_dim":
            raise ValueError(f"doc_type must be 'rubric_dim', got '{v}'")
        return v


def stored_variation(params: Mapping[str, Any]) -> dict[str, str]:
    """Case parameters as a case stores them: each a string, a non-string one as its sorted-key JSON.

    ``EvalTestCase.variation_params`` is a flat string map, so whatever a parameter was, a goal check reads
    it as one string. Whatever else evaluates a check under parameters (a control end state's) goes through
    here, so it reads the types a real case holds and cannot pass on one no case could have.

    :param params: The parameters, by name.
    :return: The same names, each value a string: verbatim when it already is one.
    """
    return {
        name: value if isinstance(value, str) else json.dumps(value, sort_keys=True) for name, value in params.items()
    }


class RubricDimTombstone(DurableDocumentModel):
    """The record that a rubric dim key was deleted, so a seed never writes it back.

    Seeding fills empty slots only (:func:`~threetears.evals.run.definition_seed.seed_eval_definitions`),
    and a delete empties a slot. Without this, deleting a seeded dim undid itself at the next boot while
    archiving one was permanent — the opposite of what an operator choosing the destructive path meant.
    :func:`~threetears.evals.run.authoring.delete_rubric_dim` writes one for the key it deletes, and the
    seeder treats a tombstoned key as decided: it is not written, and is reported as deleted.

    It holds no prose: the dim's definition and scoring guide are what the delete destroys. Authoring a dim
    under the key again is unaffected (``create_rubric_dim`` does not read tombstones); the key is then
    occupied, which the seed respects in any case.
    """

    id: str = Field(default_factory=lambda: str(uuid.uuid7()))
    doc_type: Literal["rubric_dim_tombstone"] = "rubric_dim_tombstone"
    schema_version: DurableSchemaVersion = DURABLE_SCHEMA_VERSION
    scope_id: str = Field(min_length=1)

    key: str = Field(min_length=1, description="The deleted dim's version-group key — the seed's slot.")
    deleted_dim_id: str = Field(min_length=1, description="The id of the record whose delete wrote this.")
    deleted_at: str = Field(default_factory=utc_now_iso)

    @field_validator("doc_type")
    @classmethod
    def check_doc_type(cls, v: str) -> str:
        """Reject documents loaded into the wrong model class."""
        if v != "rubric_dim_tombstone":
            raise ValueError(f"doc_type must be 'rubric_dim_tombstone', got '{v}'")
        return v


class JudgeConfigTombstone(DurableDocumentModel):
    """The record that a judge config slot was deleted, so a seed never writes it back.

    :class:`RubricDimTombstone`'s mechanism for the seed's judge-config slot, ``(rubric_dim_id, name)``: a
    delete empties the slot when it takes the last record under it, and without this the next boot wrote the
    seeded config again while archiving one kept it retired.
    :func:`~threetears.evals.run.authoring.delete_judge_config` writes one for the slot it deletes from, and
    the seeder treats a tombstoned slot as decided: it is not written, and is reported as deleted. Authoring a
    config into the slot again is unaffected (``create_judge_config`` does not read tombstones).
    """

    id: str = Field(default_factory=lambda: str(uuid.uuid7()))
    doc_type: Literal["judge_config_tombstone"] = "judge_config_tombstone"
    schema_version: DurableSchemaVersion = DURABLE_SCHEMA_VERSION
    scope_id: str = Field(min_length=1)

    rubric_dim_id: str = Field(min_length=1, description="The dim the deleted config scored — half the seed's slot.")
    name: str = Field(min_length=1, description="The deleted config's name — the other half of the seed's slot.")
    deleted_config_id: str = Field(min_length=1, description="The id of the record whose delete wrote this.")
    deleted_at: str = Field(default_factory=utc_now_iso)

    @field_validator("doc_type")
    @classmethod
    def check_doc_type(cls, v: str) -> str:
        """Reject documents loaded into the wrong model class."""
        if v != "judge_config_tombstone":
            raise ValueError(f"doc_type must be 'judge_config_tombstone', got '{v}'")
        return v


# =============================================================================
# EvalTestCase — immutable concrete inputs
# =============================================================================


def case_set_doc_id(name: str, version: int) -> str:
    """The stored id of version ``version`` of the case set ``name`` — one document per ``(scope, name, version)``.

    :param name: The set's name.
    :param version: Its version.
    :return: The id.
    """
    return f"case_set:{name}:v{version}"


BudgetStopCurrency = Literal["cost_usd", "metered_calls"]
"""What a per-run ceiling counts: ``cost_usd`` is LLM dollars (``max_cost_usd``), ``metered_calls`` is third-party
calls (``max_metered_calls``). Closed: a new currency changes how an older build reads the stop."""


HoldRefusalCause = Literal["short", "unpriced_phase", "unpriced_running", "unpriced_result"]
"""Why a run's cost cap refused a hold: ``short``, the phase was priced and the cap had too little left for its hold;
``unpriced_phase``, the phase, or a call or bill of it, could not be priced, so it was sent one call at a time and
refused once the run's spend reached the cap; ``unpriced_running``, the running cells' spend could not be priced, so
the cap could count nothing beside the hold; ``unpriced_result``, a recorded result's spend could not be priced, which
refuses every hold. Closed: a new cause changes how an older build reads the refusal."""

HoldRefusalPhase = Literal["rubric_dims", "claim_criterion"]
"""Which judging the cap refused: a cell's rubric dims (its judge phase), or one of its claim criteria."""


class HoldRefusal(EvalBaseModel, CoreShapeModel):
    """The first hold a run's cost cap refused, as its cost-cap stop record keeps it (``BudgetStop.refusal``).

    :ivar phase: Which judging was refused.
    :ivar criterion: The claim criterion, for a ``claim_criterion`` refusal; None for the rubric dims.
    :ivar cause: Why it was refused (:data:`HoldRefusalCause`).
    :ivar hold: The hold the phase asked for, its price ceiling in dollars, wherever the phase was priced: always for
        ``short``; for the other causes when the phase had a priced hold. None when it could not be priced.
    :ivar left: What the cap had left for it, in dollars: the cap less what had landed, what the running cells had
        spent and what the phases already admitted held. ``short`` only, where it is below ``hold``; the other causes
        have no such figure (the spend reached the cap, or could not be counted).
    """

    model_config = ConfigDict(frozen=True)

    phase: HoldRefusalPhase = Field(description="Which judging was refused: rubric_dims or claim_criterion.")
    criterion: str | None = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
        description="The claim criterion, for a claim_criterion refusal; absent for the rubric dims.",
    )
    cause: HoldRefusalCause = Field(
        description="Why the cap refused it: short, unpriced_phase, unpriced_running or unpriced_result."
    )
    hold: float | None = Field(
        default=None,
        ge=0,
        exclude_if=lambda value: value is None,
        description="The hold asked for, in dollars, wherever the phase was priced; always present for short.",
    )
    left: float | None = Field(
        default=None,
        ge=0,
        exclude_if=lambda value: value is None,
        description="What the cap had left for the hold, in dollars; present for short only.",
    )

    @model_validator(mode="after")
    def _figures_fit_the_cause(self) -> Self:
        """Refuse a criterion on the rubric dims or none on a criterion, and figures the cause does not give.

        :raises ValueError: One of those.
        """
        if (self.phase == "claim_criterion") != (self.criterion is not None):
            raise ValueError("a hold refusal names its criterion exactly when it refused a claim criterion")
        if self.cause == "short" and (self.hold is None or self.left is None):
            raise ValueError("a refusal for too little left states the hold and what was left")
        if self.cause != "short" and self.left is not None:
            raise ValueError(f"a refusal for {self.cause} states no figure left: the cap's spend was not short of it")
        return self


class BudgetStop(EvalBaseModel, CoreShapeModel):
    """One per-run ceiling that stopped a run: the numbers it was stopped on, from the counters.

    A ceiling never refuses a candidate's call inside a cell. It is read between cells, against what has LANDED —
    the cells already recorded — and once landed amount reaches it no new cell starts. The cells already running
    finish, so the run can end past the ceiling by what their candidates go on to spend; that overshoot is
    ``landed_final - ceiling``, derived (:attr:`overshoot`) and never stored, and every figure here is a
    counter's reading, never parsed from prose. The cost cap also admits each cell's judge phase before any of its
    calls is paid for, so judging stays within it wherever its price ceiling bounds the bill; a cell whose judging
    it could not admit is set
    aside unjudged, and the first such cell stops the run as a crossing does. A run stopped by both ceilings at
    one boundary carries one record for each (``EvalRun.budget_stops``). A run the account's refusal or the
    unserved-model circuit stopped first, whose running cell's judging the cap then set aside, ends ``exhausted`` and
    carries the cap's record all the same, so its ``cells_not_judged`` is kept.

    :ivar currency: What the ceiling counts.
    :ivar ceiling: The ceiling, in the currency.
    :ivar landed_at_stop: The landed amount when the stop was decided: when the next cell would have started, or
        when the cost cap first set a cell's judging aside. Dollars are the priced spend of the recorded cells.
    :ivar landed_final: The landed amount once the cells in flight at the stop had finished and been recorded.
    :ivar cells_in_flight: Cells running when the stop was decided.
    :ivar cells_not_started: Cells of the matrix that never started because of the stop.
    :ivar cells_not_judged: ``cost_usd`` only: cells that ran but whose judging the cap refused, having too little left
        for it, so nothing judged them. A cell whose deadline struck while its judging waited for the cap's room is
        marked the same way but not counted here: the cap's shortage was never established for it. Each is marked (``EvalResult.judging_set_aside``) and left out of the judged readings
        under its own cause (``cost_cap``), never failed; its other readings count it, and a re-judge takes it up. Zero for ``metered_calls``, and on a record stored before the field existed.
    :ivar unpriced_results: ``cost_usd`` only: recorded results whose spend could not be priced. An enforcing
        cap cannot count against what it cannot price, so any of these stops the run on their own, whatever
        ``landed_at_stop`` says. Zero for ``metered_calls``.
    :ivar refusal: ``cost_usd`` only: the first hold the cap refused (:class:`HoldRefusal`): which phase, why, and,
        where they mean something for why, the hold it asked for and what the cap had left for it. What an operator
        sizes the cap from. Absent when the cap refused no hold, and on a record stored before the field existed.
    """

    model_config = ConfigDict(frozen=True)

    currency: BudgetStopCurrency
    ceiling: int | float = Field(gt=0, description="The ceiling the run was held to, in the currency.")
    landed_at_stop: int | float = Field(ge=0, description="The landed amount when the stop was decided.")
    landed_final: int | float = Field(ge=0, description="The landed amount once the in-flight cells finished.")
    cells_in_flight: int = Field(ge=0, description="Cells running when the stop was decided.")
    cells_not_started: int = Field(ge=0, description="Cells that never started because of the stop.")
    cells_not_judged: int = Field(
        default=0,
        ge=0,
        description="Cost stops only: cells that ran but whose judging the cap had too little left for.",
    )
    unpriced_results: int = Field(
        default=0, ge=0, description="Cost stops only: recorded results whose spend could not be priced."
    )
    refusal: HoldRefusal | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Cost stops only: the first hold the cap refused, a running cell's judging or a claim criterion, "
        "with why and, where they mean something for why, the hold and what was left. Absent when the cap refused "
        "no hold.",
    )

    @property
    def overshoot(self) -> int | float:
        """How far past the ceiling the run landed, once its in-flight cells finished; derived, never stored."""
        return self.landed_final - self.ceiling


class CaseSetRef(EvalBaseModel, CoreShapeModel):
    """Which named, versioned case set a run was launched against: a label on its frozen case ids.

    Not an identity of its own: the run's case-set identity stays its frozen ids (``test_case_ids``), so two runs
    over the same ids are one suite version whatever they were launched by. This names it.
    """

    model_config = ConfigDict(frozen=True)

    name: str = Field(min_length=1, description="The case set's name, unique within its scope.")
    version: int = Field(ge=1, description="The set's version, minted from 1; a change mints the next.")

    @property
    def label(self) -> str:
        """How every surface names it: ``name vN``."""
        return f"{self.name} v{self.version}"


class CaseSet(DurableDocumentModel):
    """A named, versioned, frozen list of one template's test cases — what a launch can target by name.

    **Append-only.** A version, once stored, is never rewritten: storing a ``(scope, name, version)`` that exists
    is refused (:meth:`~threetears.evals.kernel.storage.EvalStorage.save_case_set`), and changing a set means
    minting ``version + 1`` (:func:`~threetears.evals.run.case_sets.mint_case_set`). So ``smoke v3`` names the
    same cases on launch day and a year later, while the template itself stays editable.

    **A launch input, not a second identity.** A launch naming a set runs exactly its cases and stamps the run
    with :class:`CaseSetRef`; the run's apparatus class still derives from its frozen ids, as for any run, so
    the name labels that identity rather than competing with it — which keeps the campaign's "no battery
    pointer" decision (:mod:`threetears.evals.kernel.campaign`). Not called a battery: that is the
    universal-template set.
    """

    id: str = Field(default="", description="Derived from name and version (``case_set_doc_id``); set on mint.")
    doc_type: Literal["case_set"] = "case_set"
    schema_version: DurableSchemaVersion = DURABLE_SCHEMA_VERSION
    scope_id: str = Field(min_length=1)

    name: str = Field(min_length=1, description="The set's name, unique within its scope across its versions.")
    version: int = Field(ge=1, description="Minted from 1; each change to the set is the next version.")
    template_id: str = Field(
        min_length=1,
        description="The template whose cases these are. Every version lists cases of one template name: a version "
        "minted after the template's reset lists its newer revision's cases, and older versions keep the older one's.",
    )
    test_case_ids: list[str] = Field(
        min_length=1, description="The frozen cases, in order — every one a case of the template in the scope."
    )
    tracked: bool = Field(
        default=True,
        description="Whether the set is followed over time (a standing suite) or was made for one launch. Metadata "
        "only: both are stored, versioned and launched alike.",
    )
    seed_digest: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "The digest of the content the boot seed or a definition reset wrote this record with "
            "(`threetears.evals.run.corpus_digests`): content only, never ids, revision numbers or timestamps. "
            "Compared with the record's own content it tells a seeded definition nobody edited from one an "
            "operator changed. None for a record no seed wrote, and for one seeded before `.30`, which recorded "
            "nothing."
        ),
    )
    created_at: str = Field(default_factory=utc_now_iso)

    @model_validator(mode="before")
    @classmethod
    def _stamp_derived_id(cls, data: Any) -> Any:
        """Fill the id from name and version when the writer leaves it out."""
        if (
            isinstance(data, Mapping)
            and not data.get("id")
            and isinstance(name := data.get("name"), str)
            and isinstance(version := data.get("version"), int)
        ):
            return {**data, "id": case_set_doc_id(name.strip(), version)}
        return data

    @model_validator(mode="after")
    def _derived_id_and_distinct_cases(self) -> Self:
        """Refuse an id other than the derived one, and a case listed twice.

        :raises ValueError: The id is not the one derived from name and version, or a case id repeats.
        """
        derived = case_set_doc_id(self.name, self.version)
        if self.id != derived:
            raise ValueError(f"a case set's id is derived from its name and version ({derived!r}); got {self.id!r}")
        if repeated := sorted({case_id for case_id in self.test_case_ids if self.test_case_ids.count(case_id) > 1}):
            raise ValueError(f"a case set lists each case once; {', '.join(repeated)} repeat")
        return self

    @property
    def ref(self) -> CaseSetRef:
        """The label a run launched against this set records."""
        return CaseSetRef(name=self.name, version=self.version)

    @field_validator("doc_type")
    @classmethod
    def check_doc_type(cls, v: str) -> str:
        """Reject documents loaded into the wrong model class."""
        if v != "case_set":
            raise ValueError(f"doc_type must be 'case_set', got '{v}'")
        return v


class EvalTestCase(DurableDocumentModel):
    """Concrete, immutable inputs generated from an ``EvalTemplate``.

    Once persisted, a test case's content never mutates.  ``variation_params`` freezes
    the template's axis values for this case.  Re-running a template against
    the same subject reuses existing test cases — durability is the rule that
    makes run-to-run comparison interpretable. ``archived`` is curation state
    beside that content, on the terms ``EvalRun.archived`` and
    ``EvalAnalysis.archived`` are: an operator's decision, not a fact about the
    inputs.

    Lives in the runtime tier partitioned by ``scope_id``
    (same as ``EvalRun`` / ``EvalResult``).
    """

    id: str = Field(default_factory=lambda: str(uuid.uuid7()))
    doc_type: Literal["eval_test_case"] = "eval_test_case"
    schema_version: DurableSchemaVersion = DURABLE_SCHEMA_VERSION
    scope_id: str = Field(min_length=1)

    # Lineage
    template_id: str | None = Field(
        min_length=1,
        description=(
            "The template this case was generated from, or None for a WITNESSED case — the stimulus of a session "
            "a host observed rather than one a template set, recorded through `record_witnessed_cell` under a "
            "witnessed run (whose own `template_id` is None for the same reason, unless the run is judged, when it "
            "names the template whose intent and rubric the judge reads). Required with no default, so "
            "every writer states which it is: a None is a case no template produced, never a template id "
            "forgotten. A launch refuses a case whose template is not the one it runs, so a witnessed case "
            "can never be launched."
        ),
    )

    # Variation — frozen at generation
    variation_params: dict[str, str] = Field(default_factory=dict)

    host_payload: VerbatimObject = Field(
        default_factory=dict,
        description=(
            "The case's own rich stimulus, in the HOST's vocabulary, and the engine must never read it. "
            "The stimulus half of the subject pair the candidate-kind seam rules for the SUBJECT, one "
            "level down: `variation_params` is the engine's view of what varies (flat strings it can group, "
            "hash and render), and a stimulus that is not a flat string map travels here instead — the "
            "classifier's N pending messages with the activity they arrive against, an artifact "
            "generator's input set. Opaque on exactly the terms `EvalRun.host_payload` is: nothing under "
            "the engine outside the host's own adapter may reach into it, and a gate says so. Empty for "
            "every case whose whole stimulus IS its variation parameters, which is every "
            "conversational-turn case, so no stored case changes meaning by acquiring the field."
        ),
    )

    reference: ReferenceKey | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "The case's reference key: the entities its answer is graded against, a required `core` and the "
            "`acceptable` others that also count, each with its aliases and checkable facts, and at least one of "
            "them. It may also carry `context`: entities outside the answer set whose facts a grader may check a "
            "reply against, which a set grade never counts, so a context entity a reply names reads unverified; "
            "`reference_material` renders it under its own heading saying they are not answers. The package states "
            "its shape and the host fills it. Never stimulus: a kind never hands it to the candidate, renders it for "
            "the judges that grade against it (`threetears.evals.kernel.reference_material`, appended to "
            "`JudgeEvidence.case_material`), and its code measures read it here. Part of the case: a template's own "
            "case digests it with its content, so an edited key is a new case under a new id that never pools or "
            "pairs with the old one, and drift reads its corpus case stale. Its parts are sets, kept in one order, so "
            "writing them in another order is the same key and the same case. None when the case has no key, and "
            "then left out of the document, so a case without one is stored exactly as before."
        ),
    )

    stratum: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "The kind of case this is — `plain`, `boundary`, `lookalike`, in the author's own words — which the "
            "analysis reads results by: every measure of a cell is summarised again over the cases of each "
            "stratum, beside the figure pooled over all of them. Metadata about the case, never stimulus: the "
            "engine puts it in no prompt — not the candidate's variation, the simulated user's or the judge's — "
            "and a kind, which is handed the whole case, must leave it out of what it renders, so naming a case a "
            "lookalike never tells the candidate what to look out for. Not part of `content_hash` or of any identity key: "
            "two arms over the same cases share their strata, and a case re-labelled in place (as an `Eval` stores a "
            "changed `stratum` value on the same case) keeps its id and its history, every "
            "run over it then read under the new stratum. None when the case declares none; a run none of whose cases declares one reads "
            "exactly as an unstratified run. A generated case takes it from the template's nominated axis "
            "(`VariationAxis.stratum`)."
        ),
    )

    name: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "The name its author gave the case (`double-charge`), as an `Eval`'s case `id` names it. Metadata "
            "beside `stratum`, never stimulus: the engine puts it in no prompt. The report names the case by it "
            "where it reads as a name, and by its number otherwise. Not part of `content_hash` or of any identity "
            "key, on the terms `stratum` is not: a case renamed in place keeps its id and its history. None when no "
            "author named it; a generated case has none."
        ),
    )

    content_hash: str | None = Field(
        default=None,
        description=(
            "Digest of this case's content, pinning its identity so 'the same cell' cannot silently differ "
            "between runs: a generated case's `variation_params` (`kernel.identity.compute_content_hash`), and a "
            "template's own case's `variation_params`, `host_payload` and `reference`, each left out when empty, "
            "which the seed sets when it writes a `SeedTemplateCase` (`SeedTemplateCase.test_case`). "
            "None when the case has no generated content to pin, and its identity is then its template plus its id. "
            "Stored rather than computed on read so it is groupable in a query."
        ),
    )

    archived: bool = Field(
        default=False,
        description=(
            "Curation state, orthogonal to the case's content: an archived (retired) case is not launched "
            "again, while it stays readable for every run already measured against it. Written only by "
            "`EvalService.set_reporter_case_archived`, which refuses a case carrying no reporter case — the "
            "reporter case bank is the one launch path that reads it, so setting it on any other kind's case "
            "would record a retirement no launch honours."
        ),
    )
    archived_reason: str | None = Field(
        default=None,
        description=(
            "Why the case was retired, in the operator's words — None while it is live, and None again the "
            "moment it is restored, since a reason outliving the retirement describes a state it is no longer in."
        ),
    )

    seed_name: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "The corpus name of the seed judge case this case was frozen from (`SeedJudgeCase.name`), set by the "
            "boot seed and a definition reset; its `content_hash` is the digest of what was seeded. None for a case "
            "no seed wrote, an unnamed corpus case, and one seeded before `.30`."
        ),
    )
    seed_digest: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "For a template's own case, the drift digest of what the boot seed or a definition reset wrote it with "
            "(`threetears.evals.run.template_case_digest`: its content and its stratum). Compared with the row's own "
            "it tells a case nobody edited, whose corpus moved (a relabelled stratum included), from one an operator "
            "changed. In no digest pre-image and no identity key. None for a case no seed wrote, a judge case (whose "
            "`content_hash` is what was seeded), and one seeded before `.32`."
        ),
    )
    judged_per_unit: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description=(
            "For an authored judge case: its criterion is a unit dimension's (`EvalTemplate.unit_rubric`) and its "
            "output one unit, so what a judge shows on it is how it reads a unit, and is never read as how it reads a "
            "whole output. Set when the case is written and never after, and part of its `content_hash` and id where "
            "True. Left out where False: every other case, which digests as it did."
        ),
    )
    carried_from: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "The id of the case this one is a copy of, when a definition reset carried it into its template's next "
            "revision (`run.reset_definitions(..., carry_live_cases=True)`): a live case of the superseded revision "
            "the seed corpus does not carry, copied with its content, payload, labels, stratum, name and seed record "
            "unchanged; or when an operator's judge-case write into a judge template that held cases wrote its next "
            "revision (`judge_case_author`, `judge_cases_freeze`), which carries every case of the superseded one. "
            "The source stays on the archived revision with every run measured against it; the copy's "
            "own runs are the new revision's, and the two never pool. In no digest pre-image and no identity key. "
            "None for a case written any other way."
        ),
    )
    created_at: str = Field(default_factory=utc_now_iso)

    @field_validator("doc_type")
    @classmethod
    def check_doc_type(cls, v: str) -> str:
        """Reject documents loaded into the wrong model class."""
        if v != "eval_test_case":
            raise ValueError(f"doc_type must be 'eval_test_case', got '{v}'")
        return v


class EvalCaseStratum(EvalDocumentModel):
    """What the analysis reads off a test case: which case, the stratum it declares and the name its author gave it.

    Read in place of the whole case wherever those are all a reader needs — assembling a campaign's
    bundle reads one per case its results name, and a case document carries the host's whole
    stimulus. Built from a stored row reduced to these three fields, so it is on the document base
    and hydrated like every other stored eval model, as :class:`EvalRunStamp` is for a run.
    """

    id: str
    stratum: str | None = EvalTestCase.model_fields["stratum"].default
    name: str | None = EvalTestCase.model_fields["name"].default


# =============================================================================
# Measurement-context identity
# =============================================================================


class ContextComponents(EvalDocumentModel, CoreShapeModel):
    """The separately-recorded pieces a run's ``context_key`` is composed from.

    ``context_key`` alone answers "are these two runs comparable?"; it cannot
    answer "comparable except for WHAT?".  Recording each component beside the
    composite lets a comparison surface badge the single dimension that differs
    — the subject's carried state drifted, the frozen world changed, a different
    judge was pinned — instead of reporting an opaque key mismatch the operator
    has to bisect by hand.

    Hashed components are digests rather than raw values because their inputs
    (everything a subject accumulated, a whole frozen world) are large and are
    already persisted on the run. Two fields are not digests, for the same
    reason inverted: ``scope`` stays raw because it is small and a badge naming
    the scope beats one reading "scope hash differs", and ``subject_state``
    stays a MAP because collapsing the host's names into one hash would answer
    "the subject's state moved" where the map answers which of them did, in the
    host's own vocabulary.

    A component is ``None`` when it could not be computed rather than when it
    was empty: an empty carried state hashes to a real digest of "nothing
    carried", which is a meaningful and *stable* context. ``None`` appears only on a read-time
    derivation for a run whose inputs were never persisted, and such a
    derivation is flagged partial.
    """

    subject_state: dict[str, str] | None = Field(
        default=None,
        description=(
            "The host's carried-state map for the subject, name -> content hash — what the subject brought "
            "into the run, which no campaign chose. Kept as the map rather than digested into one string so a "
            "badge can name WHICH of the host's state names moved. None whenever the snapshot recorded no "
            "state map at all, on the same all-or-none rule roles follows; an empty MAP is a recording (this "
            "subject carries nothing outside its variant components) and hashes."
        ),
    )
    seeded_world: str | None = Field(
        default=None,
        description=(
            "Digest of the mapping of what this run froze before the subject's first turn — the world it "
            "seeded, and the spec its kind validated. Its own component rather than part of another: a run "
            "that froze nothing passes an empty value per carrier, so this is always composable, which a "
            "component shared with a value a capture can fail to record would not be."
        ),
    )
    case_basis: str | None = Field(
        default=None,
        description=(
            "Digest of the subject_id and the template_id — who was measured, and the template its cases come from. "
            "A template edited in place keeps its id: the pass^k cell splits on the run's frozen template_digest "
            "instead, and a run that froze none is a cell of its own. The subject joined the basis because "
            "without it two different subjects carrying nothing produced an identical key and pooled as one "
            "condition. The frozen case SET is not in it: more cases, or a top-up over cases another run missed, are "
            "more samples of one condition, so runs over different case sets pool per case. The case set stays on "
            "the run (test_case_ids)."
        ),
    )
    roles: str | None = Field(
        default=None,
        description=(
            "Digest of the pinned non-candidate roles: the resolved judge and simulator models, the "
            "per-dim judge attribution, and the judge configuration set the run committed to. None "
            "whenever any of those was not recorded — the component is all of its inputs or none of "
            "them, so a run that could not say is left absent rather than hashed as a narrower "
            "component wearing the same name."
        ),
    )
    cassette: str | None = Field(
        default=None,
        description=(
            "Digest of cassette_mode plus the corpus a replay serves. Separates replayed tool output from live, "
            "and one replayed corpus from another, as distinct measurement contexts: two runs that differ here "
            "were not measured against the same world. Capture runs hash no corpus, since their tools ran live."
        ),
    )
    # ``k`` (repetitions per cell) is deliberately not here, hashed or unhashed. It is not a
    # condition — it is how many repetitions were taken under one — so two runs at k=1 and k=3
    # were measured identically and differ only in precision, and badging that as a context
    # difference would be a caveat about nothing.
    # A component this class does not compose has no business being on it: every field here
    # is read as "a dimension the key holds fixed". Depth is disclosed where it belongs, by
    # the surfaces that own it (``Iters/case``, the per-point case counts on the pass^k curve,
    # the completeness sentence).
    tool_permissions: str | None = Field(
        default=None,
        description=(
            "Digest of the tool allowlist frozen onto the run at launch. Its own component because the "
            "template is mutable, so template_id in case_basis cannot stand for it: two runs on one template "
            "spanning an edit to its allowlist would share a key while one candidate could reach for "
            "capabilities the other could not. Always composable — no allowlist means UNBOUNDED, which is a "
            "recorded level rather than an absence, so two unbounded runs hash equal."
        ),
    )
    world: str | None = Field(
        default=None,
        description=(
            "Digest of the run's derived world placements — which declared dimensions this run seeded, "
            "and which its subject merely witnessed. The world a subject is placed in is stimulus, so it "
            "belongs to the conditions a cell holds constant: two runs that seeded different parts of one "
            "world are not repetitions of one condition, and pooling them reports an experimental k over "
            "evidence that varied the stimulus. The PLACEMENTS rather than the values, because the values "
            "are already composed into seeded_world and hashing them twice would split nothing further. "
            "None whenever the run did not record placements, on the same all-or-none rule roles follows."
        ),
    )
    apparatus_settings: str | None = Field(
        default=None,
        description=(
            "Digest of the host-declared apparatus values the run's launch set (EvalRun.apparatus_settings) — how "
            "the measuring rig was set up, such as who sat in an adjudicator's seat. Its own component because one "
            "template is run at two such values to compare them, and those runs were measured on two rigs, not "
            "repeated on one. Always composable: no settings is a recorded level, so two runs that set none hash "
            "equal."
        ),
    )
    measure_definitions: dict[str, str] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "The definition digest of each measure the run's host declared when the run was launched, measure key "
            "-> digest (EvalRun.measure_definitions): what each of the host's measures counted when the run's "
            "values were read. Its own component because a host changes what a measure counts and keeps its key, "
            "and runs read under two definitions of one measure are not repeats of one condition. Kept as the map, "
            "as subject_state is, so a badge names WHICH measure moved. Additive: None where the run recorded none "
            "or an empty map (stored before runs recorded it, assembled without a launch, or a host with no measure "
            "of its own), and then left out of the key, which is what it was before the component existed."
        ),
    )
    scope: str | None = Field(
        default=None,
        description="Storage scope the run executed in, kept raw so a mismatch badges as a value.",
    )


# =============================================================================
# EvalRun — execution record
# =============================================================================


#: ``budget_stopped`` is a budget the run was launched under binding — its cost cap or its wall-clock
#: budget, ``EvalRun.budget_stop_reason`` says which: a designed stop that keeps what the run delivered,
#: never ``failed``.
#:
#: ``exhausted`` is the account-side twin of ``budget_stopped``: something every later cell would meet
#: gave out, outside both the harness and the candidate — the provider account paying for the run
#: refused a call (out of credit, or the key refused), or the provider does not serve the model the
#: run's candidate names (retired, or a model id it does not know). ``EvalRun.exhausted_because``
#: says which. The run stops, keeps what it delivered, names the cause as the reason it is short, and
#: is resumable once the account is funded or the model served.
EvalRunStatus = Literal["pending", "running", "completed", "failed", "cancelled", "budget_stopped", "exhausted"]

#: How the arms of one comparison shared time and provider capacity, recorded on each arm's run.
#:
#: - ``interleaved`` — every arm ran at once, its cells taken in turn with every other arm's case by case under one
#:   width shared by the whole launch, which loads the providers no more than one arm would alone, costs nothing and
#:   absorbs a provider's bad minute across every arm: the default.
#: - ``sequential`` — one arm ran after another, so no arm shared another's provider load.
#: - ``concurrent`` — every arm ran side by side at its own width, so the launch loaded its providers with every arm
#:   at once, and a provider's rationing could land on one arm more than another.
#:
#: When the arms ran is no part of what they measured: arms run minutes, hours or days apart are one experiment while
#: nothing that decides their result changed (owner, 2026-10-23). A launch of one arm records the schedule it was
#: launched under, which runs that one arm alone either way.
ArmSchedule = Literal["interleaved", "sequential", "concurrent"]

#: What a launch spends for, stated on the launch and recorded on every run it starts (``EvalRun.spend_mode``):
#:
#: - ``apparatus`` — testing the measurement itself (a template, a judge, a rig), held to the host's apparatus figures:
#:   what a launch that states nothing is.
#: - ``decision`` — a powered comparison whose result a decision rests on, launched with the owner's go.
#: - ``monitoring`` — a fixed suite re-run under a fixed apparatus by a schedule
#:   (:class:`~threetears.evals.schema.EvalSchedule`), held to the host's monitoring figures and its day cap. Only a
#:   schedule's tick launches in this mode: a hand launch stating it is refused.
SpendMode = Literal["apparatus", "decision", "monitoring"]

#: Every spend mode, in the order a spend read totals them.
SPEND_MODES: tuple[SpendMode, ...] = get_args(SpendMode)


class ScheduleStamp(EvalBaseModel, CoreShapeModel):
    """Which schedule, at which version, launched a run: recorded on the run and on its launch.

    A schedule's tick stamps it on the monitoring launch it makes, and a hand "run it now" of the schedule stamps it on
    its apparatus launch too, so a run says what declared it whichever mode it ran in (``EvalRun.spend_mode`` tells
    the two apart). Never part of a run's identity or its context key.
    """

    model_config = ConfigDict(frozen=True)

    schedule_id: str = Field(min_length=1, description="The schedule's id (`EvalSchedule.id`).")
    version: int = Field(ge=1, description="The schedule's version when it launched the run; an edit mints the next.")
    fire_id: str | None = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
        description="The tick's fire that launched it (`EvalScheduleFire.id`); None for a hand launch of the schedule.",
    )


#: Statuses a run can still leave under its own power — it is either queued or
#: executing, and something in-process is expected to write its terminal status.
#: Derived by subtraction in :data:`TERMINAL_RUN_STATUSES` so a new status added
#: to the Literal above lands on the terminal side by default: forgetting to
#: classify a new *terminal* status is harmless, while forgetting to classify a
#: new *non-terminal* one would make reclaim skip it silently.
NON_TERMINAL_RUN_STATUSES: frozenset[str] = frozenset({"pending", "running"})

#: Every status a run can carry, derived from the Literal above rather than
#: restated. Named because the read surfaces validate a caller's ``status``
#: filter against it (:func:`~threetears.evals.kernel.status_filter.validate_status_filter`,
#: and :func:`~threetears.evals.kernel.status_filter.normalize_status_filter` through it) and a
#: hand-copied tuple over there would drift the moment a status is added —
#: silently, and in the direction that refuses a real status.
RUN_STATUSES: frozenset[str] = frozenset(get_args(EvalRunStatus))

#: Statuses from which a run never moves again.
TERMINAL_RUN_STATUSES: frozenset[str] = RUN_STATUSES - NON_TERMINAL_RUN_STATUSES

#: Whether a run's apparatus was set before the fact or found after it.
#:
#: * ``commissioned`` — a rig was chosen and the observations were gathered under it: the launch
#:   path stamps this on every run it starts, because a launch is exactly the act of fixing a rig and
#:   measuring against it.
#: * ``witnessed`` — nothing set the apparatus; the host observed traffic it did not control (a real
#:   user's session, captured afterwards) and recorded the apparatus it found.
#:
#: The difference between an experiment and a log. Cells never pool across it
#: (:func:`~threetears.evals.analysis.cells.pool_observations`), and the same two words are what a
#: campaign declares it held (:attr:`~threetears.evals.kernel.declaration.ControlDeclaration.apparatus`),
#: so a declaration and the runs it governs are compared value for value rather than through a
#: translation table.
ApparatusProvenance = Literal["commissioned", "witnessed"]

#: How a run arrived at one of its resolved role models. ``chosen`` means the launch
#: named it and re-running with the same arguments pins the same model; ``inherited``
#: means the role default supplied it, so the same launch arguments would pick up
#: whatever that default has since become. Once the model is stored resolved, this is
#: the only thing that still distinguishes the two.
#:
#: An open vocabulary, its values this build knows registered in :data:`MODEL_ROLE_ORIGINS`: a value a newer minor added
#: is read from a document that minor wrote, and every reader that branches on it names it rather than folding it into a
#: value it knows (:mod:`~threetears.evals.schema.versioning`).
ModelRoleOrigin = str

#: A value of :data:`ModelRoleOrigin` this build knows, as a type: what a caller names (an action's argument, a
#: filter) and what this build writes, refused outside the set as any ``Literal`` is. A stored field reads
#: the open :data:`ModelRoleOrigin` instead.
KnownModelRoleOrigin = Literal["chosen", "inherited"]

#: The values of :data:`ModelRoleOrigin` this build knows, in the order its readers list them.
MODEL_ROLE_ORIGINS: Final[tuple[str, ...]] = get_args(KnownModelRoleOrigin)

#: The type of a stored field carrying a judge config origin: one of :data:`MODEL_ROLE_ORIGINS`, or, on the stored read
#: of a newer minor's document, a value that minor added.
StoredModelRoleOrigin = Annotated[ModelRoleOrigin, known_unless_newer_minor("judge config origin", MODEL_ROLE_ORIGINS)]

#: How a run arrived at one of its resolved role MODELS — :data:`ModelRoleOrigin`'s two values plus
#: ``alternate``: the launch named no judge, and the host's alternate judge
#: (:attr:`~threetears.evals.run.LaunchSettings.judge_alternate_model`) scored, because the judge role's
#: default was one of the launch's candidates (:func:`~threetears.evals.run.resolve_judge_pin`). Its own
#: literal because only a role model can be stepped off: a judge config's origin
#: (``judge_config_provenance``) is chosen or inherited and nothing else. Re-running the same launch
#: arguments picks the alternate setting as it then stands, and only while the role default is still a
#: candidate. Recorded from what the launch can see — no pin named, and the judge equal to the alternate
#: setting — so a host whose alternate is set to the role default itself records ``alternate`` for that
#: model too: the two settings named one model, and either reproduces it.
#:
#: An open vocabulary, its values this build knows registered in :data:`ROLE_MODEL_ORIGINS`: a value a newer minor added
#: is read from a document that minor wrote, and every reader that branches on it names it rather than folding it into a
#: value it knows (:mod:`~threetears.evals.schema.versioning`).
RoleModelOrigin = str

#: A value of :data:`RoleModelOrigin` this build knows, as a type: what a caller names (an action's argument, a
#: filter) and what this build writes, refused outside the set as any ``Literal`` is. A stored field reads
#: the open :data:`RoleModelOrigin` instead.
KnownRoleModelOrigin = Literal["chosen", "inherited", "alternate"]

#: The values of :data:`RoleModelOrigin` this build knows, in the order its readers list them.
ROLE_MODEL_ORIGINS: Final[tuple[str, ...]] = get_args(KnownRoleModelOrigin)

#: The type of a stored field carrying a role model origin: one of :data:`ROLE_MODEL_ORIGINS`, or, on the stored read of
#: a newer minor's document, a value that minor added.
StoredRoleModelOrigin = Annotated[RoleModelOrigin, known_unless_newer_minor("role model origin", ROLE_MODEL_ORIGINS)]

#: How a run arrived at the spend ceiling it ran under. Deliberately NOT
#: :data:`ModelRoleOrigin`: that literal's two values cannot express the third state this
#: cascade really has — a run can be bounded by nothing at all.
#:
#: * ``chosen`` — the launch passed ``max_cost_usd``, at or below the host's ceiling (a launch may
#:   only lower it, :func:`~threetears.evals.run.ceilings.refuse_raised_ceiling`), so re-launching
#:   with the same arguments runs under the same ceiling while the host's stays at or above it.
#: * ``inherited`` — the launch passed nothing and the host's configured default
#:   (``LaunchSettings.max_cost_usd``) supplied it, so the same launch arguments run under
#:   whatever that setting has since become. This is the one that moves under a run's feet, and
#:   it is the common case.
#: * ``uncapped`` — the host's ceiling enforcement is off (``LaunchSettings.enforcement_enabled``),
#:   so nothing bounded this run whatever the cascade would otherwise have resolved. Recorded
#:   rather than left blank because ``max_cost_usd`` is null both for an uncapped run and for a run
#:   whose writer recorded no ceiling, and those are not the same fact.
#:
#: ``None`` = the run's writer recorded no ceiling (a run assembled without the launch, which is
#: where the cascade resolves).
#:
#: **The bullets above are written in cost, and the type is not cost-only.** It also annotates
#: :attr:`EvalRun.max_metered_calls_origin` and is the single return of
#: :func:`~threetears.evals.run.ceilings.resolve_ceiling_origin`, whose module says none of that
#: resolution is currency-specific. Read each bullet with the currency swapped and it stays
#: true: the launch argument becomes ``max_metered_calls`` and the setting
#: ``LaunchSettings.max_metered_calls``, and ``uncapped`` comes off the same enforcement flag
#: both ceilings share. The name is cost's because cost came first.
#:
#: An open vocabulary, its values this build knows registered in :data:`COST_CAP_ORIGINS`: a value a newer minor added
#: is read from a document that minor wrote, and every reader that branches on it names it rather than folding it into a
#: value it knows (:mod:`~threetears.evals.schema.versioning`).
CostCapOrigin = str

#: A value of :data:`CostCapOrigin` this build knows, as a type: what a caller names (an action's argument, a
#: filter) and what this build writes, refused outside the set as any ``Literal`` is. A stored field reads
#: the open :data:`CostCapOrigin` instead.
KnownCostCapOrigin = Literal["chosen", "inherited", "uncapped"]

#: The values of :data:`CostCapOrigin` this build knows, in the order its readers list them.
COST_CAP_ORIGINS: Final[tuple[str, ...]] = get_args(KnownCostCapOrigin)

#: The type of a stored field carrying a cost cap origin: one of :data:`COST_CAP_ORIGINS`, or, on the stored read of a
#: newer minor's document, a value that minor added.
StoredCostCapOrigin = Annotated[CostCapOrigin, known_unless_newer_minor("cost cap origin", COST_CAP_ORIGINS)]

#: Which tier supplied a run's metered-call ceiling (:attr:`EvalRun.max_metered_calls_origin`): the
#: three :data:`CostCapOrigin` tiers, read with the currency swapped, and one more —
#: ``none_declared``, a host declaring it has no metered tools (``LaunchSettings.max_metered_calls``
#: of ``None``). That run records a ceiling of ``0``: no metered call may happen, and one that does
#: contradicts the host's declaration and is refused and counted. Distinct from ``uncapped``, which
#: is a host with metered tools whose enforcement is off.
#:
#: An open vocabulary, its values this build knows registered in :data:`METERED_CALL_ORIGINS`: a value a newer minor
#: added is read from a document that minor wrote, and every reader that branches on it names it rather than folding it
#: into a value it knows (:mod:`~threetears.evals.schema.versioning`).
MeteredCallOrigin = str

#: A value of :data:`MeteredCallOrigin` this build knows, as a type: what a caller names (an action's argument, a
#: filter) and what this build writes, refused outside the set as any ``Literal`` is. A stored field reads
#: the open :data:`MeteredCallOrigin` instead.
KnownMeteredCallOrigin = Literal["chosen", "inherited", "uncapped", "none_declared"]

#: The values of :data:`MeteredCallOrigin` this build knows, in the order its readers list them.
METERED_CALL_ORIGINS: Final[tuple[str, ...]] = get_args(KnownMeteredCallOrigin)

#: The type of a stored field carrying a metered call origin: one of :data:`METERED_CALL_ORIGINS`, or, on the stored
#: read of a newer minor's document, a value that minor added.
StoredMeteredCallOrigin = Annotated[
    MeteredCallOrigin, known_unless_newer_minor("metered call origin", METERED_CALL_ORIGINS)
]

#: Where a run's per-cell deadline came from (:attr:`EvalRun.cell_timeout_s_origin`): ``launch`` — the launch
#: named it (``cell_timeout_s``), within the host's ceiling; ``kind`` — the kind's launcher wired its own
#: (``KindWiring.cell_timeout_s``); ``default`` — neither did, so the engine's ``DEFAULT_CELL_TIMEOUT_S`` held.
#:
#: An open vocabulary, its values this build knows registered in :data:`CELL_TIMEOUT_ORIGINS`: a value a newer minor
#: added is read from a document that minor wrote, and every reader that branches on it names it rather than folding it
#: into a value it knows (:mod:`~threetears.evals.schema.versioning`).
CellTimeoutOrigin = str

#: A value of :data:`CellTimeoutOrigin` this build knows, as a type: what a caller names (an action's argument, a
#: filter) and what this build writes, refused outside the set as any ``Literal`` is. A stored field reads
#: the open :data:`CellTimeoutOrigin` instead.
KnownCellTimeoutOrigin = Literal["launch", "kind", "default"]

#: The values of :data:`CellTimeoutOrigin` this build knows, in the order its readers list them.
CELL_TIMEOUT_ORIGINS: Final[tuple[str, ...]] = get_args(KnownCellTimeoutOrigin)

#: The type of a stored field carrying a cell timeout origin: one of :data:`CELL_TIMEOUT_ORIGINS`, or, on the stored
#: read of a newer minor's document, a value that minor added.
StoredCellTimeoutOrigin = Annotated[
    CellTimeoutOrigin, known_unless_newer_minor("cell timeout origin", CELL_TIMEOUT_ORIGINS)
]


#: Why a run the job manager filed ``failed`` failed, when the failure is one a reader acts on by kind
#: (:attr:`EvalRun.failed_because`): ``nothing_measured`` — every cell was excluded for a fault the harness recorded on
#: it (a provider that declined every call, a candidate that could not be built), so the run measured nothing
#: (:class:`~threetears.evals.run.NothingMeasuredError`). A run that failed for any other reason records none.
#:
#: An open vocabulary, its values this build knows registered in :data:`FAILED_BECAUSE`: a value a newer minor added is
#: read from a document that minor wrote, and every reader that branches on it names it rather than folding it into a
#: value it knows (:mod:`~threetears.evals.schema.versioning`).
FailedBecause = str

#: A value of :data:`FailedBecause` this build knows, as a type: what this build writes.
KnownFailedBecause = Literal["nothing_measured"]

#: The values of :data:`FailedBecause` this build knows.
FAILED_BECAUSE: Final[tuple[str, ...]] = get_args(KnownFailedBecause)

#: The type of the stored field: one of :data:`FAILED_BECAUSE`, or, on the stored read of a newer minor's document, a
#: value that minor added.
StoredFailedBecause = Annotated[FailedBecause, known_unless_newer_minor("failed-because reason", FAILED_BECAUSE)]

#: Why a run the job manager filed ``exhausted`` stopped (:attr:`EvalRun.exhausted_because`): ``account_refused`` —
#: the provider refused the account paying for the run (:class:`~threetears.evals.run.AccountExhaustedError`);
#: ``model_unserved`` — the provider does not serve the model the run's candidate names
#: (:class:`~threetears.evals.run.ModelUnservedError`). Either is resumable once its cause is cleared.
#:
#: An open vocabulary, its values this build knows registered in :data:`EXHAUSTED_BECAUSE`, read as
#: :data:`FailedBecause` is: a reader that branches on it names a value a newer minor added rather than folding it
#: into one it knows.
ExhaustedBecause = str

#: A value of :data:`ExhaustedBecause` this build knows, as a type: what this build writes.
KnownExhaustedBecause = Literal["account_refused", "model_unserved"]

#: The values of :data:`ExhaustedBecause` this build knows.
EXHAUSTED_BECAUSE: Final[tuple[str, ...]] = get_args(KnownExhaustedBecause)

#: The type of the stored field: one of :data:`EXHAUSTED_BECAUSE`, or, on the stored read of a newer minor's document,
#: a value that minor added.
StoredExhaustedBecause = Annotated[
    ExhaustedBecause, known_unless_newer_minor("exhausted-because reason", EXHAUSTED_BECAUSE)
]


def scored_dim_ids(rubric_dim_names: list[str], judged_artifact: JudgedArtifact) -> list[str]:
    """Every dim a judged cell of this kind is scored on, in the order the judge phase calls them.

    A conversation is scored on the two reserved dual-score axes and then the rubric. A document has
    no turns for the transcript axis to read and no goal for the outcome axis to have reached, so it
    is scored on the rubric alone — and a launch that attributed those axes a judge would record a
    judge for a question nobody asked. One rule, here, for the launch that attributes judges, the
    judge phase that asks them and the re-judge that asks again.

    :param rubric_dim_names: The template's rubric dim names, in template order.
    :param judged_artifact: What the kind's judge reads (:class:`JudgedArtifact`).
    :return: The dim ids, reserved axes first for a conversation; empty for an unjudged kind.
    """
    if judged_artifact is JudgedArtifact.UNJUDGED:
        return []
    axes = [TRANSCRIPT_DIM_ID, OUTCOME_DIM_ID] if judged_artifact is JudgedArtifact.TRANSCRIPT else []
    return [*axes, *rubric_dim_names]


def resolve_effective_judges(
    dim_ids: list[str],
    judge_config_for_dim: Callable[[str], JudgeConfig | None],
    judge_pin: str,
) -> dict[str, str]:
    """Apply the judge-model cascade to name the model that scores each dim.

    The cascade is ``EVAL_JUDGE`` role default < run-level pin < per-dim
    ``JudgeConfig.model``. The role default is already collapsed into ``judge_pin``
    by the time a run records anything, so only the last two steps appear here.

    Complete rather than sparse — every dim gets an entry, not only the ones that
    overrode the pin — so a reader can answer "which models scored this run" from
    the result alone without re-deriving the cascade against ``judge_model``.

    :param dim_ids: The dims to attribute, from :func:`scored_dim_ids`.
    :param judge_config_for_dim: Resolves a dim id to the governing config, or
        ``None``. Injected so the launch path can pass the same frozen config
        load it built the judge service from, without reaching for storage
        here.
    :param judge_pin: The run's resolved run-level judge, used wherever no config
        names a model.
    :return: ``{dim_id: resolved_model}`` over exactly ``dim_ids``.
    """
    effective = {}
    for dim_id in dim_ids:
        config = judge_config_for_dim(dim_id)
        effective[dim_id] = config.model if config is not None and config.model else judge_pin
    return effective


#: Which observation a :class:`RunCompleteness` was counted from. ``run_loop`` is the
#: loop's own tally, the only one that can see a cell that ran and failed to persist;
#: ``stored_results`` is what a later process can reconstruct after the one executing
#: the run died with its tally. They are not interchangeable and the record says which,
#: because a reconstruction's *attribution* of the shortfall is weaker than its total.
class VariationCounts(EvalDocumentModel, CoreShapeModel):
    """How many test cases a launch asked generation for, and how many it froze.

    Generation may legitimately return fewer cases than asked — a ``sample`` or ``enum``
    axis has only so many values, and the Cartesian product of the axes may be smaller
    than the request — so a short case set is not a fault. It is a fact about the run's
    denominator that nothing else on the document records: ``test_case_ids`` says how many
    cases there are, never how many were wanted. ``None`` on a run that reused the
    template's stored cases instead of generating (``n_variations=0``), where nothing was
    requested.
    """

    requested: int = Field(ge=1, description="The n_variations the launch asked generation for.")
    kept: int = Field(ge=0, description="Cases frozen onto the run — reused plus newly minted.")
    reused: int = Field(
        ge=0,
        description="Of the kept cases, how many were already stored for this template with the same variation params.",
    )
    variation_model: str | None = Field(
        default=None,
        description=(
            "RESOLVED model that wrote the values of the template's llm-generated variation axes, as the client "
            "that made the calls named it; None when no axis is llm-generated, so no model wrote any case. "
            "Provenance of the stimulus, not a measurement condition: the cases it wrote are what the candidate "
            "faced, each a case of its own id in `test_case_ids`, and a case set is no condition (runs over other "
            "cases pool as more cases), so it enters no identity. Its calls run before the run starts and are "
            "outside the run's cost cap and metered-call ceiling."
        ),
    )

    @property
    def short(self) -> bool:
        """Whether the run holds fewer cases than the launch asked for."""
        return self.kept < self.requested


#: Where a run's completeness counts were taken: the run loop's own tally, or the results in storage
#: (:attr:`RunCompleteness.counted_from`).
CompletenessSource = Literal["run_loop", "stored_results"]


class RunCompleteness(EvalDocumentModel, CoreShapeModel):
    """How much of its matrix a run actually delivered.

    A run whose status says ``completed`` while three of its twelve cells never
    reached storage presents its pass^k on a denominator its siblings do not
    share, and nothing on the record says so — the numbers stay comparable-looking
    while having stopped being comparable. This is the field that says so.

    **Counts only.** ``degraded`` and :attr:`measured_cells` are computed from
    them rather than stored, for the reason
    :class:`~threetears.evals.kernel.result_condition.ResultCondition` gives: a derivation
    written into a document becomes indistinguishable from an observation the next
    time the document is saved, and then a change to the rule silently disagrees
    with every row already written under the old one.

    **Written on every terminal run**, whatever stopped it — a completed matrix,
    an operator's cancel, the per-run cost cap, the job timeout, a harness failure,
    a cancel that landed while the job was still queued for a slot, or a hard kill
    reclaimed by a later process. That is the point: a run that produced fewer
    cells than intended is badged on its *denominator*, never on the cause, because
    a badge keyed on cause has to enumerate causes and misses the next one — which
    is why the write is derived from whether the run's work function ever started
    rather than requested at each terminal branch.

    Absence on a terminal run therefore means every attempt to write the record was
    refused, which is rare and loud in the log (``eval.completeness … NOT recorded``).
    Stating that case rather than claiming an absolute is deliberate: the write is
    retried and can still fail, and a guarantee the code keeps only nearly always is
    worse than an honest one, because it is the absent case that gets believed.

    Where the counts came from is not uniform, and :attr:`counted_from` says
    which — the loop's own tally, or a reconstruction from what reached storage,
    which sees strictly less.
    """

    expected_cells: int = Field(
        ge=0,
        description=(
            "The matrix this run committed to at launch: ``len(test_case_ids) × k_runs`` at its one "
            "candidate model, computed from the RUN document rather than from the test-case list the "
            "loop was handed. Those two can disagree — the loop counts what it was given, the "
            "run states what it promised — and taking the denominator from the run is what makes "
            "such a disagreement visible instead of internally consistent."
        ),
    )
    produced_cells: int = Field(
        ge=0,
        description=(
            "Cells the loop actually executed and produced a result for. Below ``expected_cells`` "
            "means the run was launched against fewer cases than it recorded; equal to it is the "
            "normal case, since the loop is total over whatever matrix it was handed. **Above it "
            "is the mirror disagreement and is not folded into the shortfall**: the run delivered "
            "everything it promised, so it is not degraded, but the surplus cells were never part "
            "of what it committed to and no rate here is computed over them. Only the "
            "``produced <= expected`` side sums cleanly into the disclosure's causes; the surplus "
            "case is visible as the gap between these two counts and nowhere else."
        ),
    )
    persisted_cells: int = Field(
        ge=0,
        description=(
            "Cells whose write landed. The storage layer reports a failed write by returning "
            "False rather than raising, so a cell can run, produce a result, and leave no row — "
            "which is the one shortfall no count of rows in storage can ever detect, because the "
            "row is not there to count. That is why this record is stored rather than derived at "
            "read time."
        ),
    )
    infra_excluded_cells: int = Field(
        ge=0,
        description=(
            "Persisted cells a harness failure removed from the aggregates (factory, simulator, "
            "delivery, judge, a cell timeout charged to the rig). Counted apart from candidate failures on purpose: a "
            "candidate that failed is a real measurement scored as a hard fail and belongs in the "
            "denominator, while an infra exclusion shortens it. Both look like 'a cell that did "
            "not go well' and only one of them costs the run comparability."
        ),
    )

    counted_from: CompletenessSource = Field(
        description=(
            "Where the counts above were taken. ``run_loop`` is the run's own in-process tally — the "
            "cells its loop executed, which is the only observation that can see a cell whose write was "
            "refused. It covers a run whose loop never ran at all (a cancel that landed while the job was "
            "still queued for a slot): zero executed cells is that tally, not a reconstruction of one, and "
            "the distinction this field draws is loop-side truth versus storage-side inference rather than "
            "how far the loop got. "
            "``stored_results`` is a reconstruction, made when a process died mid-run and a later one "
            "reclaimed the document: the loop's tally died with it, so the counts are read back from "
            "the results that reached storage and a cell that ran without persisting is indistinguishable "
            "from one that never ran — it lands in ``expected - produced`` rather than in "
            "``produced - persisted``. The total shortfall is right either way; its attribution is not. "
            "Required: each writer states which observation it counted from."
        ),
    )

    @property
    def measured_cells(self) -> int:
        """Cells that contributed a real observation — persisted, and not infra-excluded."""
        return self.persisted_cells - self.infra_excluded_cells

    @property
    def degraded(self) -> bool:
        """Whether this run delivered fewer measurements than the matrix it promised."""
        return self.measured_cells < self.expected_cells


#: A reasoning effort level, as the router's ``reasoning.effort`` takes it. ``none`` disables
#: reasoning, and a model whose reasoning is mandatory refuses it; which of the others a model
#: accepts is its own (the router lists each model's ``supported_efforts``).
#:
#: An open vocabulary, its values this build knows registered in :data:`REASONING_EFFORTS`: a value a newer minor added
#: is read from a document that minor wrote, and every reader that branches on it names it rather than folding it into a
#: value it knows (:mod:`~threetears.evals.schema.versioning`).
ReasoningEffort = str

#: A value of :data:`ReasoningEffort` this build knows, as a type: what a caller names (an action's argument, a
#: filter) and what this build writes, refused outside the set as any ``Literal`` is. A stored field reads
#: the open :data:`ReasoningEffort` instead.
KnownReasoningEffort = Literal["max", "xhigh", "high", "medium", "low", "minimal", "none"]

#: The values of :data:`ReasoningEffort` this build knows, in the order its readers list them.
REASONING_EFFORTS: Final[tuple[str, ...]] = get_args(KnownReasoningEffort)

#: The type of a stored field carrying a reasoning effort: one of :data:`REASONING_EFFORTS`, or, on the stored read of a
#: newer minor's document, a value that minor added.
StoredReasoningEffort = Annotated[ReasoningEffort, known_unless_newer_minor("reasoning effort", REASONING_EFFORTS)]


class ClientRequestSettings(EvalDocumentModel, CoreShapeModel):
    """Request parameters for one apparatus role's LLM call: what the engine ASKED for, or what a request was SENT with.

    Recorded because the same model can be asked two different ways, and the asking is part of
    the instrument: a reasoning judge asked to think hard thinks before it scores, one asked for
    nothing may not, and an output cap below what a reasoning model spends cuts its answer off.
    Two runs carrying the same ``judge_model`` were therefore NOT judged alike if these differ.

    **One shape, two facts, never confused.** The engine's own constants
    (:data:`threetears.evals.run.judge.JUDGE_REQUEST_SETTINGS` and the simulator's) are what a run
    ASKED its role's client for, and a run stamps them at launch on the fields named for that
    (``EvalRun.judge_asked_settings``, ``EvalRun.simulator_asked_settings``). What a request actually
    carried is a different fact, which only the client that built the request knows: a client may
    send the closest setting a model accepts in place of the one asked for, or drop one the model
    refuses. A client reports it per completion (the optional ``sent_settings`` member of
    :class:`~threetears.evals.schema.completion.CompletionResult`, read by
    :func:`~threetears.evals.schema.completion.sent_settings_of`), and the engine stores it on the
    fields named for it (``RubricScore.judge_sent_settings``, ``RoleUsage.sent_settings``, …), where
    ``None`` means the client did not say: unverified. Asked and sent are compared with ``==``.

    **Reasoning is asked for one way or the other, never both.** ``reasoning_effort`` is a level
    (an effort word), which is how the engine's own constants ask; ``reasoning_max_tokens`` is a
    budget in tokens, which some models take instead of a word. The engine never converts one into
    the other; a client that sends a model one in place of the other (the shipped adapter, in
    :mod:`threetears.evals.providers`, maps either onto the one a model takes by its share of
    ``max_tokens``) reports what it sent. A
    request carrying both would leave the provider to pick, and the record could not say which it
    did, so a settings value naming both is refused rather than given a precedence.
    """

    max_tokens: int = Field(gt=0, description="The output cap: asked for, or as the request carried it.")
    reasoning_max_tokens: int | None = Field(
        default=None,
        gt=0,
        description=(
            "The private-reasoning budget in tokens (Anthropic's `thinking.budget_tokens`, a router's "
            "`reasoning.max_tokens`), a share of `max_tokens`. None, with `reasoning_effort` also None, = no "
            "reasoning parameter, so the provider's default applies: a recorded level, not an absence. Never set "
            "beside `reasoning_effort`."
        ),
    )
    reasoning_effort: StoredReasoningEffort | None = Field(
        default=None,
        description=(
            "The reasoning effort word (a provider's `reasoning_effort`, `output_config.effort` or `reasoning.effort`): "
            "a level, not a token bound, so `max_tokens` stays the only hard stop. None = no effort word. Never set "
            "beside `reasoning_max_tokens`."
        ),
    )

    strict_output: bool = Field(
        default=False,
        description=(
            "Whether the request enforces every parameter it carries: a strict `response_format` a direct provider "
            "refuses rather than ignores, or a router's `provider.require_parameters`, so only an endpoint honouring "
            "every parameter may answer. Asked, it is what the engine wants enforced; sent, it is what the request "
            "actually enforced (False for a request resent without enforcement). False = no enforcement."
        ),
    )
    unsent_reasoning_max_tokens: int | None = Field(
        default=None,
        gt=0,
        description=(
            "Sent settings only: the reasoning budget the client was asked for that the request could not carry as a "
            "budget (OpenAI's chat completions take effort words only, or the model refused a budget), so it went as "
            "`reasoning_effort` or as no reasoning parameter. None = no budget was asked, or it went as one (or the "
            "client did not say). Never set beside `reasoning_max_tokens`, and never on asked settings."
        ),
    )

    @model_validator(mode="after")
    def _one_way_to_ask_for_reasoning(self) -> Self:
        """Refuse a settings value that asks for reasoning both by a token budget and by an effort level.

        :return: The settings, unchanged.
        :raises ValueError: Both ``reasoning_max_tokens`` and ``reasoning_effort`` are set, or a budget is named both as
            sent and as unsent.
        """
        if self.reasoning_max_tokens is not None and self.reasoning_effort is not None:
            raise ValueError(
                "reasoning is asked for by a token budget (reasoning_max_tokens) or by an effort level "
                "(reasoning_effort), not both: the provider would pick one and the record could not say which"
            )
        if self.reasoning_max_tokens is not None and self.unsent_reasoning_max_tokens is not None:
            raise ValueError(
                "a request that carried a reasoning budget (reasoning_max_tokens) left none unsent "
                "(unsent_reasoning_max_tokens): name one or the other"
            )
        return self


def request_settings_order(settings: ClientRequestSettings) -> str:
    """The canonical form two request settings values are told apart and ordered by: their JSON, keys sorted.

    What a set of sent settings (``RoleUsage.sent_settings``) is deduplicated and sorted on, since a settings value
    is a model and not hashable, and its fields have no natural order of their own.

    :param settings: The settings.
    :return: Its canonical JSON.
    """
    return json.dumps(settings.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))


def request_settings_words(settings: ClientRequestSettings) -> str:
    """Request settings as one brace-wrapped phrase a sentence can quote: the cap, the reasoning parameter, enforcement.

    The one rendering every disclosure and tier sentence uses, so asked and sent read alike wherever both appear:
    ``{max_tokens=10240, reasoning_effort=high, strict}``. No reasoning parameter is said as such (the provider's
    default applied), and ``strict`` / ``not strict`` is always stated, since an enforced and an unenforced request are
    two requests.

    :param settings: The settings.
    :return: The phrase.
    """
    parts = [f"max_tokens={settings.max_tokens}"]
    if settings.reasoning_effort is not None:
        parts.append(f"reasoning_effort={settings.reasoning_effort}")
    elif settings.reasoning_max_tokens is not None:
        parts.append(f"reasoning_max_tokens={settings.reasoning_max_tokens}")
    else:
        parts.append("no reasoning parameter")
    if settings.unsent_reasoning_max_tokens is not None:
        parts.append(f"reasoning budget {settings.unsent_reasoning_max_tokens} not sendable")
    parts.append("strict" if settings.strict_output else "not strict")
    return "{" + ", ".join(parts) + "}"


def sent_settings_phrase(settings: ClientRequestSettings | None) -> str:
    """A judge's sent settings as the clause a sentence naming the judge carries.

    :param settings: What its calls were sent with (``None`` = unverified).
    :return: ``"sent {...}"`` (:func:`request_settings_words`), or ``"request settings
        unconfirmed"`` when its client did not report them.
    """
    return "request settings unconfirmed" if settings is None else f"sent {request_settings_words(settings)}"


#: Repeats per (case, model) a launch uses when the caller names none: one observation per case cannot
#: tell a setting from the model's own variance. Every launch entrypoint
#: defaults to this; ``EvalRun.k_runs`` has no default of its own, so whoever writes a run states it.
DEFAULT_LAUNCH_K_RUNS = 3


class RunDisclosure(EvalDocumentModel, CoreShapeModel):
    """What the launching host discloses about the launch a run came from: the machine, its load, how it measures.

    Stated by the host (``LaunchHost.run_disclosure``), stamped on every run the launch starts whatever its kind, and
    carried as it was stated through the analysis bundle (``RunApparatus.run_disclosure``) and the report input to
    ``campaign_overview``, where the analyst reads it. **A disclosure, never a coordinate**: nothing in the engine reads
    a value of it to decide anything, so it is in no identity, context key, variant key, cell, confound list or
    apparatus class, and two runs that disclose different machines or loads are still one cell (a host owner's ruling:
    machine identity is apparatus with no rig coordinate). A host that wants a value to group or split runs declares
    it as a sweepable instead.

    Unlike ``host_payload``, which the engine never reads, this is read, and only to be shown.
    """

    values: dict[str, str | int | float | bool] = Field(
        default_factory=dict,
        description=(
            "Each disclosed value by the host's own name for it, a word, a count or a reading, never a structure: the machine the launch ran on, its one-minute load "
            "as the launch began, the host's build. Printed as given, never compared."
        ),
    )
    statements: list[str] = Field(
        default_factory=list,
        description=(
            "What the host states about how the run was measured, each a sentence in the host's words, such as how "
            "latency is taken and when it is valid. Carried verbatim to the analyst, never parsed."
        ),
    )

    @field_validator("values")
    @classmethod
    def _named(cls, values: dict[str, str | int | float | bool]) -> dict[str, str | int | float | bool]:
        """Refuse a value disclosed under a blank name, which no reader could cite."""
        if blank := [name for name in values if not name.strip()]:
            raise ValueError(f"a disclosed value needs a name; {len(blank)} have a blank one")
        return values

    @field_validator("statements")
    @classmethod
    def _stated(cls, statements: list[str]) -> list[str]:
        """Refuse a blank statement, which says nothing."""
        if any(not statement.strip() for statement in statements):
            raise ValueError("a disclosed statement is a sentence; a blank one says nothing")
        return statements


#: The merit axes a declaration may name, defined here because ``kernel.metrics`` imports this module, which
#: binds :data:`~threetears.evals.kernel.metrics.MeritAxis` to this same object.
DeclaredMeritAxis = Literal["quality", "cost", "latency", "reliability"]


class MeasureDeclaration(EvalBaseModel, CoreShapeModel):
    """How the launching host declared one of its own measures to be read, frozen onto the run it launched.

    The reading-side half of a :class:`~threetears.evals.kernel.metrics.MetricDescriptor`: which way is better,
    the merit axis it serves, whether it is a guardrail, its margin and its range. A host builds these in code, and
    the quick path builds them from ``grader(..., margin=, range=, guard=)``, so a later reader's host may declare
    them differently, or not at all. A comparison of stored runs is read on what the runs were launched under
    (:attr:`EvalRun.declared_measures`), never on whoever reads it.
    """

    higher_is_better: bool | None = None
    merit_axis: DeclaredMeritAxis | None = None
    guardrail: bool = False
    materiality_threshold: float | None = None
    value_range: tuple[float, float] | None = None


#: The most labels one run carries, and the longest a label may be (#648). A label is a short name for a run, not
#: a note about it: a sentence belongs in a campaign's insight or a report.
RUN_LABELS_MAX = 16
RUN_LABEL_MAX_LENGTH = 64


def run_label_problem(label: str) -> str | None:
    """Why ``label`` cannot name a run, or None when it can.

    :param label: A candidate label, as given.
    :return: The reason, as a clause, or None.
    """
    if not label.strip():
        return "is blank"
    if label != label.strip():
        return "has leading or trailing whitespace"
    if len(label) > RUN_LABEL_MAX_LENGTH:
        return f"is {len(label)} characters, longer than {RUN_LABEL_MAX_LENGTH}"
    return None


class MeasureRemeasure(EvalBaseModel, CoreShapeModel):
    """One re-measure of a run, recorded on the run it re-read (``threetears.evals.run.remeasure_run``).

    A re-measure reads the run's stored results again, from what each cell stored, under the host's current
    definition of every measure whose definition the run did not record or recorded otherwise. Nothing is
    interpolated: a stored value the host's reader cannot read again refuses the whole re-measure. This entry is the
    mark: a run that carries one joined the cell of the definitions it names by being read again, not by being
    launched under them.
    """

    remeasured_at: str = Field(default_factory=utc_now_iso)
    completed_at: str | None = Field(
        default=None,
        description=(
            "When the re-measure finished: every result written, then the run's measure_definitions moved to "
            "``now``. None = it began and has not finished (it is written on the run before any result is), so the "
            "run's results may hold values read under two definitions and the run pools with nothing until a "
            "re-measure finishes it."
        ),
    )
    was: dict[str, str] | None = Field(
        description=(
            "The run's measure_definitions before this re-measure, measure key -> digest. None = it recorded none."
        )
    )
    now: dict[str, str] = Field(description="Its measure_definitions after: the host's, when it was re-measured.")
    reread: list[str] = Field(
        default_factory=list,
        description=(
            "The measures whose stored values were read again, sorted. A measure whose definition moved and of which "
            "no result of the run held a value is not here: there was nothing to read again."
        ),
    )
    results_reread: int = Field(
        default=0,
        ge=0,
        description="How many of the run's results had a value read again, or the cut their claims are counted under "
        "recorded or moved.",
    )
    cuts_recorded: int = Field(
        default=0,
        ge=0,
        exclude_if=lambda count: count == 0,
        description="PROVISIONAL. How many results stored before their claim cut was recorded had it read off their "
        "trace, no count moved.",
    )
    recut: int = Field(
        default=0,
        ge=0,
        exclude_if=lambda count: count == 0,
        description="PROVISIONAL. How many results counted under a claim cut the host no longer declares current were "
        "re-cut through the host's re-cut and counted again under the new cut.",
    )


class MeasureAttestation(EvalBaseModel, CoreShapeModel):
    """A host's statement, after the fact, of the measure definitions a stored run ran under.

    Written by ``threetears.evals.run.attest_measure_definitions`` on a run that recorded none. It is the host's word
    and never the engine's guess: the host knows which revision of its reading code was live when the run was made.
    No result is touched. The run's ``measure_definitions`` then hold the attested map, and this entry is what tells
    it from a map the launch recorded.
    """

    attested_at: str = Field(default_factory=utc_now_iso)
    attested_by: str = Field(min_length=1, description="Who stated it, as the host names them: a person or a job.")
    definitions: dict[str, str] = Field(
        min_length=1, description="The definitions stated, measure key -> digest: the run's measure_definitions."
    )
    note: str | None = Field(default=None, description="Why the host knows, in its own words; None when it gave none.")


class ServedModelAttestation(EvalBaseModel, CoreShapeModel):
    """A host's statement, after the fact, of the model that answered a stored run's candidate calls whose responses
    named none.

    Written by the ``runs_attest`` action (coordinate ``served_model``) on a run some of whose candidate usage rows
    name no served model. It is the host's word and never the engine's guess: the id a run asked for
    (``RoleUsage.model``) is not evidence of what answered, and nothing else a silent run stores is. No row is
    touched: the rows stay as the responses left them, so a reading still tells a model a response named from one a
    host stated, and the identity disclosure stays true. A reading that pools by answering model (a campaign's cells,
    pass^k) reads the silent rows of the results named here THROUGH the statement, and says it was stated.
    """

    attested_at: str = Field(default_factory=utc_now_iso)
    attested_by: str = Field(min_length=1, description="Who stated it, as the host names them: a person or a job.")
    served_model: str = Field(
        min_length=1, description="The model stated as having answered the run's candidate calls that named none."
    )
    result_ids: list[str] = Field(
        min_length=1,
        description=(
            "The results whose candidate rows named no model when the statement was made, sorted: what it covers. A "
            "result written after it (a take-up) is not covered, and its silence stays a silence."
        ),
    )
    note: str | None = Field(default=None, description="Why the host knows, in its own words; None when it gave none.")


class RunLifetime(EvalBaseModel, CoreShapeModel):
    """One holding of a run by one process, from when it took the run up to how that holding ended.

    A run taken up again after its holding ended (lost, cancelled, stopped by its budget or its account) spans
    several holdings, and each is one entry of ``EvalRun.lifetimes``: who held it, under which lease epoch, what the
    host said about itself when the holding began (its labels: a deploy shows here, and is not drift), the cost cap
    it ran under, and how it ended. What the run carried when a holding ended — its ending's reason, its loss, its
    budget stops and its completeness — moves here when the run is taken up again, so the run itself only ever
    describes its current holding.

    ``status`` is ``running`` while the holding runs, and the status the run was written with once it ended: a
    holding that was lost reads ``cancelled``, with ``lost`` set, as the run did.

    :ivar holder: The process that held the run, or ``None`` when its record no longer named it.
    :ivar epoch: The lease epoch of the holding (``JobLease.epoch``).
    :ivar started_at: When the holding began: the run's creation for its first, the take-up for each later one.
    :ivar status: ``running`` while it runs; the status it ended with once it ended.
    :ivar ended_at: When it ended; ``None`` while it runs.
    :ivar reason: Why it ended, when something said: the cancellation's reason, the budget stop's, or the error an
        exhausted or failed holding recorded.
    :ivar lost: The loss, for a holding that was lost.
    :ivar budget_stops: The per-run ceilings that stopped it, for a holding they stopped; for one that ended exhausted,
        the cost cap's record of the cells it refused judging beside that stop.
    :ivar completeness: The run's completeness when it ended, over the whole matrix.
    :ivar cells_stored: The result rows stored for the run when it ended.
    :ivar spend_lower_bound: Whether what this holding spent is known only as a lower bound: a holding that was
        lost had cells in flight whose spend reached no row.
    :ivar labels: The subject's labels as the host captured them when the holding began.
    :ivar run_labels: The run's own labels when the holding began.
    :ivar max_cost_usd: The cost cap the holding ran under; ``None`` uncapped.
    :ivar template_edited_at: When the run's template was last edited, for a holding that began after an edit made
        after the run was created: an edit in nothing the run froze of it, which measures alike and is disclosed here
        rather than refused. ``None`` when the template was not edited since the run was created.
    :ivar goal_check_proof_rules: The goal-check proof rules (``GOAL_CHECK_PROOF_RULES``) the run's goal checks were
        proved under for this holding: the launch's, on the run's first holding, and the rules a take-up re-proved the
        run's own checks under, on each holding a take-up began. A take-up whose re-proof under newer rules matched
        the run's own proofs moves the run's ``goal_check_proof_rules`` forward to them, so a ``proven`` the launch
        recorded reads as proven again, and its lifetimes say which rules proved the checks in which holding.
        ``None`` when the run recorded no proofs, or the holding was recorded before holdings recorded their rules.
    """

    model_config = ConfigDict(frozen=True)

    holder: str | None = Field(
        default=None, description="The process that held the run; None when its record no longer named it."
    )
    epoch: int = Field(default=0, ge=0, description="The lease epoch of the holding (JobLease.epoch).")
    started_at: str = Field(min_length=1, description="When the holding began (ISO-8601, UTC).")
    status: EvalRunStatus = Field(
        default="running", description="running while the holding runs; the status it ended with once it ended."
    )
    ended_at: str | None = Field(default=None, description="When the holding ended; None while it runs.")
    reason: str | None = Field(
        default=None,
        description="Why it ended, when something said: a cancellation's, a budget stop's, or the error recorded.",
    )
    lost: JobLoss | None = Field(default=None, description="The loss, for a holding that was lost.")
    budget_stops: list[BudgetStop] | None = Field(
        default=None,
        description=(
            "The per-run ceilings that stopped the holding, for one they stopped; on a holding that ended exhausted, "
            "the cost cap's record of the cells whose judging it refused after the account or the model had stopped "
            "it, which is a count beside that stop, never the stop."
        ),
    )
    completeness: RunCompleteness | None = Field(
        default=None, description="The run's completeness when the holding ended, over the whole matrix."
    )
    cells_stored: int | None = Field(
        default=None, ge=0, description="The result rows stored for the run when the holding ended."
    )
    spend_lower_bound: bool = Field(
        default=False,
        description=(
            "Whether what this holding spent is known only as a lower bound: one that was lost had cells in flight "
            "whose spend reached no row."
        ),
    )
    labels: dict[str, str] = Field(
        default_factory=dict, description="The subject's labels as the host captured them when the holding began."
    )
    run_labels: list[str] = Field(default_factory=list, description="The run's own labels when the holding began.")
    max_cost_usd: float | None = Field(default=None, description="The cost cap the holding ran under; None uncapped.")
    template_edited_at: str | None = Field(
        default=None,
        description=(
            "When the run's template was last edited, for a holding that began after an edit made after the run was "
            "created — an edit in nothing the run froze of it, disclosed rather than refused; None when it was not."
        ),
    )
    goal_check_proof_rules: int | None = Field(
        default=None,
        ge=1,
        exclude_if=lambda value: value is None,
        description=(
            "The goal-check proof rules the run's goal checks were proved under for this holding: the launch's on "
            "the first holding, the rules a take-up re-proved them under on each later one. None when the run "
            "recorded no proofs, or the holding was recorded before holdings recorded their rules."
        ),
    )


def ended_lifetimes(
    lifetimes: Sequence[RunLifetime],
    *,
    status: EvalRunStatus,
    at: str,
    reason: str | None = None,
    lost: JobLoss | None = None,
    budget_stops: list[BudgetStop] | None = None,
    completeness: RunCompleteness | None = None,
    cells_stored: int | None = None,
) -> list[RunLifetime]:
    """A run's lifetimes with its open holding closed as the run ended: for a take-up, which records the holding
    that ended.

    A run's current holding, while it is recorded, is closed from the run's own ending by the run's model
    (``EvalRun.lifetimes``); a take-up of a run never taken up before builds the entry of the holding that ended and
    closes it here. Lifetimes with no open holding are returned as they are.

    :param lifetimes: The run's lifetimes.
    :param status: The status the run ended with.
    :param at: When it ended.
    :param reason: Why, when something said.
    :param lost: The loss, when it was lost.
    :param budget_stops: The per-run ceilings that stopped it.
    :param completeness: Its completeness when it ended.
    :param cells_stored: The result rows stored for the run, when the writer counted them; else the completeness's
        persisted cells.
    :return: The lifetimes, the last one closed when it was open.
    """
    if not lifetimes or lifetimes[-1].status != "running":
        return list(lifetimes)
    closed = lifetimes[-1].model_copy(
        update={
            "status": status,
            "ended_at": at,
            "reason": reason,
            "lost": lost,
            "budget_stops": budget_stops,
            "completeness": completeness,
            "cells_stored": cells_stored
            if cells_stored is not None
            else (completeness.persisted_cells if completeness is not None else None),
            # A lost holding's cells in flight left no row, so what it spent reached no record.
            "spend_lower_bound": lost is not None,
        }
    )
    return [*lifetimes[:-1], closed]


def run_ending_reason(run: EvalRun) -> str | None:
    """Why a run's holding ended, in the words its record gives: the loss's cause, the cancellation's or the budget
    stop's reason, or the error an exhausted or failed run recorded last.

    :param run: The run, ended.
    :return: The reason, or None when its record gives none.
    """
    if run.lost is not None:
        return run.lost.cause
    if (reason := run.cancellation_reason or run.budget_stop_reason) is not None:
        return reason
    return run.error_details[-1] if run.status in ("exhausted", "failed") and run.error_details else None


class EvalRun(CoreDocumentModel):
    """One execution of a template (or explicit test case set) against one candidate model.

    **A run is one arm.** It names exactly one ``candidate_model``, so a run read as "one arm at a
    set of models" is not a state any document can be in; a launch naming several models starts
    one run per model.

    ``test_case_ids`` is frozen at run start — even if new test cases are
    generated for the template after the run begins, this run scores against
    the exact set captured here.  That's the idempotency property that lets
    run-vs-run comparison subtract the same denominator.

    ``budget_stopped`` is a run a budget it was launched under stopped GRACEFULLY
    mid-flight, with its already-delivered results preserved: a per-run ceiling (the cost cap or the
    metered-call ceiling) that the recorded cells had reached, which stops new cells from starting while
    the running ones finish (``budget_stops`` holds the numbers), or the job's wall-clock budget (sized to the
    matrix), once it ran out. ``budget_stop_reason`` says which. That is an honest terminal
    outcome, not an infra failure, so it is its own status rather than ``failed``.
    """

    @property
    def elided_payload_paths(self) -> frozenset[str]:
        """Paths the read that produced this copy left out of ``host_payload``; empty when whole.

        A listing drops what its host declared in ``HostProfile.listing_elisions``. A reader that
        needs a dropped value refuses on a non-empty answer here rather than reading its absence
        as "never recorded" — which is what the missing key would otherwise look like.
        """
        return self._elided_payload_paths

    def note_elided_payload(self, paths: frozenset[str]) -> None:
        """Record that ``paths`` were left out of this copy's ``host_payload`` by the read.

        :param paths: Dotted paths relative to ``host_payload``.
        """
        self._elided_payload_paths = frozenset(paths)

    id: str = Field(default_factory=lambda: str(uuid.uuid7()))
    doc_type: Literal["eval_run"] = "eval_run"
    schema_version: CoreSchemaVersion = CORE_SCHEMA_VERSION
    scope_id: str = Field(min_length=1)

    # What runs
    template_id: str | None = Field(
        default=None,
        description=(
            "The template the run launched; for a witnessed run, the template its cells are judged against "
            "(`stamp_witnessed_judge`), None when it is unjudged. None on a commissioned run = ad-hoc, from explicit "
            "test_case_ids."
        ),
    )
    subject_snapshot: SubjectSnapshot = Field(
        description=(
            "Who was measured, in the engine's vocabulary: a required non-empty key, a separate reader-facing "
            "label, and the content-addressed levels of whatever components the host registered. The variant key "
            "is computed over these. Holds hashes, never component text."
        ),
    )
    host_payload: VerbatimObject = Field(
        default_factory=dict,
        description=(
            "The rich object the HOST needs and the engine must never read. Opaque in the same sense `host_id` is: "
            "nothing in the engine outside the host's own adapter may reach into it, and a gate says so. It "
            "exists because `subject_snapshot` structurally cannot carry a payload — it holds content hashes, so a "
            "run's retention stays bounded by its matrix rather than by what the candidate produced — while three "
            "host consumers need the object itself: the runner instantiates a live subject from it, the judge "
            "renders it into the scoring prompt, and the A/B comparison shows it to an operator."
        ),
    )
    # Private, so it is never serialized or stored: it describes how THIS copy was read, not the run.
    _elided_payload_paths: frozenset[str] = PrivateAttr(default_factory=frozenset)
    candidate_model: str = Field(
        min_length=1,
        description=(
            "The one model the candidate ran on. A run is one arm, so it names one model; a launch naming several "
            "starts one run per model."
        ),
    )
    k_runs: int = Field(ge=1, le=20)
    test_case_ids: list[str] = Field(min_length=1)
    apparatus_provenance: ApparatusProvenance = Field(
        description=(
            "How this run's apparatus came to be: `commissioned` = a rig was set and the observations were gathered "
            "under it (the launch path stamps it on every run it starts); `witnessed` = nothing set it, and the host "
            "recorded the apparatus it found on traffic it did not control (a captured session). Required, with no "
            "default: whoever writes a run is the only party that knows which it is, and a default would let a "
            "captured log read as an experiment. The analysis reads it per observation, and the two never share a cell."
        ),
    )
    variation_counts: VariationCounts | None = Field(
        default=None,
        description=(
            "Requested vs. frozen case counts when the launch generated its cases; None when it reused the "
            "template's stored cases. kept < requested means generation ran short of the request."
        ),
    )
    candidate_kind: str = Field(
        min_length=1,
        description=(
            "Which candidate kind this run launched — stamped at launch from the template's "
            "`candidate_kind`, the same field the launch dispatched on. Recorded on the run rather "
            "than read off its template because templates are store-mastered and editable, so a "
            "template lookup answers with today's kind rather than the one that ran. It is what "
            "tells a surface which apparatus the run HAD: a single-shot kind runs no simulated user, "
            "so its blank `simulator_model` means 'this kind has none'. Required: a run that cannot "
            "say which kind it measured cannot be read against any kind's contract."
        ),
    )

    # Optional
    judge_model: str | None = Field(
        default=None,
        description=(
            "RESOLVED model the rubric judge falls back to, captured at launch — the run-level pin "
            "a scored dimension uses when no JudgeConfig names its own. Resolved rather than "
            "as-passed for the reason given on ``simulator_model``: the launch parameter's None means "
            "'role default', so two runs that both stored None compared equal across a change to that "
            "default AND could not be reproduced once it moved. Whether the value was named or "
            "inherited is recorded separately, on ``model_role_provenance``. This is the model "
            "REQUESTED, not the scorer's identity: a provider-side floating alias "
            "(``~vendor/model-latest``) is resolved after the request leaves, so the model that "
            "answered is recorded per score as ``RubricScore.served_model``, and that is what "
            "apparatus comparison reads. None = the run is not judged: the runner refuses to execute a "
            "judged run that names no judge, or an unjudged run that names one."
        ),
    )
    model_role_provenance: dict[str, StoredRoleModelOrigin] | None = Field(
        default=None,
        description=(
            "How each pinned role model was arrived at, keyed by role (``candidate`` / ``judge`` / ``simulator``): "
            "``chosen`` = the launch named it, ``inherited`` = the role default supplied it, "
            "``alternate`` = the launch named no judge and the host's alternate judge scored in place of a "
            "role default that was one of the launch's candidates (see ``RoleModelOrigin``). Kept "
            "beside the resolved pins because resolution makes the two indistinguishable on the "
            "value alone, and they answer different questions — the resolved model says what ran, "
            "the origin says whether re-running today would pick the same one. Deliberately NOT "
            "hashed into any identity key: a run that named the default and a run that inherited it "
            "were measured under identical conditions, so splitting them would assert a difference "
            "that does not exist. ``candidate`` is the launch's naming of the candidate model (``chosen``) or its "
            "running at the kind's own default (``inherited``), which is what says whether a production-replicating "
            "cost was measured off the subject's model; a run whose writer recorded origins without it carries no "
            "``candidate`` key, read as not recorded. None = the run's writer recorded no origins; a missing role key = that "
            "role was not pinned on this run (or, for ``candidate``, not recorded)."
        ),
    )
    effective_judges: dict[DimName, str] | None = Field(
        default=None,
        description=(
            "The model each dim was REQUESTED from, ``{dim_id: resolved_model}``, captured at "
            "launch for EVERY dim the kind's judge scores (``scored_dim_ids``: the two reserved dual-score "
            "axes for a conversation, then each of the template's rubric dims) — not only the ones that "
            "overrode the pin. Complete rather "
            "than sparse so a reader can answer 'which models scored this run' from this field "
            "alone, without re-deriving the cascade against ``judge_model``. Exists because "
            "``judge_model`` names the run's PIN, and under the judge-model cascade (role default "
            "< run pin < per-dim ``JudgeConfig.model``) a dim whose config names a model is scored "
            "by that instead — so a run stamping one judge could have had its rubric scored by "
            "another, and two such runs differing only in that were reading as comparable. "
            "Knowable at launch because the launch's ``build_judge_service`` freezes each dim's config there, "
            "so the REQUEST drifts nothing mid-run — the model that answered can, when the value is "
            "a provider-side floating alias, and that is recorded per score as "
            "``RubricScore.served_model``. None = no per-dim attribution was recorded: the run pinned "
            "no judge, or its writer recorded none, and whether its dims diverged is then unknowable "
            "from the run alone."
        ),
    )
    rubric_scales: dict[DimName, RubricScale] = Field(
        description=(
            "How each template rubric dim was answered, ``{dim: 'ordinal' | 'pass_fail'}``, captured at "
            "launch from the template. A stored score carries its own scale; this is what names the "
            "scale of a dim no trial produced a score for (every answer 'can't tell'). Required, and "
            "``{}`` for a template with no rubric: a scale is never assumed."
        ),
    )

    def rubric_scale(self, dim: str) -> RubricScale:
        """The scale ``dim`` was judged on in this run.

        :raises ValueError: ``dim`` is not among the scales the run recorded.
        """
        if dim not in self.rubric_scales:
            raise ValueError(f"run {self.id} recorded no scale for rubric dim {dim!r}")
        return self.rubric_scales[dim]

    effective_judges_source: JudgeAttributionSource | None = Field(
        default=None,
        description=(
            "Whether ``effective_judges`` was captured at launch (``recorded``) or reconstructed "
            "afterwards from stored ``JudgeConfig`` records (``derived``). Kept beside the map "
            "rather than inferred from whether it is set, because the two are not interchangeable: only "
            "``recorded`` attribution is hashed into the context key. A reconstruction infers each "
            "dim's config from stored records as of the run's start — a strong inference, since "
            "configs supersede rather than replace, but not a record of what scored it: it cannot "
            "see a config authored and archived inside the run's own window, it resolves at the "
            "start instant rather than as the run progressed, and it is blind to a config "
            "hard-deleted rather than archived. A ``derived`` run therefore still reports its "
            "context as partial while displaying what the reconstruction found. None = no "
            "attribution of either kind."
        ),
    )
    judge_config_ids: dict[DimName, str] | None = Field(
        default=None,
        description=(
            "The ``JudgeConfig`` SET this run committed to, ``{dim_id: config_id}``, frozen at "
            "launch from the same config load that built the judge service. Sparse — a dim with no "
            "config has no key — which is safe because ``effective_judges`` records every scored "
            "dim beside it, so the dim set is never inferred from this map. Exists because the pin "
            "was previously in-memory and implicit: the set was reconstructible only after the fact "
            "from each result's ``judge_config_ids``, so a run whose results were lost, or which "
            "delivered none, could not say what judged it. ``None`` means no set was recorded: the "
            "run pinned no judge, or its writer recorded none. ``{}`` is NOT the same answer: it says no scored dim carried a config, so every "
            "dim ran on the judge's built-in default prompt — a real and stable measurement "
            "condition. **Never test this field for truthiness**; the two collapse and runs that "
            "genuinely agree stop pooling together."
        ),
    )
    judge_config_provenance: dict[DimName, StoredModelRoleOrigin] | None = Field(
        default=None,
        description=(
            "How each entry of ``judge_config_ids`` was arrived at, keyed by the same dim ids: "
            "``chosen`` = the launch named this config for this dim, ``inherited`` = the active-config "
            "lookup supplied it. Per-dim rather than one value for the run because a launch may name "
            "configs for some dims and leave the rest to the lookup, and a single ``chosen`` would "
            "then claim more than the launch said. Kept beside the resolved set for the reason "
            "``model_role_provenance`` is, and hashed into nothing for the same one: a dim whose "
            "config was named and a dim that inherited the identical config were measured under "
            "identical conditions. ``None`` = the run's writer recorded no origins."
        ),
    )
    overlays: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "The knobs this run's launch turned, as the kind's overlay model validated them — every field the "
            "model declares, defaults included, so a launch naming a default and one naming nothing record the "
            "same thing. Frozen at launch: the model is the kind's code and moves, so this is what the run "
            "actually ran at. The engine reads it only through the levers the kind's contract derives "
            "(``HostProfile.kinds``). Empty for a kind that declares no overlays."
        ),
    )
    apparatus_settings: dict[str, ApparatusSettingValue] = Field(
        default_factory=dict,
        description=(
            "The host-declared apparatus values this run's launch set — a setup value of the measuring rig the "
            "kind's launcher reads (an adjudicator's seat, a rules version), keyed by the apparatus dimension "
            "the host declares, so one template can be run at two of them and compared. Each is a launch "
            "argument the kind declares it honours (``LaunchableKind.apparatus_settings``). Hashed into the "
            "measurement context: two runs whose rig was set up differently are not repetitions of one "
            "condition. Empty when the launch set none, which is a level. Beside them, the engine's own "
            "``replicate`` (:data:`REPLICATE`): which set-up of its arm the run is, recorded by every launch, 1 "
            "unless the launch set the arm up again; the context leaves out a replicate of 1, so a first set-up "
            "keys as a run that recorded none."
        ),
    )
    declared_margins: dict[str, float] = Field(
        default_factory=dict,
        description=(
            "Margins the launch declared on core rate measures (``accuracy``), by measure, in the measure's units: "
            "the most two arms may differ on it and still be alike. A core measure's descriptor is the engine's and "
            "declares no margin, so a run-scoped one is how a comparison of runs can read `equivalent` on it; the "
            "analysis reads it only when every member run of the campaign declares the same margin, and each "
            "contrast tested against it names it (``FamilyComparison.margin_source`` `run`). Declared at launch, "
            "before any result, so it is chosen before the data is seen. Not part of the measurement context: a "
            "margin changes how a difference is read, not what was measured. Empty when the launch declared none, "
            "and on a run its host assembled without a launch, which then reads as declaring none."
        ),
    )
    declared_measures: dict[str, MeasureDeclaration] = Field(
        default_factory=dict,
        description=(
            "How the launching host declared each of its own measures to be read — direction, merit axis, "
            "guardrail, margin (``materiality_threshold``) and range — by measure, frozen at launch. A campaign's "
            "analysis reads a measure on the declaration its member runs agree on, whatever the reading host now "
            "declares, and names any difference; so a stored comparison's verdicts do not depend on who reads it. "
            "Not part of the measurement context: a declaration changes how a difference is read, not what was "
            "measured. Empty on a run whose writer froze none (a run its host assembled without a launch), which is "
            "then read on the reading host's declarations."
        ),
    )
    resolved_world_seed: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "The template's ``world_seed`` as THIS run froze it at ``start_run`` — the immutable "
            "provenance of the world the candidate actually faced, and the seed the goal judge and the eval context panel read. Maps each "
            "carrier to its keyed values, exactly as ``WorldSeed.namespaces`` holds them. Persisted on the "
            "RUN, not the template: the template seed is mutable/versioned, "
            "but the run needs the frozen world of this run (context-panel render, "
            "provenance/repro, world diff in bisect). Empty ``{}`` when the template declared no "
            "world seed."
        ),
    )
    resolved_ambient_perturbation_turns: list[int] = Field(
        default_factory=list,
        description=(
            "The template's ``world_seed.ambient_perturbation_turns`` as THIS run froze it at launch — the turns "
            "before which the host's ambient perturbation moved undeclared state. Persisted beside "
            "``resolved_world_seed`` for its reason (the template is mutable and versioned) and hashed into the "
            "measurement context with it, so a run that perturbed and one that did not are never pooled as "
            "repetitions of one condition. Empty when the template scheduled none."
        ),
    )

    kind_spec: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "The template's ``kind_spec`` as THIS run froze it at launch, re-validated against the kind's spec "
            "model then — every field, defaults included. Persisted on the RUN for the reason "
            "``resolved_world_seed`` is: the template is mutable and versioned, so ``template_id`` alone "
            "cannot say what the candidate was handed, and this is part of what it was handed. Hashed into "
            "the measurement context. Empty for a kind that declares no spec."
        ),
    )

    world_placements: dict[str, WorldPlacement] | None = Field(
        default=None,
        description=(
            "What this run actually did with every dimension the host's world declares, derived at "
            "launch from the run's own seed record and the carriers its subject holds — never declared. "
            "Dimension name -> ``representable`` (this run seeded it and the subject perceived it) / "
            "``judge_only`` (seeded, unperceived) / ``witnessed`` (perceived, unseeded — a confound this "
            "run did not control) / ``out_of_play`` (neither, so not a precondition this run could "
            "presume). Persisted rather than re-derived on read for the reason ``resolved_world_seed`` "
            "is: the registry is code and moves, so a later derivation would report today's world for a "
            "run measured under an older one. ``None`` means NOT RECORDED — a run whose writer placed "
            "nothing (a host assembling a run without its launch, which is where placements are "
            "derived), which is a different fact from ``{}``, the recording that this run placed no "
            "dimensions at all (a host that declares no world, or an empty registry)."
        ),
    )

    goal_check_proofs: dict[str, GoalCheckProof] | None = Field(
        default=None,
        description=(
            "Each goal check the run grades -> whether it was shown to tell its outcomes apart when the run "
            "launched (`GoalCheckProof`), frozen for the reason `resolved_world_seed` is: the template's controls "
            "are editable. Only `proven` reads as measuring the behaviour; every surface showing an `unproven` or "
            "`refuted` check's pass rate marks it. None = NOT RECORDED: a run its host assembled without a launch — "
            "read as unproven, never as proven."
        ),
    )
    goal_check_proof_rules: int | None = Field(
        default=None,
        ge=1,
        description=(
            "The proof rules `goal_check_proofs` were derived under (`GOAL_CHECK_PROOF_RULES`): set exactly when "
            "they are. The launch's, or the newer rules a take-up re-proved the run's checks under when they proved "
            "alike; each holding names its own (`RunLifetime.goal_check_proof_rules`). A `proven` recorded under "
            "rules older than the current ones reads as unproven (`goal_check_proofs_as_read`), and is counted as "
            "needing re-proof."
        ),
    )
    refused_goal_checks: dict[str, str] | None = Field(
        default=None,
        description=(
            "Each of the template's goal checks the grammar refused when the run launched -> the refusal's reason. "
            "A template stored before a grammar rule can carry a check the rule now refuses; the run grades none "
            "of its cells on it, so the cells are not rig faults, and every surface names the check as refused "
            "under the current grammar. None = not recorded (a run its host assembled without a launch); {} = none."
        ),
    )

    resolved_tools_allowed: list[str] | None = Field(
        default=None,
        description=(
            "The template's ``tools_allowed`` frozen onto THIS run at ``start_run`` — the bound on which "
            "tools the candidate could call, and so on what it could spend at third parties. Persisted on "
            "the RUN for the same reason ``resolved_world_seed`` and ``kind_spec`` are: the "
            "template is mutable and versioned, so ``template_id`` cannot say what the candidate was "
            "handed. Without it a bounded run and a later unbounded run of the same template are "
            "indistinguishable — the variant key hashes the subject's tool configs and the context key "
            "hashes ``template_id``, so neither moves when this does, and the two would pool as "
            "repetitions of one condition while the apparatus scan reported the rig as having held still. "
            "``None`` means unbounded — the template allowed every tool the subject carried — which is a "
            "level the context key records, not an absence."
        ),
    )
    template_digest: str | None = Field(
        default=None,
        description=(
            "The digest of what the run's template said that it measures, frozen at launch "
            "(`measured_template_digest`: every field but its name, description, archive flag and record "
            "bookkeeping). A take-up of the run refuses when the template's digest has moved, and goes ahead "
            "past an edit that moved nothing measured. In no identity or key. None = not recorded: a run stored "
            "before the field existed, or one its host assembled without a launch."
        ),
    )

    # Cassette layer. ``'off'`` is the default; ``'capture'`` runs tools live and records what
    # came back into this run's own corpus (named by this run's ``id``), ``'replay'`` re-serves the
    # corpus a capture run recorded and spends no third-party quota.
    cassette_mode: Literal["capture", "replay", "off"] = Field(default="off")
    cassette_corpus_id: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "The capture run whose recorded corpus a replay run serves, set exactly when cassette_mode is "
            "'replay'. A capture run writes the corpus its own id names, so two runs capturing at once never "
            "write into each other's, and a replay binds to one whole recording rather than to whatever the "
            "latest capture of each case happened to leave."
        ),
    )
    measure_latency: bool | None = Field(
        default=None,
        description=(
            "Whether the launch declared latency under test (`start_run(measure_latency=True)`). True: the run "
            "executed its cells one at a time, with no other run executing beside it, so the latency it recorded "
            "is read clean. False: it was not under test, and the run executed its cells as many at once as its "
            "kind declared safe and the host allowed (`cell_concurrency`). None: a run its host assembled without a "
            "launch, which declared nothing; whether it ran beside another run is what its results' "
            "`execution_mode` says."
        ),
    )
    cell_concurrency: int = Field(
        default=1,
        ge=1,
        description=(
            "How many of the run's cells executed at once: 1 is serial. Above 1, every result stamps "
            "`execution_mode` `concurrent` and its latency is kept out of every comparison, bar and ranking. "
            "A run its host assembled without a launch states its own width, and is serial unless it says otherwise."
        ),
    )
    arm_schedule: ArmSchedule | None = Field(
        default=None,
        description=(
            "How this run's arm shared time and provider capacity with the other arms of its comparison "
            "(`ArmSchedule`): `interleaved`, every arm's cells taken in turn case by case under one width shared by "
            "the launch; `sequential`, one arm after another; `concurrent`, every arm side by side at its own width, "
            "co-loading the providers. A disclosure, never part of the run's identity or its context key, so it never "
            "splits a cell. None: a run its host assembled without a launch, or stored before the field existed."
        ),
    )

    # Pinned roles + spend ceiling: inputs that can move a run's numbers, recorded on the run so
    # a diff of two runs can see them.
    simulator_model: str | None = Field(
        default=None,
        description=(
            "RESOLVED model that drove the simulated user, captured at launch. Resolved rather than "
            "as-passed because the launch parameter's None means 'role default', and two runs that both "
            "stored None would compare equal across a change to that default. None = no simulated user "
            "was pinned: the kind runs none, or the run's writer recorded none."
        ),
    )
    judge_asked_settings: ClientRequestSettings | None = Field(
        default=None,
        description=(
            "The request settings this run ASKED of every judge call, stamped at launch from the engine's "
            "``JUDGE_REQUEST_SETTINGS``: the output cap, the reasoning effort and the enforcement wanted. Part of the "
            "judge apparatus beside ``judge_model``: the same judge model asked for another effort grades "
            "differently. What each call was actually SENT with is on each score (``RubricScore.judge_sent_settings``), "
            "and may differ from this where a client sent the closest setting a model accepts. None = no judge was "
            "pinned (a code-graded kind), or the run's writer recorded no settings; then a comparison reads them as "
            "unrecorded, never as equal to today's values."
        ),
    )
    judge_temperature: float | None = Field(
        default=None,
        ge=0.0,
        le=2.0,
        description=(
            "The temperature this run's judge calls were requested at for every dimension with no JudgeConfig "
            "(a config states its own, and its id is already part of the judge's identity). Stamped at launch, and "
            "part of the measurement context's roles: a run judged at another temperature is judged by another "
            "judge and never pools with this one. What each call was actually sent at — none, for a model that "
            "refuses a temperature — is on each score. Set exactly when a judge is pinned (`judge_model`)."
        ),
    )
    simulator_asked_settings: ClientRequestSettings | None = Field(
        default=None,
        description=(
            "The request settings this run ASKED of every simulated-user call, stamped at launch from the engine's "
            "``SIMULATOR_REQUEST_SETTINGS``, recorded for the reason ``judge_asked_settings`` is. What each call was "
            "actually SENT with is on the simulator's usage rows (``RoleUsage.sent_settings``). None = no simulated "
            "user was pinned, or the run's writer recorded no settings."
        ),
    )
    simulator_prompt_digest: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "The content address of the simulated user's prompts as this run sends them, stamped at launch beside "
            "simulator_asked_settings (``threetears.evals.run.simulator.simulator_prompt_digest``): every engine-"
            "authored word its calls carry around the conversation's actors (each utterance call's framing and reply "
            "format; under ``llm_decided``, the scheduler's system and user prompts, its reply format, its repair and "
            "its refusal reasons), with the parts each cell fills (the case's scenario parameters, the transcript so "
            "far, the round's count, the reply a repair quotes) left empty, since the frozen cases address those. "
            "Moves with any change to what the simulator is told, the engine's own words included. None = no simulated user was pinned, or the run was stored before the field existed. Left out "
            "of the document when unset, and in no identity, key or digest."
        ),
    )
    max_cost_usd: float | None = Field(
        default=None,
        gt=0.0,
        description=(
            "Effective per-run spend ceiling in force, after the override-or-config cascade. None means the "
            "run was uncapped (cost enforcement disabled, origin ``uncapped``) or its writer recorded no "
            "ceiling (origin None); a run the ceiling stopped is visible either way through the budget_stopped "
            "status and budget_stops. The cap is read between cells against the spend of the cells already "
            "recorded: once that reaches it no new cell starts, and cells already running finish, so a run may "
            "land past it by what their candidates spend. Each cell's judging is admitted against it before any "
            "judge call is paid for, so judging stays within it wherever its price ceiling bounds the bill."
        ),
    )
    max_cost_usd_origin: StoredCostCapOrigin | None = Field(
        default=None,
        description=(
            "Which tier of the cascade supplied max_cost_usd — see CostCapOrigin. Kept beside the ceiling for "
            "the reason model_role_provenance is kept beside the judge and simulator pins: the ceiling is "
            "stored resolved, and a resolved number cannot say whether the launch named it or a config default "
            "did — and only the second kind changes under a run's feet when nobody touched the launch. Not "
            "hashed into any identity key, on the same reasoning: two runs bounded by the same ceiling were "
            "measured under the same condition however each arrived at it. None = the run's writer recorded "
            "no ceiling (a run assembled without its launch, which is where the cascade resolves)."
        ),
    )
    cap_checked_on_estimates: bool | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "True when max_cost_usd was checked against estimates: the arm's largest call was bounded on rates the "
            "host's pricer does not guarantee (an OpenRouter route whose upstream may bill otherwise), so the run "
            "was admitted on an estimate and its cap reads against one. None = not recorded: no cap, a bound on "
            "guaranteed rates, or a run stored before the field existed. Left out of the document when unset, and "
            "in no identity, key or digest."
        ),
    )

    package_version: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "The 3tears-evals version that launched the run, from the installed distribution's metadata. None = the "
            "launching build carried no metadata (a source tree on the path), or the run was stored before the field "
            "existed. Left out of the document when unset, and in no identity, key or digest."
        ),
    )
    package_rev: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "The git commit the launching 3tears-evals was built from, as its installer recorded it (``vcs_info`` of "
            "the distribution's ``direct_url.json``, PEP 610, written for an install from a git URL). None = the "
            "install recorded none (a wheel from an index, an editable or local-directory install), the build carried "
            "no metadata, or the run was stored before the field existed: not known, never guessed. Left out of the "
            "document when unset, and in no identity, key or digest."
        ),
    )
    run_disclosure: RunDisclosure | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "What the launching host disclosed about the launch (``RunDisclosure``, from ``LaunchHost.run_disclosure``)"
            ": its machine, load and how it measures, stamped on every run of every kind. A disclosure, never a "
            "coordinate: in no identity, context or variant key, cell or confound. It is evidence the bundle carries, so "
            "it moves the bundle's fingerprint and a snapshot's id as any recorded fact does. None = the host disclosed "
            "nothing, or the run "
            "was stored before the field existed. Left out of the document when unset."
        ),
    )

    max_metered_calls: int | None = Field(
        default=None,
        ge=0,
        description=(
            "Effective per-run ceiling on METERED THIRD-PARTY CALLS in force, after the "
            "override-or-config cascade — the quota max_cost_usd cannot see, since that counts "
            "LLM dollars and a search credit or a billed image generation is neither. None "
            "means the run was unbounded (eval enforcement disabled) or its writer recorded no "
            "ceiling; max_metered_calls_origin tells those apart. 0 means the host declared it has no "
            "metered tools (origin none_declared), so any metered call is refused at dispatch, as a check on that "
            "declaration rather than a budget. Otherwise it is a budget read between cells: once the metered "
            "calls of the cells already recorded reach it, no new cell starts and the run ends budget_stopped "
            "(budget_stops holds the numbers). It never refuses a call inside a cell, so cells already running "
            "finish whole and the run may land past it by up to the width's worth of cells."
        ),
    )
    max_metered_calls_origin: StoredMeteredCallOrigin | None = Field(
        default=None,
        description=(
            "Which tier of the cascade supplied max_metered_calls — see MeteredCallOrigin. Kept "
            "beside the ceiling for the reason max_cost_usd_origin is: the ceiling is stored "
            "resolved, and a resolved number cannot say whether the launch named it or "
            "the host's configured default did — and only the second kind moves "
            "under a run's feet when nobody touched the launch. None = the run's writer recorded "
            "no ceiling."
        ),
    )
    metered_calls_refused: int | None = Field(
        default=None,
        ge=0,
        description=(
            "How many metered third-party calls were turned away at dispatch, across every "
            "cell. Only a host that declared no metered tools (max_metered_calls_origin none_declared) "
            "refuses a call; a per-run ceiling stops the run between cells instead and refuses nothing, "
            "so this is zero for every other run. Non-zero means the host's declaration is wrong: the candidate "
            "asked for provider calls it did not get, so what it could not call it could not be measured "
            "on. Written once, when the "
            "run loop finishes, beside completeness and for the same reason: it is the "
            "disclosure that cannot be reconstructed from storage afterwards. Zero is the "
            "honest record of a run that stayed inside its ceiling; None means no ledger "
            "counted: the run's loop never started, or it ran with no ledger at all."
        ),
    )
    case_set: CaseSetRef | None = Field(
        default=None,
        description=(
            "The named, versioned case set this run was launched against, or None for a run launched over its "
            "template's cases directly. A label on test_case_ids, which the "
            "run froze from it: the case-set identity is still those ids. History labels an epoch by it."
        ),
    )
    spend_mode: SpendMode | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "What the launch that started this run spent for (`SpendMode`): `apparatus`, `decision` or `monitoring`, "
            "written by the engine from what the launch stated (a launch that states nothing is `apparatus`). None: "
            "NOT STATED, a run stored before the field existed or assembled without a launch, never read as a mode."
        ),
    )
    schedule: ScheduleStamp | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "The schedule, and its version, that launched this run: by its tick (`spend_mode` `monitoring`) or by a "
            "hand run of it (`apparatus`). None for a run no schedule launched."
        ),
    )
    cell_timeout_s: float | None = Field(
        default=None,
        gt=0.0,
        description=(
            "The deadline every cell of this run ran under, in seconds: the launch's ``cell_timeout_s``, or the "
            "kind's own deadline when the launch named none. A cell that outlives it is excluded as "
            "``cell_timeout``, so a run losing cells to it is read against this value. None = a run assembled "
            "outside a launch: the deadline it ran under is unknown, "
            "never read as today's default. Not hashed into any identity key, like turn_budget_s."
        ),
    )
    cell_timeout_s_origin: StoredCellTimeoutOrigin | None = Field(
        default=None,
        description=(
            "Where cell_timeout_s came from: ``launch`` (the launch named it), ``kind`` (the kind's launcher "
            "wired its own) or ``default`` (the engine's default). Kept beside it for the reason "
            "max_cost_usd_origin is. None exactly when cell_timeout_s is."
        ),
    )
    turn_budget_s: float | None = Field(
        default=None,
        gt=0.0,
        description=(
            "The host's per-turn budget every candidate turn of this run ran under, in seconds, resolved once "
            "at launch from the bound the host runs its turns under in production. A turn that outlives it is "
            "ended, which the result counts as a candidate failure (covariate turns_ended_by_budget). None "
            "means no budget bounded the turns — a candidate kind or a host with none. Not hashed into any identity key, like max_cost_usd: it is a condition stated beside "
            "the run, and a comparison across two budgets reads it here."
        ),
    )

    # Measurement-context identity, stamped at launch.
    context_key: str | None = Field(
        default=None,
        description=(
            "Digest composing context_components — the pinned conditions a comparison must hold fixed. "
            "Stamped by the launch; None on a run its host assembled without it, whose key is derived "
            "at read time and labelled as derived."
        ),
    )
    context_components: ContextComponents | None = Field(
        default=None,
        description="The separately-recorded pieces context_key composes, so a mismatch badges which one differs.",
    )
    identity_version: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Which key-derivation predicate produced context_key. Stored beside the key rather than only "
            "hashed into it so keys from different predicates are queryably distinct instead of silently "
            "regrouped. None exactly when context_key is."
        ),
    )
    measure_definitions: dict[str, str] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "The definition digest of each measure the host declared when this run was launched, measure key -> "
            "digest (MeasureRegistry.definition_digests()): what each host measure on this run's results counted "
            "when it was read. Stamped by the launch before the context key, which composes it "
            "(ContextComponents.measure_definitions) when it is non-empty, and moved afterwards only by a host's "
            "attestation (measure_attestation) or a re-measure (measure_remeasures). None = NOT RECORDED: stored "
            "before runs recorded it, or assembled by its host without a launch. Where such a run's results hold a "
            "host measure it pools with nothing, since nothing says which definition its values were read under; "
            "where they hold none it pools as it always did. {} is a recording: the host declared no measure of "
            "its own."
        ),
    )
    measure_attestation: MeasureAttestation | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "The host's statement of the definitions this run ran under, made after the run by "
            "attest_measure_definitions on a run that recorded none. None = never attested: measure_definitions, "
            "where set, is the launch's own record."
        ),
    )
    measure_remeasures: list[MeasureRemeasure] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
        description=(
            "Each re-measure of this run, oldest first (MeasureRemeasure). Empty for a run whose values are as its "
            "cells wrote them. A run carrying one has its context identity derived at read, from "
            "measure_definitions as the re-measure left them, never read off the key its launch stamped."
        ),
    )
    served_model_attestation: ServedModelAttestation | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "The host's statement of the model that answered this run's candidate calls whose responses named none, "
            "made after the run by the runs_attest action. The rows are never rewritten: a reading that pools by "
            "answering model reads the silent rows of the results it names through it, as attested, not recorded. "
            "None = never attested: a row naming no model is unknown, which pools with nothing."
        ),
    )

    # Contestant identity's PRE-IMAGE, stamped at launch beside the context key's.
    variant_levers: dict[str, SweepableValue] | None = Field(
        default=None,
        description=(
            "The resolved lever map this run's variant_key was digested from, at its candidate model — the "
            "variant predicate's pre-image, kept for the reason context_components is kept beside "
            "context_key: a digest says two observations are the same contestant stack and refuses to say "
            "what that stack WAS. Recorded rather than re-derived on read, and "
            "that is the whole point: re-derivation replays TODAY's predicate, which is designed to move, so "
            "every arm of a campaign analysed across an IDENTITY_VERSION bump became undescribable at once — "
            "the keys stayed authoritative for pooling and nothing could say what any of them ran. A "
            "recorded map needs no predicate to read it, so a bump costs a description nothing. None means "
            "NOT RECORDED — a run its host assembled without the launch, which stays on the read-time "
            "derivation. The launch always records one: the engine resolves every run's model, kind and "
            "kind-contract levels itself."
        ),
    )

    launch_group_id: str | None = Field(
        default=None,
        description=(
            "The campaign launch this run was started in, shared by every arm that launch started "
            "together in one concurrency slot, so their measurement windows overlap by construction. "
            "None = launched on its own, which puts this arm's timing beside its siblings' only by the "
            "scheduler's chance — the analysis says so when a campaign's arms do not share one group."
        ),
    )

    # Lifecycle
    status: EvalRunStatus = Field(default="pending")
    completeness: RunCompleteness | None = Field(
        default=None,
        description=(
            "How much of its matrix this run delivered. ``status`` says how the run ENDED; this "
            "says whether what it ended with is the whole of what it promised — a run can end "
            "``completed`` while short, which is the case it exists for, and it can end "
            "``cancelled`` after one cell of five, which would otherwise report a "
            "perfect rate unqualified. Written on every terminal run whatever stopped it — including "
            "a harness failure, and a cancel that lands while the job is still queued for a slot, whose "
            "honest record is 0 of N. On a TERMINAL run None therefore means every attempt to write the "
            "record was refused, or the run was written lost while a result it stored could not be read, so "
            "what it delivered could not be counted (rare; each case names its error in ``error_details`` when "
            "the run could still be written). A run "
            "that has not gone terminal yet simply has none — this field is readable at any status, so "
            "a surface reading across runs of mixed status cannot treat absence as either. Absence is "
            "never evidence that nothing was delivered: read it as unknown."
        ),
    )
    results_priced: bool | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "Whether any result this run stored carries a cost (`EvalResult.cost_usd`), written with `completeness` as "
            "the run's loop ends, so a launch pricer finds the runs it could draw on without reading their results. "
            "A re-judge, a re-grade and a re-measure leave it true: what each costs is recorded apart from the "
            "result's cost. None = not recorded: a run still going, one lost before its loop ended, one whose loop "
            "did not account for every result it holds, or one stored before the field existed; count its results "
            "instead. Left out of the document when unset, and in no identity, key or digest."
        ),
    )
    largest_judging_hold_usd: float | None = Field(
        default=None,
        ge=0,
        exclude_if=lambda value: value is None,
        description=(
            "The largest price ceiling one judge phase of this run asked its cost cap to hold, in dollars: a cell's "
            "rubric dimensions, or one claim criterion, every attempt counted, whether the cap admitted it or not. A "
            "run's cap must hold that beside what the run spends, so a launch estimate reads it to name a cap a run "
            "like this one finishes under. Written with `completeness` as the run's loop ends; a run taken up again "
            "keeps the larger. None = not recorded: no cap was enforced, no phase could be priced, nothing was judged, "
            "the run was written lost, or it was stored before the field existed. Left out of the document when unset, and in no identity, key or digest."
        ),
    )
    progress: dict[str, Any] = Field(default_factory=dict)
    cancellation_reason: str | None = Field(
        default=None,
        description=(
            "Why a human stopped this run, when one did. Its own channel rather than an "
            "``error_details`` entry, because a cancel is a distinct terminal outcome — neither "
            "failure nor success — and filing it beside genuine harness errors would make a controlled "
            "stop read as breakage in every later triage. Says nothing about whether the run's "
            "data is usable: that is ``completeness``'s answer. None on a run nobody cancelled, and "
            "on one cancelled without a reason given."
        ),
    )
    budget_stop_reason: str | None = Field(
        default=None,
        description=(
            "Why a budget the run was launched under stopped it, when one did: the per-run cost cap "
            "(the reason names the dollars spent against the cap) or the job's wall-clock budget (the "
            "reason opens with ``wall-clock budget``). Its own channel rather than an "
            "``error_details`` entry, for the same reason ``cancellation_reason`` is: a bound the "
            "operator configured doing exactly what it was configured to do is a designed terminal "
            "outcome, not a fault, and filing it beside genuine harness errors would make every capped run "
            "that bound contribute a phantom to the error count operators scan for real breakage. "
            "Every run has a cap (an omitted ``max_cost_usd`` inherits "
            "the host's configured default), so that would not be a rare miscount. Says nothing "
            "about whether the run's data is usable — that is ``completeness``'s answer. None on a "
            "run no budget stopped."
        ),
    )
    budget_stops: list[BudgetStop] | None = Field(
        default=None,
        description=(
            "The per-run ceilings that stopped this run between cells, one record per ceiling, each with the "
            "counters' numbers: the ceiling, what had landed when the stop was decided and once the cells in "
            "flight finished, how many were running, how many never started and how many ran but were not judged. "
            "Both the cost cap and the metered-call ceiling are read between cells against what has landed; neither "
            "refuses a candidate's call inside a cell, so the cells running at the stop finish and the run may land "
            "past a ceiling by what they add. The cost cap also admits each cell's judging before it is paid for, "
            "and stops the run at the first cell whose judging it sets aside. Both are recorded when both tripped at "
            "the same boundary. Written with the "
            "``budget_stopped`` status, and with ``exhausted`` when the cost cap set a running cell's judging aside "
            "after the account's refusal or the unserved-model circuit had stopped the run, so the cells it left "
            "unjudged are counted however the run stopped. None on a run no ceiling stopped, including a run stopped "
            "by its wall-clock budget (``budget_stop_reason``) and one whose writer predates the field."
        ),
    )
    failed_because: StoredFailedBecause | None = Field(
        default=None,
        description=(
            "Why the run failed, as a kind a reader acts on, beside its ``error_details`` entry: ``nothing_measured`` "
            "when every cell was excluded for a fault the harness recorded on it, so the run measured nothing (a "
            "sweep goes on past such an arm). Written once, by the job manager, with the ``failed`` status. None on "
            "every other run: one that did not fail, one that failed for any other reason, and one stored before "
            "the field existed."
        ),
    )
    exhausted_because: StoredExhaustedBecause | None = Field(
        default=None,
        description=(
            "Why the run stopped `exhausted`, beside its `error_details` entry: `account_refused` when the provider "
            "refused the account paying for it, `model_unserved` when the provider does not serve the model its "
            "candidate names (the entry names the model and quotes the provider). Written once, by the job manager, "
            "with the `exhausted` status; cleared when the run is taken up again. None on every other run, and on an "
            "exhausted run stored before the field existed, which only the account could stop."
        ),
    )
    error_details: list[str] = Field(
        default_factory=list,
        description=(
            "Things that BROKE — the run-terminal failure channel, written only by the job "
            "manager's failure branches (a harness exception, an exhausted provider account), by a "
            "run written lost while a result it stored cannot be read (its completeness unknown), and by "
            "a boundary that contained an error so it could not change the run's outcome: its completeness "
            "record not written, a capture recording not written (the corpus incomplete), or a concurrency probe "
            "that raised. Each such entry names where it happened, then the error (its type and message). A fault "
            "at the run's job lease — its holder's renewals failing for a whole lease, which stopped it — is in "
            "``faults``, where every job record keeps one, not here. The "
            "designed stops each have their own channel (``cancellation_reason`` for a cancel, "
            "``budget_stop_reason`` for the cost cap and the wall-clock budget), so a non-empty list "
            "means a fault, and its length is a count an operator can triage on."
        ),
    )
    created_at: str = Field(default_factory=utc_now_iso)
    completed_at: str | None = Field(default=None)
    archived: bool = Field(
        default=False,
        description=(
            "Curation state, orthogonal to ``status``: an archived run is excluded from every "
            "cohort a reporting or analysis surface aggregates over, while staying individually "
            "readable. It is how an observation known to be junk — a cancelled run, a run whose "
            "apparatus was broken — stops contaminating the analysis unit it sits in without "
            "being destroyed. ``status`` says how the run ENDED and is written by the runner; "
            "this says whether an operator still wants it counted, and only an operator writes it."
        ),
    )
    labels: list[str] = Field(
        default_factory=list,
        max_length=RUN_LABELS_MAX,
        description=(
            "Names an operator gave the run (a baseline, a production snapshot), sorted and each once, so it can be "
            "referred to by something other than its id and listed by name (`runs_list` with `label`). Curation "
            "like `archived`, and like it in no identity key: setting or clearing one moves no variant key, "
            "context key or fingerprint, and no lens reads it. Each label is 1 to 64 characters with no leading or "
            "trailing whitespace. Empty on a run no one has labelled."
        ),
    )

    # The run's job: which process runs it, a cancel asked of it, and how it was lost; the faults at its lease's
    # boundary before it ended.
    lease: LeaseField = None
    cancel_requested_at: CancelRequestedAtField = None
    cancel_request_reason: CancelRequestReasonField = None
    lost: LostField = None
    faults: FaultsField = Field(default_factory=list)
    lifetimes: list[RunLifetime] = Field(
        default_factory=list,
        description=(
            "Each holding of the run by a process, once the run has been taken up again after its holding ended: "
            "the first holding's entry, closed as it ended, then one per take-up, the last one open while it runs "
            "and closed as the run ends. Empty on a run never taken up again, whose one holding the run itself "
            "describes."
        ),
    )

    @property
    def expected_cells(self) -> int:
        """The matrix this run committed to at launch — ``cases × k_runs``, at its one candidate model.

        The one definition of a run's promised cell count, read by the completeness
        counters and by the read surfaces that need a denominator before the loop has
        reported one. It is computed from the RUN document, so it states what the run
        promised rather than what the loop was handed; the two can disagree, and
        :class:`RunCompleteness` exists to make that disagreement visible.

        :return: The promised cell count. Never zero — ``test_case_ids`` is ``min_length=1`` and
            ``k_runs`` is ``ge=1``.
        """
        return len(self.test_case_ids) * self.k_runs

    @property
    def attribution_state(self) -> JudgeAttributionState:
        """What this run can say about which model scored each dim.

        See :func:`attribution_state` for why the rule lives in one place.
        """
        return attribution_state(self.effective_judges, self.effective_judges_source)

    @property
    def hashable_effective_judges(self) -> dict[str, str] | None:
        """Per-dim attribution when it may enter an identity key, else ``None``.

        The gate is the SOURCE, not whether the map is set. A reconstruction infers what
        scored each dim from stored records rather than recording it, so folding one
        into a key would let a backfill buy a run into the namespace where runs pool
        as repetitions of a single condition — an inferred condition made
        indistinguishable from a measured one. Both the context key and the
        comparison badge read this, so the two cannot come apart about what a
        reconstruction is allowed to assert.
        """
        return self.effective_judges if self.attribution_state == "recorded" else None

    @field_validator("doc_type")
    @classmethod
    def check_doc_type(cls, v: str) -> str:
        """Reject documents loaded into the wrong model class."""
        if v != "eval_run":
            raise ValueError(f"doc_type must be 'eval_run', got '{v}'")
        return v

    @field_validator("labels")
    @classmethod
    def _labels_are_short_names_each_once_in_order(cls, labels: list[str]) -> list[str]:
        """Refuse a label that cannot name a run, a label given twice, and labels out of order.

        Stored sorted and once each, so two runs carrying the same names carry the same list.

        :raises ValueError: A label is blank, padded or too long, or the list repeats one or is unsorted.
        """
        for label in labels:
            problem = run_label_problem(label)
            if problem is not None:
                raise ValueError(f"run label {label!r} {problem}")
        if labels != sorted(set(labels)):
            raise ValueError(f"run labels are stored sorted and each once; got {labels!r}")
        return labels

    @field_validator("apparatus_settings")
    @classmethod
    def _replicate_is_a_set_up(cls, settings: dict[str, Any]) -> dict[str, Any]:
        """Refuse a recorded replicate that names no set-up of the arm.

        :raises ValueError: ``apparatus_settings`` records a replicate that is not a whole number from 1.
        """
        if REPLICATE in settings and (problem := refused_replicate(settings[REPLICATE])) is not None:
            raise ValueError(problem)
        return settings

    @model_validator(mode="after")
    def _current_holding_ends_with_the_run(self) -> Self:
        """Read a run taken up again that has ended with its current holding (its last lifetime) ended as it did.

        The run's own fields — its status, when it ended, why, its loss, its budget stops and its completeness — are
        the one record of how its current holding ended. The entry is derived from them each time the run is built
        or a field of it is set, so no writer of a run's ending has to close the holding, and the two cannot
        disagree. While the run is terminal its last lifetime is its current holding: a take-up appends a new one
        only as it reopens the run ``running``.
        """
        if self.status not in TERMINAL_RUN_STATUSES or not self.lifetimes:
            return self
        last, lost, completeness = self.lifetimes[-1], self.lost, self.completeness
        ended = last.model_copy(
            update={
                "status": self.status,
                "ended_at": self.completed_at or (lost.at if lost is not None else last.ended_at),
                "reason": run_ending_reason(self),
                "lost": lost,
                "budget_stops": self.budget_stops,
                "completeness": completeness,
                "cells_stored": completeness.persisted_cells if completeness is not None else last.cells_stored,
                # A lost holding's cells in flight left no row, so what it spent reached no record.
                "spend_lower_bound": lost is not None,
            }
        )
        if ended != last:
            # Written past assignment validation, which would run this validator again for the same answer.
            self.__dict__["lifetimes"] = [*self.lifetimes[:-1], ended]
        return self

    @model_validator(mode="after")
    def _replay_names_its_corpus(self) -> Self:
        """Require a replay to name the corpus it serves, and refuse one on any other run.

        :raises ValueError: A replay run names no corpus, or a capture or cassettes-off run names one.
        """
        if (self.cassette_corpus_id is not None) != (self.cassette_mode == "replay"):
            raise ValueError(
                f"cassette_corpus_id is set exactly when cassette_mode is 'replay' (got mode {self.cassette_mode!r}, "
                f"corpus {self.cassette_corpus_id!r}): a replay serves the corpus of the capture run it names, a "
                "capture writes the corpus its own id names, and a run with cassettes off reads none"
            )
        return self

    @model_validator(mode="after")
    def _proofs_name_their_rules(self) -> Self:
        """Require goal-check proofs and the rules they were derived under together, or neither.

        :raises ValueError: One is recorded without the other.
        """
        if (self.goal_check_proofs is None) != (self.goal_check_proof_rules is None):
            raise ValueError(
                "goal_check_proofs and goal_check_proof_rules are recorded together or not at all: a proof whose "
                "rules are unknown cannot say whether it still stands"
            )
        return self

    @model_validator(mode="after")
    def _a_judged_run_names_its_temperature(self) -> Self:
        """Require the judge temperature exactly when a judge is pinned.

        :raises ValueError: A judged run records no temperature, or an unjudged one records one.
        """
        if (self.judge_model is None) != (self.judge_temperature is None):
            raise ValueError(
                f"judge_temperature is set exactly when judge_model is (got judge {self.judge_model!r}, temperature "
                f"{self.judge_temperature!r}): a judged run's unconfigured dims were requested at some temperature, "
                "and an unjudged run requested none"
            )
        return self

    @model_validator(mode="after")
    def _cell_timeout_names_its_origin(self) -> Self:
        """Require the per-cell deadline and its origin together, or neither.

        :raises ValueError: One is recorded without the other.
        """
        if (self.cell_timeout_s is None) != (self.cell_timeout_s_origin is None):
            raise ValueError(
                f"cell_timeout_s and cell_timeout_s_origin are recorded together or not at all (got "
                f"{self.cell_timeout_s!r}, {self.cell_timeout_s_origin!r}): a deadline whose origin is unknown cannot "
                "say whether a launch chose it"
            )
        return self


def goal_check_proofs_as_read(run: EvalRun) -> dict[str, GoalCheckProof] | None:
    """A run's goal-check proofs as every surface reads them: a ``proven`` from an older proof rule is ``unproven``.

    ``proven`` is the one proof that reads as measuring the behaviour, so it must have been earned under the rules
    in force (:data:`GOAL_CHECK_PROOF_RULES`). A run stamped under older rules may hold a ``proven`` its control
    earned under a rule since found wrong. It cannot be re-derived when read — the controls are editable
    and were not frozen with the run, so a re-derivation would prove the template as it is now, not the one the
    run graded — so it is read as ``unproven`` until the template is launched again, or the run is taken up again:
    a take-up goes ahead only while the template's measured content, its controls included, is as the run froze it,
    re-proves the run's checks under the rules in force, and moves the run to them when they prove alike.
    ``refuted`` and ``unproven`` stand: an older rule never made a check look worse than it is.

    :param run: The run.
    :return: The proofs as read, or None when the run recorded none.
    """
    if run.goal_check_proofs is None:
        return None
    if run.goal_check_proof_rules is not None and run.goal_check_proof_rules >= GOAL_CHECK_PROOF_RULES:
        return dict(run.goal_check_proofs)
    return {check: "unproven" if proof == "proven" else proof for check, proof in run.goal_check_proofs.items()}


def stale_goal_check_proofs(run: EvalRun) -> list[str]:
    """The checks whose ``proven`` the run recorded under an older proof rule — read as unproven, needing re-proof.

    :param run: The run.
    :return: The checks, sorted; empty when the run's proofs are current or it recorded none.
    """
    if run.goal_check_proofs is None or (run.goal_check_proof_rules or 0) >= GOAL_CHECK_PROOF_RULES:
        return []
    return sorted(check for check, proof in run.goal_check_proofs.items() if proof == "proven")


def refused_goal_checks(checks: Sequence[str]) -> dict[str, str]:
    """The goal checks the current grammar refuses, each with the refusal's reason.

    The grammar refuses at authoring, but a template stored before a rule keeps the check it now refuses, and
    grading it raises in every cell. Read at launch, so the run grades its cells without the check and names it.

    :param checks: The template's goal checks.
    :return: Each refused check -> why; empty when the grammar reads every one.
    """
    refused: dict[str, str] = {}
    for check in checks:
        try:
            parse(check)
        except DSLError as refusal:
            refused[check] = str(refusal)
    return refused


class EvalRunStamp(EvalDocumentModel):
    """What a reader of a run's place in a campaign reads off it: which run, curated out or not, and when.

    Read in place of a whole run where those three are all a surface needs — the campaign view
    derives its window from member runs' start times and names the archived ones, and a run
    document is mostly the host's frozen payload. Built from a stored row, so it is on the
    document base and hydrated through ``from_dict`` like every other stored eval model. A
    contract rather than storage's own type because the campaign view's store port promises it,
    and that port is declared in a package that may not import the run package.
    """

    id: str
    archived: bool = EvalRun.model_fields["archived"].default
    created_at: str


# =============================================================================
# LatencyMetrics — per-result wall-clock decomposition
# =============================================================================


class LatencyMetrics(EvalDocumentModel, CoreShapeModel):
    """Per-result latency decomposition: harvested OTel spans, plus what they miss.

    The price/performance verdict needs a performance-time axis alongside
    ``cost_usd``. The span-derived components are wall-clock milliseconds summed
    across the test case's spans, partitioned by ``gen_ai.operation.name``:

    - ``total_ms`` — Σ of the ``agent.invoke`` turn-root spans (one per
      simulator turn, top-level and non-overlapping → total candidate
      processing time). Judging runs after the harvest closes, so it is
      excluded here and carried by ``judge_ms`` below.
    - ``llm_ms`` — Σ of the ``llm.call`` round spans. The
      **model-attributable** latency: tool time is model-independent, so
      this is the axis to compare when picking a model.
    - ``tool_ms`` — Σ of the ``tool.execute`` spans.

    ``llm_ms`` and ``tool_ms`` nest under the turn spans, and both the round
    loop and the action loop are serial, so the two are a genuine sub-partition
    of ``total_ms`` rather than overlapping stretches — see the exact split at
    the bottom of this docstring. Computed by the host's
    :class:`~threetears.evals.schema.traces.TraceSink` from the same spans it renders
    into its own trace document. The runner reads the
    three off the record it is handed and never sees a raw span, so a cell run
    with no sink wired carries all three as ``None``.

    - ``async_wait_ms`` — the odd one out, and deliberately so: wall-clock the
      runner spent WAITING on in-flight background tool work between turns,
      measured off a monotonic clock rather than harvested from a span. Async
      tool work runs on its own detached trace root, precisely so a ~100s
      background run cannot inflate turn latency, and the runner's wait for it
      sits outside every ``agent.invoke`` span — so nothing timed it at all
      until this field. It is **not** part of ``total_ms`` and must never be
      subtracted from it; the measure registry records that by leaving its
      ``contained_by`` unset while ``llm_ms`` and ``tool_ms`` declare
      ``total_ms``.
    - ``judge_ms`` — clock-measured like the drain wait above, and disjoint from
      ``total_ms`` for the same reason it is: the judge scores a
      finished transcript after the harvest closes, so it falls outside every
      turn-root span rather than inside one. It is timed rather than harvested
      because the judge emits no spans at all — ``llm.call`` spans come from the
      candidate's agent loop, so a wider harvest window would collect nothing from
      it, and instrumenting the judge would instead blend judge-model time into
      ``llm_ms``, which exists to rank *candidate* models. Never subtract it from
      ``total_ms``; ``contained_by`` is left unset to say so.

    **Each span-derived component is ``None`` when no span contributed to it**, which is
    not the same fact as a measured zero and must not be averaged, ranked, or
    rendered as one. A cell can harvest an ``llm.call`` span while producing
    no ``agent.invoke`` turn-root — the candidate failing outside the turn
    wrapper — leaving a known ``llm_ms`` beside an unknown ``total_ms``. On
    axes where lower is better, a zero standing in for "unmeasured" wins every
    comparison it should have been excluded from.

    Components are independently nullable because they are independently
    sourced. A caller wanting "did this result measure anything at all" should
    check ``EvalResult.latency is None``, which stays the marker for a cell that
    produced no timing whatever — no span landing in a latency bucket, no drain window,
    and no judge phase. Any one measured component alone is enough to build this record,
    and it is the measurement that builds it, not the harvest: spans that all fall outside
    these buckets — a background tool's enqueue, its background task's own root — leave the
    marker intact rather than persisting a carrier whose every field is unmeasured. The check
    reads both ways, which is what makes it usable as the check.

    **The relevance classifier is deliberately NOT in that list, though it reads like it
    belongs.** Its span carries ``agent.invoke``, so it lands squarely in the ``total_ms``
    bucket rather than outside every one, and harvesting it would count a standalone
    classification as a candidate turn. What keeps it out is not its operation name but
    its identity: the sink narrows the harvest to spans stamped with this **cell
    execution's** own nonce — not with its run and test case, which every sibling cell of the
    same run shares — and the classifier runs on the host's own path where no eval
    context is set at all.

    ``total_ms`` partitions exactly into ``llm_ms + tool_ms`` plus a named remainder —
    ``threetears.evals.analysis.latency_partition.decompose_total_ms``, which derives it rather than reading a
    fourth stored field, since these three already settle it.
    """

    total_ms: Annotated[float, Field(ge=0.0)] | None = None
    llm_ms: Annotated[float, Field(ge=0.0)] | None = None
    tool_ms: Annotated[float, Field(ge=0.0)] | None = None
    #: Clock-measured, not span-derived, and disjoint from ``total_ms`` — see the
    #: class docstring. A real ``0.0`` when a drain ran with nothing in flight;
    #: ``None`` when the cell never reached one.
    async_wait_ms: Annotated[float, Field(ge=0.0)] | None = None
    #: Wall-clock of the judge phase, clock-measured and likewise disjoint from
    #: ``total_ms``. Present whenever the phase ran — **including one that
    #: errored**, since that time was really spent and ``EvalResult.judge_error``
    #: is what says the scoring failed. ``None`` when no judge phase was timed:
    #: the run had no judge service, or the cell had no transcript to judge. A cell that died before judging (candidate
    #: factory failure, cell timeout) carries no ``LatencyMetrics`` at all. The
    #: phase's calls run concurrently (bounded by ``eval.judge_concurrency``), so
    #: this is the phase's elapsed time, not the sum of its calls — two runs scored
    #: at different widths compare on their scores, never on this figure.
    judge_ms: Annotated[float, Field(ge=0.0)] | None = None


#: Where one piece of background work stood when the cell ended. ``delivered`` — its payload
#: reached the conversation; ``failed`` — the work ended in an error and delivered nothing;
#: ``undelivered`` — it was acknowledged and the cell ended before it arrived.
AsyncDeliveryStatus = Literal["delivered", "failed", "undelivered"]


class AsyncExternalSpend(EvalDocumentModel, CoreShapeModel):
    """Paid non-LLM calls one piece of background work made at one provider, as the work reports them.

    The caller reports and the engine prices: these are the calls, the provider's own units, and —
    only where the provider itself billed a figure — what it charged. A charge the provider reported
    (``money``) is an observation and wins over any rate; otherwise the runner prices the units at the
    run's declared rate for exactly this ``(provider, unit)``
    (:meth:`~threetears.evals.kernel.spend.ExternalRateTable.money_for`), and leaves them counted and
    unpriced — unknown, never ``0`` — where neither exists. :meth:`as_external_spend` is the one
    conversion every reader takes, so no reader can rebuild the report and drop a field of it.

    Provisional: shaped by the first host that adopted the engine, and kept or removed by whether a second host's
    adoption uses it (``docs/adopting-a-host.md``, "Provisional mechanisms").
    """

    provider: str | None = Field(description="Who was called; None only when the work could not say")
    calls: int = Field(ge=1, description="How many calls reached the provider")
    provider_units: int | None = Field(
        default=None, ge=0, description="The provider's own metered units, where the work could state them"
    )
    provider_unit: str | None = Field(
        default=None, description="The bare name of that unit ('credits'); set exactly when provider_units is"
    )
    money: float | None = Field(
        default=None,
        ge=0.0,
        description=(
            "What the provider charged for these calls, in USD, as the provider itself reported it. None when it "
            "reported no charge — unpriced, never 0; a declared rate may still price the units. 0.0 is a real, "
            "reported zero."
        ),
    )

    def as_external_spend(self) -> ExternalSpend:
        """This report in the metering seam's vocabulary — every field, the provider's charge included.

        The single conversion the readers of a delivery's spend take (the usage fold and the cell's cost),
        so the two cannot disagree about what the work reported.

        :return: The same report as an :class:`~threetears.evals.schema.external_spend.ExternalSpend`.
        """
        return ExternalSpend(
            provider=self.provider,
            calls=self.calls,
            provider_units=self.provider_units,
            provider_unit=self.provider_unit,
            money=self.money,
        )

    @model_validator(mode="after")
    def _unit_named_with_its_count(self) -> Self:
        """Refuse a unit count without its unit's name, or a name without a count.

        :raises ValueError: ``provider_units`` and ``provider_unit`` are not set together.
        """
        if (self.provider_units is None) != (self.provider_unit is None):
            raise ValueError("provider_units and provider_unit are reported together or not at all")
        return self


class AsyncDelivery(EvalDocumentModel, CoreShapeModel):
    """One piece of background work the candidate started: acknowledged at once, delivered later.

    A candidate can hand work to a tool that answers immediately ("on it") and reports back turns
    later, from a background task running on a model of its own — a scout sent ahead while the
    conversation carries on. Nothing that work spends or takes happens inside the turn that asked
    for it, so the kind records each one here and the engine stores the list on
    :attr:`EvalResult.async_deliveries`. Every field is engine vocabulary: who asked, when it was
    acknowledged and delivered, what it ran on, how long it took, what it delivered, and whether a
    harness supplied the payload instead. What the tool's own work IS — its stop reasons, its
    internal phases — is the kind's, and travels on :attr:`EvalResult.kind_payload`.

    **The turn fields are positions, and the measures are the gap and the clock.** ``acknowledged_turn``
    and ``delivered_turn`` place the delivery in the conversation, 0-based over its turns, and are
    ``None`` for a kind that does not converse. ``elapsed_ms`` is wall-clock from acknowledgement to
    delivery (or to failure).

    **``substituted`` is required, because the two arms are different evidence.** A delivery whose
    payload a harness supplied — a seed the case carries, or a replayed capture — describes no run
    of the tool at all: no model chose anything and nothing was spent. A kind must say which arm
    each delivery took; defaulting to "live" would let a forgotten flag report a seeded run's cost
    as production's. A replayed one is held to it by the engine, which knows what it replayed.

    **The work's spend travels on the entry, whatever its status.** The tokens, dollars and calls the
    background work spent on its own model, and the paid calls it made elsewhere, are reported here
    and folded by the runner into the ``inner_agent`` and ``external`` roles — for work that was still
    in flight when the cell ended as much as for work that delivered, since it spent either way. Each
    is ``None`` (or empty) when unreported, never ``0``. A substituted entry spent nothing and may
    report no spend at all.

    Provisional: shaped by the first host that adopted the engine, and kept or removed by whether a second host's
    adoption uses it (``docs/adopting-a-host.md``, "Provisional mechanisms").
    """

    tool: str = Field(min_length=1, description="The tool that did the work, as the kind names it")
    requested_by: str | None = Field(
        default=None,
        description=(
            "Who asked for the work — the candidate, or the participant it acted for — in the kind's own "
            "names. None when the kind does not tell requesters apart."
        ),
    )
    status: AsyncDeliveryStatus = Field(description="Where the work stood when the cell ended")
    model: str | None = Field(
        default=None,
        description=(
            "The model the background work ran on, when it ran on one. None for a substituted delivery, and "
            "for work no model did."
        ),
    )
    # Left out of the document when unset, so an entry naming none is stored as it was before the field existed.
    served_model: str | None = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
        description=(
            "The model the provider's responses named as having answered the work's calls, as the work's client "
            "reported it; folded into the inner_agent role's `RoleUsage.served_model`. None = not recorded: the "
            "responses named none, or named more than one (one entry cannot name two; report each model's work as "
            "its own entry). Never set on a substituted delivery, which ran on no model."
        ),
    )
    # Left out of the document when unset, so an entry naming none is stored as it was before the field existed.
    served_provider: str | None = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
        description=(
            "The upstream provider the work's responses named as having served its calls (the provider a router "
            "sent them to), as the work's client reported it; the host fills it, and it is folded into the "
            "inner_agent role's `RoleUsage.served_provider`, a key of the row. None = not recorded: the responses named none (a direct provider names "
            "none), named more than one (report each upstream's work as its own entry), or the entry was stored "
            "before the field existed. Never set on a substituted delivery, which ran on no model."
        ),
    )
    acknowledged_turn: int | None = Field(
        default=None,
        ge=0,
        description="The turn whose call the tool acknowledged; None for a kind that does not converse",
    )
    delivered_turn: int | None = Field(
        default=None,
        ge=0,
        description="The turn the payload reached the conversation on; set only on a delivered entry of a conversing kind",
    )
    elapsed_ms: float | None = Field(
        default=None, ge=0.0, description="Wall-clock from acknowledgement to delivery or failure; None when unmeasured"
    )
    delivered_items: int | None = Field(
        default=None,
        ge=0,
        description=(
            "How many items the payload carried, for a tool whose payload counts. Set only on a delivered "
            "entry; 0 is a real delivery of nothing."
        ),
    )
    summary: str | None = Field(
        default=None, description="What was delivered, in a line a reader can scan; set only on a delivered entry"
    )
    error: str | None = Field(default=None, description="Why the work failed; set exactly when status is failed")
    substituted: bool = Field(
        description="True when a harness supplied the payload (a seed or a replayed capture) instead of a live run"
    )
    input_tokens: int | None = Field(
        default=None, ge=0, description="Prompt tokens the work spent on its own model; None when unreported"
    )
    output_tokens: int | None = Field(
        default=None, ge=0, description="Generated tokens the work spent on its own model; None when unreported"
    )
    reasoning_tokens: int | None = Field(
        default=None, ge=0, description="The reasoning subset of output_tokens, where the provider split it"
    )
    llm_calls: int | None = Field(
        default=None, ge=0, description="How many model calls the work made; None when unknown, never one by default"
    )
    cost_usd: float | None = Field(
        default=None,
        ge=0.0,
        description="What the work's model calls cost, as its client reported; None when unreported",
    )
    price_source: str | None = Field(
        default=None, description="Where cost_usd came from, as the work's client named it; set only with cost_usd"
    )
    external_spend: list[AsyncExternalSpend] = Field(
        default_factory=list, description="Paid non-LLM calls the work made, one entry per provider and unit"
    )

    @model_validator(mode="after")
    def _one_story(self) -> Self:
        """Refuse an entry whose fields tell two different stories about the same work.

        :raises ValueError: An error without a failure or a failure without one; a delivery's own
            fields on an entry that delivered nothing; a delivery before its acknowledgement;
            a substituted entry naming the model it supposedly ran on, the provider that served it, or reporting
            spend; or a
            price source for a cost nobody reported.
        """
        defects: list[str] = []
        if (self.error is not None) != (self.status == "failed"):
            defects.append("error is set exactly when status is 'failed'")
        if self.status != "delivered":
            delivered_only = {
                "delivered_turn": self.delivered_turn,
                "delivered_items": self.delivered_items,
                "summary": self.summary,
            }
            defects.extend(
                f"{name} is set on a {self.status!r} entry, which delivered nothing"
                for name, value in delivered_only.items()
                if value is not None
            )
        if (
            self.acknowledged_turn is not None
            and self.delivered_turn is not None
            and self.delivered_turn < self.acknowledged_turn
        ):
            defects.append(f"delivered_turn {self.delivered_turn} precedes acknowledged_turn {self.acknowledged_turn}")
        if self.substituted and self.model is not None:
            defects.append(f"a substituted delivery ran on no model, yet names {self.model!r}")
        if self.substituted and self.served_model is not None:
            defects.append(f"a substituted delivery was answered by no model, yet names {self.served_model!r}")
        if self.substituted and self.served_provider is not None:
            defects.append(f"a substituted delivery was served by no provider, yet names {self.served_provider!r}")
        if self.substituted and (spent := self.reported_spend):
            defects.append(f"a substituted delivery spent nothing, yet reports {', '.join(spent)}")
        if self.price_source is not None and self.cost_usd is None:
            defects.append("price_source names where cost_usd came from, and cost_usd is unreported")
        if defects:
            raise ValueError(f"async delivery from {self.tool!r}: " + "; ".join(defects))
        return self

    @property
    def reported_spend(self) -> list[str]:
        """The spend fields this entry reports, by name — empty when it reports none."""
        named = {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "llm_calls": self.llm_calls,
            "cost_usd": self.cost_usd,
        }
        spent = [name for name, value in named.items() if value is not None]
        if self.external_spend:
            spent.append("external_spend")
        return spent


# =============================================================================
# RoleUsage — per-role token + cost observation
# =============================================================================


#: The roles an eval cell can spend on, five in this build. Named once because two fields carry the
#: vocabulary — the role a usage row observed, and the roles a blended total was summed
#: over — and a second copy of the set is a copy that can go stale in one place.
#:
#: An open vocabulary, its values this build knows registered in :data:`USAGE_ROLES`: a value a newer minor added is
#: read from a document that minor wrote, and every reader that branches on it names it rather than folding it into a
#: value it knows (:mod:`~threetears.evals.schema.versioning`).
UsageRole = str

#: A value of :data:`UsageRole` this build knows, as a type: what a caller names (an action's argument, a
#: filter) and what this build writes, refused outside the set as any ``Literal`` is. A stored field reads
#: the open :data:`UsageRole` instead.
#:
#: ``inner_agent`` is the model calls a candidate's background work made on a model of its own, and ``external`` the
#: paid non-LLM calls it made, both folded from :class:`AsyncDelivery`. Provisional: those two roles were shaped by the
#: first host that adopted the engine, and are kept or removed by whether a second host's adoption uses them
#: (``docs/adopting-a-host.md``, "Provisional mechanisms").
KnownUsageRole = Literal["candidate", "judge", "simulator", "inner_agent", "external"]

#: The values of :data:`UsageRole` this build knows, in the order its readers list them.
USAGE_ROLES: Final[tuple[str, ...]] = get_args(KnownUsageRole)

#: The type of a stored field carrying a usage role: one of :data:`USAGE_ROLES`, or, on the stored read of a newer
#: minor's document, a value that minor added.
StoredUsageRole = Annotated[UsageRole, known_unless_newer_minor("usage role", USAGE_ROLES)]


#: What one simulator-role call was for: an actor's line, or the ``llm_decided`` scheduler's pick of
#: who speaks next. Carried on the ``simulator`` role's :class:`RoleUsage` rows.
#:
#: An open vocabulary, its values this build knows registered in :data:`SIMULATOR_PURPOSES`: a value a newer minor added
#: is read from a document that minor wrote, and every reader that branches on it names it rather than folding it into a
#: value it knows (:mod:`~threetears.evals.schema.versioning`).
SimulatorPurpose = str

#: A value of :data:`SimulatorPurpose` this build knows, as a type: what a caller names (an action's argument, a
#: filter) and what this build writes, refused outside the set as any ``Literal`` is. A stored field reads
#: the open :data:`SimulatorPurpose` instead.
KnownSimulatorPurpose = Literal["utterance", "schedule"]

#: The values of :data:`SimulatorPurpose` this build knows, in the order its readers list them.
SIMULATOR_PURPOSES: Final[tuple[str, ...]] = get_args(KnownSimulatorPurpose)

#: The type of a stored field carrying a simulator purpose: one of :data:`SIMULATOR_PURPOSES`, or, on the stored read of
#: a newer minor's document, a value that minor added.
StoredSimulatorPurpose = Annotated[SimulatorPurpose, known_unless_newer_minor("simulator purpose", SIMULATOR_PURPOSES)]


class RoleUsage(EvalDocumentModel, CoreShapeModel):
    """Per-role token + cost observation for one :class:`EvalResult`.

    One row per (role, model) that spent tokens or dollars producing a result.
    All five roles are captured: candidate and simulator from their own LLM
    results, judge from every judge call including the failed ones, and
    inner_agent / external from the async delivery a background task carries
    back. Tokens are the durable observation; ``cost_usd`` is the
    price-at-observation figure and ``price_source`` records where it came from
    so dollars stay re-derivable at current rates. The source is what the
    caller reported — a completion client names its own — and the engine supplies none.

    The list on ``EvalResult.usage`` decomposes into **production-replicating**
    (candidate + inner_agent + external) vs **program** (all roles) cost by role
    MEMBERSHIP — there is deliberately no stored scope field, and the
    name ``attribution_scope`` is reserved for the measure registry's own axis.

    Every token field is ``int | None`` and ``cost_usd`` is ``float | None`` on
    purpose: **missing is not zero.** A role that reported no reasoning split
    carries ``None`` reasoning — coercing it to 0 would fabricate an observation.
    A genuine zero (a non-reasoning model reporting 0 reasoning tokens) stays 0.

    Rows are keyed by **(role, model, served model, served provider, price source)**, not role alone: a role that
    spent tokens on more than one model — a run whose per-dim judge configs pin different
    models, say — contributes one row per model, because blending them would have
    to drop ``model`` and with it the ability to re-derive the dollars. Dollars priced
    two ways stay in two rows for the same reason, and so do calls one requested alias had
    answered by two different models: ``served_model`` is the evidence of which model produced
    the numbers, and a blended row could name neither. Calls a router sent to two upstream providers are two rows
    too (``served_provider``): one model's cost differs by who served it, so a row naming one provider never holds
    another's calls.

    The ``external`` role (paid non-LLM APIs, e.g. web search) has no token
    concept at all: it reports ``call_count`` and — where the caller could count
    them — ``provider_units`` with ``None`` tokens. Those providers mostly return
    no per-call dollar figure, so dollars are reachable only through an
    operator-declared rate per ``(provider, unit)``: an input absent by default.
    Declared, ``cost_usd`` is filled and ``price_source`` says the rate was
    configured rather than provider-reported; undeclared, the volume is still
    observable and the spend stays honestly unknown. What must never happen is a
    guessed constant standing in for the rate: that would put an estimate nobody
    made behind ``price_source``, which exists to name a real provenance.

    **An external row is keyed by ``(role, model, provider, provider_unit, price source)``, and
    that is a guarantee rather than a detail.** Two providers' weighted units are
    not one quantity — search credits and video-API quota units added together are
    a fabricated number, not a coarser true one — so they land in two rows and
    there is nowhere for the addition to happen. Downstream code cannot forget
    the rule because it never gets the chance.
    """

    role: StoredUsageRole
    model: str | None = Field(
        default=None,
        description=(
            "Model slug this role's tokens were attributed to, for spend; None when not model-attributable (e.g. an "
            "external API). A client may fill it from the REQUEST, so for a floating alias it names the alias, not "
            "the model that answered — that is served_model."
        ),
    )
    served_model: str | None = Field(
        default=None,
        description=(
            "The model the provider's RESPONSE named as having answered this row's calls, never the id requested. "
            "None = not recorded: the responses named no model. "
            "Never read the alias in `model` in its place."
        ),
    )
    # Left out of the document when unset, so a row whose replies named no upstream is stored as it was before the
    # field existed, and an older build reading one that names it keeps it unread.
    served_provider: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "The upstream provider the RESPONSE named as having served this row's token-metered calls (OpenRouter's "
            "reply names the provider it routed to). None = not recorded: the replies named none, a direct "
            "provider's never do, or the row was stored before the field existed; never a guess. A different field "
            "from provider, which names who was called for an external contribution."
        ),
    )
    prompt_tokens: int | None = Field(default=None, ge=0)
    completion_tokens: int | None = Field(default=None, ge=0)
    reasoning_tokens: int | None = Field(
        default=None,
        ge=0,
        description="Reasoning portion of completion_tokens; None when the role reported no split (missing != zero).",
    )
    cost_usd: float | None = Field(
        default=None, ge=0.0, description="Price-at-observation cost for this role; None when no cost was observed."
    )
    price_source: str | None = Field(
        default=None,
        description="Provenance of cost_usd so dollars are re-derivable (e.g. a provider-reported price). None when no cost was observed.",
    )
    call_count: int | None = Field(
        default=None,
        ge=0,
        description="How many calls this role made; None when not counted.",
    )
    provider: str | None = Field(
        default=None,
        description=(
            "WHO was called — a search API, a video API, as the host names it. A different field from price_source, "
            "which is the provenance of a PRICE. None on every token-metered role, and on an "
            "external contribution whose caller could not say."
        ),
    )
    provider_unit: str | None = Field(
        default=None,
        description=(
            "The bare name of the unit provider_units counts, as the provider calls it "
            "('credits', 'quota_units'). None whenever provider_units is."
        ),
    )
    provider_units: int | None = Field(
        default=None,
        ge=0,
        description=(
            "The provider's own weighted metering this role consumed, summed from what each "
            "caller REPORTED and never re-derived from a rate. Comparable ONLY within one "
            "(provider, provider_unit). None on token-metered roles, and wherever the count was "
            "not knowable — never 0 for a count nobody knows, which would claim a free call. 0 is a "
            "count: calls that metered no unit, such as a web search port's answers served without "
            "a search (each a call of the port, no query)."
        ),
    )
    actor_id: str | None = Field(
        default=None,
        description=(
            "The simulated actor this simulator row's calls spoke for, or — for scheduling picks — chose to "
            "speak next. None on every other role, and on scheduling picks that chose nobody (the round "
            "ending, a refused reply)."
        ),
    )
    purpose: StoredSimulatorPurpose | None = Field(
        default=None,
        description=(
            "Which simulator calls this row counts: an actor's 'utterance', or a 'schedule' pick by the "
            "llm_decided turn scheduler. None on every other role."
        ),
    )
    sent_settings: list[ClientRequestSettings] | None = Field(
        default=None,
        description=(
            "The request settings this row's calls were actually SENT with, as their completions reported them "
            "(``sent_settings_of``): every distinct value, in canonical order (``request_settings_order``), one "
            "entry when every call was sent alike. Not part of the row's key, so it never splits a row: calls sent "
            "two ways land in one row holding both. None = unverified: some call the row counts did not report what "
            "it sent, or the row counts no completion a client reported on (background work, an external API)."
        ),
    )
    # The unanswered calls stand beside the row's spend, never inside it: `call_count`, the tokens and the dollars count
    # the answered calls, and a call sent and never answered neither adds to them nor unprices them. Left out of the
    # document when unset, so a row that counted none is stored as it was before the fields existed.
    unanswered_retried: int | None = Field(
        default=None,
        ge=0,
        exclude_if=lambda value: value is None,
        description=(
            "This row's calls a forced tool choice was refused on and that were then asked again unforced and "
            "answered in the same call, counted beside this row's `call_count` (which counts its answered calls) and "
            "never in it: what they cost is in the row, so they explain attempts and latency, never a failure. Counted "
            "per row, never a role's or a cell's total repeated on each row. None = not counted (the engine counts "
            "none on its own rows); 0 = counted, and none."
        ),
    )
    unanswered_lost: int | None = Field(
        default=None,
        ge=0,
        exclude_if=lambda value: value is None,
        description=(
            "This row's calls that were sent and never answered, so the turn they belonged to ended in error (a "
            "timeout, a cancel, a provider error after the request was sent, a stream cut mid-way), counted beside "
            "this row's `call_count` and never in it. Not counted: a call that never reached the provider (a connect "
            "failure, an open circuit), and an auth or payment failure, which is the rig's. Counted per row, never a "
            "role's or a cell's total repeated on each row. None = not counted; 0 = counted, and none."
        ),
    )
    unanswered_reasons: dict[str, int] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "This row's unanswered calls by the host's own reason word ('timeout', 'cancelled', 'http_529'), each "
            "word mapped to how many of them it accounts for, at least 1. Set only beside a counted "
            "unanswered_retried or unanswered_lost, and summing to no more than they do: a call whose host gave no "
            "reason is counted there and not here. None = no reasons were counted."
        ),
    )
    maybe_billed_sends: int | None = Field(
        default=None,
        ge=1,
        exclude_if=lambda value: value is None,
        description=(
            "Sends of this row's calls whose connection broke before any response began and that were sent again: "
            "the provider may have served and billed each, and this row's `cost_usd` holds none of it, so the row's "
            "dollars may undercount by that many calls. Beside `call_count` and never in it. Counted per row. None = "
            "none counted: no send met such a drop, its client counts none, or the row was stored before the field "
            "existed."
        ),
    )

    unpriced_reasons: list[str] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "Why this row's dollars are unknown: each distinct reason its pricer gave for a call it could not price "
            "(a completion's pricing_failure), in the order first seen. Set only beside a cost_usd of None, which is "
            "unknown and never $0. None = no reason was given (the row is priced, or its unpriced calls said "
            "nothing)."
        ),
    )

    @model_validator(mode="after")
    def _unpriced_reasons_explain_an_unknown_cost(self) -> RoleUsage:
        """Refuse reasons beside a known cost, an empty list, or an empty reason.

        :return: The row, unchanged.
        :raises ValueError: ``unpriced_reasons`` is set beside a ``cost_usd``, is empty, or holds an empty reason.
        """
        if self.unpriced_reasons is None:
            return self
        if self.cost_usd is not None:
            raise ValueError("unpriced_reasons says why a row's cost is unknown, and this row's cost_usd is known")
        if not self.unpriced_reasons or not all(self.unpriced_reasons):
            raise ValueError(
                "unpriced_reasons holds at least one reason, none empty; leave it None when none was given"
            )
        return self

    @property
    def answers_nothing(self) -> bool:
        """Whether the row holds only unanswered calls: it counts no answered call, no token, no dollar and no unit,
        and counts calls that went unanswered (``RoleUsageLedger.add_unanswered`` on a key no answered call reached).

        Such a row is no spend at all, so it neither prices nor unprices a total (owner, 2026-10-27: unanswered calls
        add nothing to cost and never unprice it): :func:`~threetears.evals.kernel.usage_capture.blended_cost` and the
        run summary's tallies leave it out, and its counts still reach the bundle's unanswered census. It is no answer
        either (#1238): every reader that reads a row as one skips it.

        The one statement of the rule: a reading of the row (``UsageReading``) carries this value, never restates it.
        """
        # The dollars first: the field every reader of a row reads, so a row that spent some is decided without
        # reading a field its reader never otherwise reads (``test_result_reading_fields.py`` pins what each reads).
        return (
            self.cost_usd is None
            and self.call_count is None
            and self.prompt_tokens is None
            and self.completion_tokens is None
            and self.reasoning_tokens is None
            and self.provider_units is None
            and (self.unanswered_retried is not None or self.unanswered_lost is not None)
        )

    @model_validator(mode="after")
    def _reasons_count_the_unanswered(self) -> RoleUsage:
        """Refuse reasons with no unanswered count beside them, a reason counting no call, or more reasons than calls.

        :return: The row, unchanged.
        :raises ValueError: ``unanswered_reasons`` is set with neither count, counts a reason zero times or less, or
            accounts for more calls than ``unanswered_retried`` and ``unanswered_lost`` count.
        """
        if self.unanswered_reasons is None:
            return self
        if self.unanswered_retried is None and self.unanswered_lost is None:
            raise ValueError("unanswered_reasons counts the reasons of unanswered calls, and the row counts none")
        if any(count < 1 for count in self.unanswered_reasons.values()):
            raise ValueError("each unanswered reason counts the calls it accounts for, at least one")
        counted = (self.unanswered_retried or 0) + (self.unanswered_lost or 0)
        if sum(self.unanswered_reasons.values()) > counted:
            raise ValueError(
                f"unanswered_reasons accounts for {sum(self.unanswered_reasons.values())} calls, more than the "
                f"{counted} the row counts unanswered"
            )
        return self

    @field_validator("sent_settings")
    @classmethod
    def _sent_settings_in_canonical_order(
        cls, sent: list[ClientRequestSettings] | None
    ) -> list[ClientRequestSettings] | None:
        """Put the distinct values into canonical order, refusing an empty list and a repeated value.

        The order is the record's, not the writer's: a host building a row lists the values its calls were sent with
        in whatever order it met them, and one canonical order (:func:`request_settings_order`) makes two rows naming
        the same values equal and their stored form one. A repeat is refused, not merged: the list names each distinct
        value once, so a writer repeating one has counted calls where it was asked for values.

        :param sent: The values as written, or ``None`` (unverified).
        :return: The values in canonical order, or ``None``.
        :raises ValueError: ``sent`` is empty, or repeats a value.
        """
        if sent is None:
            return None
        if not sent:
            raise ValueError("sent_settings lists every distinct value the row's calls were sent with, or is None")
        by_form = {request_settings_order(settings): settings for settings in sent}
        if len(by_form) != len(sent):
            raise ValueError("sent_settings holds each distinct value once")
        return [by_form[form] for form in sorted(by_form)]

    @model_validator(mode="after")
    def _simulator_attribution_is_the_simulators(self) -> RoleUsage:
        """Refuse an actor or a purpose on a row of any role but ``simulator``.

        :return: The row, unchanged.
        :raises ValueError: ``actor_id`` or ``purpose`` is set on a row whose role is not ``simulator``.
        """
        if (self.actor_id is not None or self.purpose is not None) and self.role != "simulator":
            raise ValueError(f"actor_id and purpose attribute simulator calls, not the {self.role!r} role's")
        return self


# =============================================================================
# EvalResult — one test case × one model × one k-iteration
# =============================================================================


#: How a cell's execution ended — the branch the runner took, recorded because the record
#: cannot recover it.
#:
#: This is the one axis of a result's condition that is an OBSERVATION rather than a
#: derivation, which is why it is stored while the judging and scoring axes are resolved at
#: read (:func:`threetears.evals.kernel.result_condition.resolve_result_condition`). Every stored
#: alternative is a *consequence* of the branch rather than the branch: ``usage == []``
#: separates a factory failure from a completed cell only while no completed cell attributes
#: zero roles, and a timed-out cell's rows look like any other cell's. A label derived from a
#: correlate is right until the correlation breaks and silently wrong after.
#:
#:   ``completed``       the cell ran to the end of :func:`~threetears.evals.run.runner.run_one_result`
#:                       — including one that errored, since a candidate whose LLM failed still
#:                       completed the cell. What it says is that nothing was cancelled and no
#:                       measurement was lost.
#:   ``factory_failed``  the candidate factory raised before any candidate turn. Nothing spent, so
#:                       the zero total is a real sum over the run's roles.
#:   ``cell_timeout``    the cell was cancelled from outside on its deadline. Any kind's billed
#:                       spend it had reported through the cell's sink is kept, with the judge
#:                       calls that returned — but the call in flight at the
#:                       deadline never reported, so the total and the rows stop short of it.
#:                       Whose failure it is follows what was pending, on the error fields.
#:   ``seed_failed``     the eval apparatus failed seeding the world — after the factory
#:                       returned a candidate, before any candidate turn. Shares
#:                       ``factory_failed``'s properties (nothing spent, so the zero total is a
#:                       real sum) but not its cause, and the disclosure names the cause: an
#:                       operator told "the candidate factory failed" about a malformed world seed
#:                       seed goes looking in the wrong place. That is the whole reason this is a
#:                       fourth arm rather than a reuse of the third.
#:   ``precondition_failed``
#:                       a precondition the template declared did not hold when the world was
#:                       seeded. Shares the other two pre-turn arms' cost properties and is
#:                       distinct from both in what it says about the apparatus: nothing is
#:                       broken. The rig worked and the world was not the one the probe presumes,
#:                       which makes the observation invalid rather than the harness faulty — and
#:                       an operator sent looking for a bug would not find one. The result's
#:                       ``precondition_outcomes`` name which presumption and what it presumed.
#:   ``apparatus_failed``
#:                       an :class:`~threetears.evals.kernel.host.apparatus.ApparatusError` — a
#:                       replay miss, a corrupt recording, a harness fault — reached the engine
#:                       out of the kind's ``prepare`` or ``invoke``. The cell is excluded (an
#:                       ``apparatus:`` infra error) and the run goes on to the next one. Like
#:                       ``cell_timeout`` it keeps what the kind had reported through the cell's
#:                       sink, and like it the total stops short of whatever was in flight when the
#:                       fault unwound the kind.
#:   ``cancelled``       the run was cancelled while this cell ran. Recorded rather than dropped
#:                       because its spend was real: what the kind had reported, and the judge calls
#:                       that returned, with the same "at least this much" caveat as a deadline.
#:                       Excluded — an infra error names the cancel, or, when the cancel struck the
#:                       judge phase, the dims it cut off are the cell's judge errors.
#:
#: **Storing this is a deliberate departure from the project's derive-don't-store preference**
#: (a `@property` over a persisted field, so the two can never disagree), and the reason is the
#: paragraph above rather than convenience: a derived value would have to read a correlate, and
#: the whole defect this field closes is a read surface reasoning from correlates. Where a
#: derivation IS honest — the judging and scoring axes, which read the judge's own outputs and
#: the error taxonomy — nothing is stored, and that asymmetry is the point.
#:
#: Required on every result: the runner states one at every exit, so it is never inferred from
#: the correlates above.
CellTermination = Literal[
    "completed",
    "factory_failed",
    "cell_timeout",
    "seed_failed",
    "precondition_failed",
    "apparatus_failed",
    "cancelled",
]

#: What a row a run taken up again wrote over its cell's stored row had replaced (``EvalResult.written_over``): ``cut``
#: where some attempt it replaces was cut while it ran (termination ``cancelled``), else ``unanswered`` (a call the
#: account refused, or a model the provider did not serve), each a row that recorded no answer
#: (:func:`~threetears.evals.kernel.result_condition.runs_again`).
WrittenOver = Literal["cut", "unanswered"]


class ConversationStopCause(StrEnum):
    """Why a conversation trial's turn loop stopped — one structural signal, never a reading of prose.

    A different fact from :data:`CellTermination`. Termination says how the CELL ended as work
    (ran to the end, was cancelled, was excluded before any turn); this says why the CONVERSATION
    inside a cell that ran stopped taking turns. A conversation that stopped on a rig fault still
    has ``termination == "completed"``, because the cell ran to its end and recorded the fault.

    Three members end a conversation on its own terms, and they are the only ones:

      ``max_turns``           the template's turn budget was spent.
      ``user_done``           every simulated actor said, in its structured reply, that it had nothing
                              more to say. Each one leaves when it says so, and a closing reply is
                              never delivered to the candidate.
      ``participants_ended``  the session's REAL participants ended it — a witnessed session, which a
                              host observed rather than an engine ran, stopped because the people in
                              it stopped. Its own member rather than ``user_done``, which says a
                              simulator decided, and a witnessed session has no simulator; only
                              :func:`~threetears.evals.run.record_witnessed_cell` records a cell
                              that has no simulator, and it refuses the simulator's two causes.

    Three name a rig fault, and each also puts an infra error on the result, which excludes it:

      ``simulator_error``  the simulated user's call failed or its reply broke the schema.
      ``apparatus_error``  the eval apparatus failed during a turn or a delivery drain.
      ``candidate_error``  the candidate's turn raised out of the harness boundary.

    One was the run's own ceiling, and is no longer produced:

      ``budget_stopped``   a conversation the run's cost cap cut short. The engine no longer cuts a cell short on
                           a ceiling: the cost cap and the metered-call ceiling are read between cells, so a
                           conversation runs to ``max_turns`` or ``user_done`` whatever the run has spent. The
                           value stays, a closed vocabulary on a stored core shape, so a cell an earlier build
                           stored under it still reads.

    There is deliberately no member for a refusal. Whether the candidate refused well is a
    judged property of the transcript, and stopping on the words of a refusal truncated exactly
    the conversations whose refusals the rubric exists to grade. Nor is there one for goal checks
    holding: they grade the end state, and one that holds early ("never called X") would stop a
    pressure conversation at its first refusal, the same truncation by another route.
    """

    MAX_TURNS = "max_turns"
    USER_DONE = "user_done"
    PARTICIPANTS_ENDED = "participants_ended"
    SIMULATOR_ERROR = "simulator_error"
    APPARATUS_ERROR = "apparatus_error"
    CANDIDATE_ERROR = "candidate_error"
    BUDGET_STOPPED = "budget_stopped"


class JudgedArtifact(StrEnum):
    """What a judge reads of a kind's output — the kind's declaration, which picks the judged axes.

    Declared by the kind rather than inferred from what one cell happened to hand back, because
    the axes differ by artifact and a guess fails silently: a document scored on the transcript
    and outcome axes is scored against turns it does not have. With the declaration, a cell that
    contradicts it is a :class:`~threetears.evals.kernel.candidate_kind.CandidateKindDefect`
    and nothing is judged.
    """

    TRANSCRIPT = "transcript"
    """A conversation: the transcript, outcome and rubric axes, each read off the kind's :class:`JudgeEvidence`."""

    DOCUMENT = "document"
    """One document judged against its case material: the rubric axes alone, off the kind's :class:`JudgeEvidence`."""

    UNJUDGED = "unjudged"
    """Nothing a judge reads — the kind's grade is code (``host_measures``); a judged run refuses it."""


class JudgeEvidence(CoreShapeModel):
    """Everything a judge reads about one cell's candidate, rendered by the kind that ran it.

    The engine renders none of it and reads none of it. A judge needs to know what it is
    scoring, what the candidate was working from, and what the candidate produced — and each of
    those is shaped by the kind alone: who the candidate is, which of the facts in play the
    judge should see (a game master's hidden trap, a whisper only one player heard), and how a
    turn, a tool call or a page reads as text. So a judged kind hands back all three as strings,
    and this one object is both what the judge is sent and what a re-judge later re-sends,
    because it is stored on the cell's :class:`EvalTrace`.

    Every judged kind — :attr:`JudgedArtifact.TRANSCRIPT` and :attr:`JudgedArtifact.DOCUMENT`
    alike — renders one for every non-empty output, and an unjudged kind renders none. The
    declaration, not this object, decides which axes are scored.

    Plain ``BaseModel`` rather than the eval base: every field is rendered text, whose
    whitespace is part of what the judge reads.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    subject: str | None = None
    """Who or what is under test, as the judge should know it — the candidate's brief, its style,
    its standing instructions. ``None`` when the artifact speaks for itself, as a document
    judged against its source does."""

    case_material: str = Field(min_length=1)
    """What the candidate's output is judged against: the source a document was produced from,
    or the facts of a scenario the judge must know to score a conversation — including those
    the candidate's interlocutors never saw."""

    artifact: str = Field(min_length=1)
    """The candidate's output as the judge should read it: a document, or a conversation's
    transcript in whatever form the kind renders turns, tool calls and their results."""

    inputs: VerbatimJsonObject | None = Field(default=None, exclude_if=lambda value: value is None)
    """What the three strings were rendered from, as structured values, where the kind renders them from inputs it
    can name: the report writer's page names its stored document's digest, the content-derived snapshot id it was
    written over and its open findings' digest. ``None`` (left out of the document) where the strings are the
    input themselves, as a conversation's transcript is.

    A recorded judge call over evidence that names its inputs is keyed by them instead of by its prompt
    (:class:`~threetears.evals.testing.RecordedCompletions`), so a word the package prints differently on the page
    moves no recording. These inputs, together with the package's own rendering code, must determine all three
    strings: anything else that can change them belongs in ``inputs``, or a changed question replays a stale answer.
    It is in no fingerprint: :func:`fingerprint_judged_output` hashes the three strings alone. Recording keys are over
    the inputs (what was asked) and label keys over what was read, so a label does not carry across a re-render."""


# =============================================================================
# Claim evidence, grades and tallies — what claim grading stores (#1287)
# =============================================================================
#
# Beside JudgeEvidence, never on it: a field there would enter every rubric label key (fingerprint_judged_output
# hashes its whole dump) and ride along with every batch read of judge evidence. Each shape is frozen and keeps its
# strings as written, as JudgeEvidence does: a quote is checked verbatim against what it quotes, so whitespace is part
# of what was read. A segment is the extractor's own Segment (schema.claims), whose excerpts are slices of its text.

#: The closed vocabularies of a claim's grade, each written inline on its field and listed closed in
#: :mod:`~threetears.evals.schema.versioning`: a claim's ``scope`` (``world``, graded for truth, or ``session``, about
#: the output or session itself), its ``verdict`` (``supported``, ``contradicted``, ``unverifiable``,
#: ``true_ungrounded``), what decided it (``graded_against``: ``case`` or ``web``), who nominated it for the web check
#: (``nominated_by``: ``judge``, for a claim it doubts, or ``criterion``, for one it does not that a web budget
#: nominating ``uncited`` claims sent; never the arm's pages), whether the web checked it (``web``: ``checked``,
#: ``skipped_cap``, ``lost``, ``none``), what a web check found (``true``, ``false``, ``inconclusive``), a citation's
#: ``stance`` (``supports``, ``contradicts``) and a call's ``role`` (``extract``, ``truth``, ``ground``, ``repair``,
#: ``web``).

#: Why a cell lost a claim criterion's readings, which the cell keeps for every other reading: ``cut_short`` (a reply
#: the provider cut off), ``unreadable`` (a reply that would not parse after its retries), ``repair_budget_spent``
#: (more items the extractor listed dropped than its ceiling allows, each still failing its checks after its repairs or
#: past the repair budget, :data:`CLAIM_DROPPED_SHARE`; or a truth answer still failing after its repairs, or past the
#: budget; never a ground citation, which leaves its claim unresolved instead), ``unresolved_over_ceiling`` (more of a cell's asserted specific claims were left
#: unresolved by the ground step than the larger of 10% of them or 2 claims: only the ground step is lost, as
#: :attr:`ClaimTally.ground_loss`, so a grader whose citations mostly fail reads as lost and never as ungrounded claims),
#: ``provider_error`` (the judge's provider failed a call, or a completion broke the protocol),
#: ``protocol_defect`` (a ground call's completion broke the protocol: the host's client is at fault, and only the
#: ground step is lost, as :attr:`ClaimTally.ground_loss`, since a defect in any other step fails the run),
#: ``documents_undeclared`` (a criterion naming ``grounded_in`` met a cell whose evidence declares no documents, None
#: rather than empty: nothing says what the candidate was given, so only the ground step is lost, never asked, and
#: truth stands),
#: ``port_error`` (the web port failed), ``cost_cap`` (the run's cost cap set the criterion aside, or had too little
#: left for its next call), ``hold_exceeded`` (a call would have spent past the ceiling the criterion was priced and
#: held at: a reply outgrew what its price assumed, which is the pricing's miss, never the cap's), ``deadline`` (the
#: cell's deadline struck inside it), ``evidence_over_cap`` (the claims payload would not fit
#: :data:`CLAIM_TRACE_BYTES`) or ``trace_lost`` (the trace holding its grade could not be written). An open
#: vocabulary: a reader counts every loss, a reason it does not know by name. One value is no loss:
#: ``trace_pending`` (:data:`CLAIM_PENDING`), a row written before its trace whose trace write is not yet known to
#: have landed; it reads as not yet known, never lost. Its grade is on the trace whenever the trace landed, so it is
#: recovered without a call, when its run's holding ends, when the run is taken up and on a re-judge: its tally is
#: recomputed from the stored grade, which records its ground step's loss (:attr:`ClaimGrade.ground_loss`), so a lost
#: groundedness is never read as lost truth; and once the run's writes are done a pending criterion whose trace was
#: never stored is lost (``trace_lost``).
ClaimLoss = str

#: A value of :data:`ClaimLoss` this build knows, as a type: what this build writes.
KnownClaimLoss = Literal[
    "cut_short",
    "unreadable",
    "repair_budget_spent",
    "unresolved_over_ceiling",
    "provider_error",
    "protocol_defect",
    "documents_undeclared",
    "port_error",
    "cost_cap",
    "hold_exceeded",
    "deadline",
    "evidence_over_cap",
    "trace_lost",
    "trace_pending",
]

#: The one value of :data:`ClaimLoss` that is no loss: a criterion whose tally waits on its trace's write, which every
#: reader takes as not yet known, never as a lost criterion.
CLAIM_PENDING: Final = "trace_pending"

#: The claim losses this build knows, in the order its readers list them.
CLAIM_LOSSES: Final[tuple[str, ...]] = get_args(KnownClaimLoss)

#: The type of a stored claim loss: one of :data:`CLAIM_LOSSES`, or, on a newer minor's stored read, one it added.
StoredClaimLoss = Annotated[ClaimLoss, known_unless_newer_minor("claim loss", CLAIM_LOSSES)]

#: The most characters a web check's quote holds, and a citation's in a grade stored before citations named ids: one
#: sentence or table row.
CLAIM_QUOTE_CHARS: Final[int] = 300

#: The share of a cell's asserted specific claims its ground step may leave unresolved before the step is lost
#: (``unresolved_over_ceiling``): past it, the grader, not the candidate, is what the unresolved claims measure.
CLAIM_UNRESOLVED_SHARE: Final = Fraction(1, 10)

#: The fewest unresolved asserted specific claims that may lose a cell's ground step, whatever their share: a cell of a
#: few claims is not lost to one or two citations the grader could not repair.
CLAIM_UNRESOLVED_FLOOR: Final[int] = 2

#: The share of the items a cell's extraction listed it may drop before the criterion is lost (``repair_budget_spent``):
#: an item whose excerpt or ``restates`` quote still fails its checks after its repairs, or that the repair budget
#: leaves un-asked, is dropped and counted (:attr:`ClaimGrade.dropped`); past the share, the extractor, not the
#: candidate, is what the drops measure.
CLAIM_DROPPED_SHARE: Final = Fraction(1, 10)

#: The fewest dropped items that may lose a cell's criterion, whatever their share: a cell of a few items is not lost to
#: one or two the extractor could not repair.
CLAIM_DROPPED_FLOOR: Final[int] = 2

#: Which claim step raised the loss a cell records for a criterion (:attr:`EvalResult.claim_failure_steps`):
#: ``extract`` (the extractor: a reply cut short or unreadable, or more items dropped than its ceiling) or ``truth``
#: (the verify step's truth batch, its re-ask or a truth repair). A loss no claim step raised (the cost cap, a hold, the
#: deadline, the trace's cap or write, a provider's or a port's failure) has none. A ground or web step's failure costs
#: that step alone (:attr:`ClaimTally.ground_loss`, ``web_loss``), never the criterion, so it is no value here. An open
#: vocabulary: a reader names a step it does not know rather than folding it into one it knows.
ClaimFailureStep = str

#: A value of :data:`ClaimFailureStep` this build knows, as a type: what this build writes.
KnownClaimFailureStep = Literal["extract", "truth"]

#: The claim failure steps this build knows, in the order the steps run.
CLAIM_FAILURE_STEPS: Final[tuple[str, ...]] = get_args(KnownClaimFailureStep)

#: The type of a stored claim failure step: one of :data:`CLAIM_FAILURE_STEPS`, or, on a newer minor's stored read, one
#: it added.
StoredClaimFailureStep = Annotated[
    ClaimFailureStep, known_unless_newer_minor("claim failure step", CLAIM_FAILURE_STEPS)
]

_CLAIM_RECORD = ConfigDict(extra="forbid", frozen=True)

#: The most of a claim reader's defect a tally records (:attr:`ClaimTally.derived_unread`): enough to name the reader,
#: the exception and its message; the full traceback is the operator's log line.
CLAIM_READER_DEFECT_CHARS: Final = 500


def _serialized_bytes(value: object) -> int:
    """How many bytes ``value`` takes as UTF-8 JSON, as a store would hold it."""
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _not_blank(text: str, what: str) -> str:
    """Refuse text that is empty or whitespace alone.

    :raises ValueError: It is.
    """
    if not text.strip():
        raise ValueError(f"{what} is blank")
    return text


class TextSpan(CoreShapeModel):
    """A stretch of a text, by character offsets: from ``start`` up to ``end``, which is excluded."""

    model_config = _CLAIM_RECORD

    start: int = Field(ge=0)
    end: int = Field(ge=1)

    @model_validator(mode="after")
    def _ends_after_it_starts(self) -> Self:
        """:raises ValueError: ``end`` is not past ``start``."""
        if self.end <= self.start:
            raise ValueError(f"a span ends past where it starts, and this one runs {self.start} to {self.end}")
        return self

    def within(self, text: str, what: str) -> None:
        """Refuse a span that runs past the end of ``text``.

        :param text: The text it is a span of.
        :param what: What it spans, for the refusal.
        :raises ValueError: It runs past it.
        """
        if self.end > len(text):
            raise ValueError(f"a span of {what} ends at {self.end}, past its {len(text)} characters")


#: How a text map's span piece reads its stretch of a source document (:attr:`TextMapPiece.decoder`), versioned by
#: ``@<n>``: ``identity@1``, the stretch is the text itself, character for character; ``json_string@1``, the stretch is
#: the content of a JSON string, without its quotes, which decodes to the text (a span may cover part of a string if it
#: splits no escape, and its positions count each escape as written). An open vocabulary: 3tears reads a decoder only
#: to check a span's lengths, and has no length rule for a decoder it does not know; whoever holds a source decodes it.
TextDecoder = str

#: A value of :data:`TextDecoder` this build knows, as a type.
KnownTextDecoder = Literal["identity@1", "json_string@1"]

#: The text decoders this build knows, in the order its readers list them.
TEXT_DECODERS: Final[tuple[str, ...]] = get_args(KnownTextDecoder)

#: The type of a stored text decoder: one of :data:`TEXT_DECODERS`, or, on a newer minor's stored read, one it added.
StoredTextDecoder = Annotated[TextDecoder, known_unless_newer_minor("text decoder", TEXT_DECODERS)]

#: The most pieces one text map holds. A host's largest maps run to a few thousand pieces; past this, a map is
#: refused rather than stored. Forward compatibility: raising it is not additive for the trace. A build reads a stored
#: map under its own cap, its newer-minor tolerance included, so an older build refuses a newer trace whose map holds
#: more pieces than the older cap: raise it only with a major, or with the rollback note that older builds cannot read
#: such traces.
TEXT_MAP_PIECES: Final[int] = 16_384

#: A source document's id in a text map: ``doc_`` and the SHA-256 of the document's exact text, encoded as UTF-8, in
#: lowercase hex.
_SOURCE_DOCUMENT_ID = re.compile(r"doc_[0-9a-f]{64}")

#: A rule piece's label: a lowercase name, ``@`` and a version, a whole number from 1 (``excerpt@1``). Forward
#: compatibility: widening it is not additive. Every build checks a stored label against its own grammar, with no
#: newer-minor tolerance (only the decoder has one), so an older build refuses a newer trace carrying a label its
#: grammar does not admit. Widen it only with a major, or by first giving the label a newer-minor tolerance in a minor
#: of its own; narrowing it refuses labels hosts already store.
_RULE_LABEL = re.compile(r"[a-z][a-z0-9_.-]*@[1-9][0-9]*")


class TextMapPiece(CoreShapeModel):
    """One piece of a text map: the stretch of the evidence document's text at :attr:`at`, and where it came from.

    Exactly one of three kinds: a **span** of a source document (``from`` and :attr:`decoder`, and :attr:`document`
    where it is not the map's default), a **literal** the host wrote (:attr:`literal`), or the text a **rule** of the
    host's wrote (:attr:`rule` and :attr:`text`). The text map checks each piece (:class:`TextMap`), naming it by its
    place in the map, and the evidence document checks the pieces against its text.

    Forward compatibility: a new decoder is an additive minor (:data:`TextDecoder` is an open vocabulary), and so is a
    new optional field on a piece, which an older build keeps under its newer-minor tolerance. A new piece KIND is a
    major: an older build refuses a piece that is none of the three it knows (or reads its fields as a kind they are
    not), so no minor can add one.
    """

    #: A typed caller builds a span by keyword, ``TextMapPiece(at=..., from_=...)``: ``from`` is a Python keyword, and
    #: type checkers name the constructor's parameters by a field's ``alias``, so the field declares only a
    #: ``validation_alias``. Pydantic reads a constructor's keywords as it reads a sent piece, so reading by the
    #: field's name lets ``from_`` in from the wire too, where it is read as ``from`` and written back as ``from``.
    model_config = ConfigDict(extra="forbid", frozen=True, validate_by_name=True, validate_by_alias=True)

    at: tuple[int, int] = Field(
        description="Where the piece sits in the evidence document's text: [start, end), in code points (Python `str` "
        "indices), never UTF-16 units or bytes."
    )
    from_: tuple[int, int] | None = Field(
        default=None,
        validation_alias="from",
        exclude_if=lambda value: value is None,
        description="A span's stretch of its source document: [start, end), in code points of the source's text, as "
        "its decoder counts them; written as `from`, read as `from` (or `from_`), and built by keyword as `from_`. Left "
        "out of any other piece.",
    )
    decoder: StoredTextDecoder | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="How a span's stretch of its source reads as the text at `at` (TEXT_DECODERS): `identity@1`, the "
        "stretch is the text, so the two are one length; `json_string@1`, the stretch is a JSON string's content, "
        "escapes as written, so it is at least as long. Left out of any other piece.",
    )
    document: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="A span's source document, where it is not the map's default (`TextMap.document`), named as that "
        "is: `doc_` and the SHA-256 of its exact UTF-8. Left out of any other piece.",
    )
    literal: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="A literal: text the host wrote itself (a template's words, a computed value), exactly the text "
        "at `at`. It reaches no source. Left out of any other piece.",
    )
    rule: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="A rule piece's label, `<name>@<version>` (`excerpt@1`): the host's rule that wrote `text`, such "
        "as the joiner between excerpts. Its grammar is `[a-z][a-z0-9_.-]*@[1-9][0-9]*`: a lowercase letter, then "
        "lowercase letters, digits, `_`, `.` or `-`, then `@` and a version, a whole number from 1. A name only: one "
        "rule writes several texts, which 3tears does not hold. Left out of any other piece.",
    )
    text: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The text the rule wrote, exactly the text at `at`. Left out of any other piece.",
    )

    @model_serializer(mode="wrap")
    def _from_as_written(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """Write a span's stretch under ``from``, as a host sends it, whatever the dump's alias setting: ``from`` is a
        Python keyword, so the field is ``from_``."""
        dumped: dict[str, Any] = handler(self)
        if "from_" in dumped:
            return {("from" if key == "from_" else key): value for key, value in dumped.items()}
        return dumped


def _piece_kind(piece: TextMapPiece) -> Literal["span", "literal", "rule"] | None:
    """Which of the three kinds ``piece`` is, or None where its fields make it none, or more than one, or a kind short
    of a field it needs."""
    span = piece.from_ is not None or piece.decoder is not None or piece.document is not None
    literal = piece.literal is not None
    rule = piece.rule is not None or piece.text is not None
    if span + literal + rule != 1:
        return None
    if span:
        return "span" if piece.from_ is not None and piece.decoder is not None else None
    if rule:
        return "rule" if piece.rule is not None and piece.text is not None else None
    return "literal"


def _source_document_refusal(document: str) -> str | None:
    """Why ``document`` is no source document id, or None when it is one."""
    if _SOURCE_DOCUMENT_ID.fullmatch(document):
        return None
    return (
        f"names its source document {document!r}, and a source document is named `doc_` and the SHA-256 of its exact "
        "UTF-8 text, in lowercase hex"
    )


def _place_refusal(place: int, pieces: Sequence[TextMapPiece]) -> str | None:
    """Why the piece at ``place`` in ``pieces`` is empty or not where the piece before it ends, or None when neither.

    :return: The rule it breaks, worded to follow ``text map piece <n>``.
    """
    start, end = pieces[place].at
    if end <= start:
        return f"is empty: it runs {start} to {end}, and every piece covers at least one character"
    if not place:
        return None if start == 0 else f"starts at {start}: the first piece starts at 0"
    before_start, ended = pieces[place - 1].at
    if start == ended:
        return None
    if start < before_start or (start > ended and any(later.at[0] == ended for later in pieces[place + 1 :])):
        return (
            f"starts at {start}, and the piece before it runs {before_start} to {ended}: the pieces are out of order, "
            "and they run in the order of the text"
        )
    if start > ended:
        return f"starts at {start}, past {ended}, where the piece before it ends: the pieces leave a gap"
    return f"starts at {start}, inside the piece before it, which ends at {ended}: the pieces overlap"


def _span_refusal(piece: TextMapPiece) -> str | None:
    """Why a span piece's stretch of its source is no range, has a length its decoder cannot give, or names no source
    document id; None when none of those.

    :return: The rule it breaks, worded to follow ``text map piece <n>``.
    """
    assert piece.from_ is not None  # a span reads a stretch (_piece_kind)
    (source_start, source_end), (start, end) = piece.from_, piece.at
    read, shown = source_end - source_start, end - start
    if not 0 <= source_start < source_end:
        return (
            f"reads its source from {source_start} to {source_end}, and a span reads [start, end) with 0 <= start < end"
        )
    if piece.decoder == "identity@1" and read != shown:
        return (
            f"reads {read} characters of its source through identity@1 for {shown} characters of text, and identity@1 "
            "reads them one for one"
        )
    if piece.decoder == "json_string@1" and read < shown:
        return (
            f"reads {read} characters of its source through json_string@1 for {shown} characters of text, and a JSON "
            "string's escapes only lengthen it"
        )
    return None if piece.document is None else _source_document_refusal(piece.document)


def _piece_refusal(place: int, pieces: Sequence[TextMapPiece]) -> str | None:
    """Why the piece at ``place`` in ``pieces`` cannot stand there, or None when it can.

    :return: The rule it breaks, worded to follow ``text map piece <n>``.
    """
    piece = pieces[place]
    kind = _piece_kind(piece)
    if kind is None:
        return (
            "is not exactly one of a span (`from` and `decoder`, with an optional `document`), a literal (`literal`) "
            "or a rule (`rule` and its `text`)"
        )
    if refusal := _place_refusal(place, pieces):
        return refusal
    if kind == "rule" and piece.rule is not None and not _RULE_LABEL.fullmatch(piece.rule):
        return f"names its rule {piece.rule!r}, and a rule is labelled `<name>@<version>`, as `excerpt@1`"
    return _span_refusal(piece) if kind == "span" else None


class TextMap(CoreShapeModel):
    """How an evidence document's text was made from its sources: the host's map from the text a candidate was shown
    onto the documents it was cut, excerpted or rendered from (:attr:`EvidenceDocument.source`).

    Stored as the host sent it, and read by nothing that grades: it is provenance alone, so a citation in the text can
    be followed to a source by whoever holds the sources. 3tears checks what it can without them; whoever holds a
    source checks each span against it through its decoder.
    """

    model_config = _CLAIM_RECORD

    document: str = Field(
        description="The default source document, which a span reads where it names no `document` of its own: `doc_` "
        "and the SHA-256, in lowercase hex, of the source's text exactly as its UTF-8 encoding holds it (no "
        "normalization, no trimming, no line-ending change). For a response body in UTF-8 with no byte-order mark, "
        "kept as decoded, it equals the search fetch record's `body_sha256` behind `doc_`, which joins a map to the "
        "fetch it read."
    )
    pieces: tuple[TextMapPiece, ...] = Field(
        description="The pieces, in order, covering the text exactly: the first starts at 0, each starts where the one "
        f"before it ends, and the last ends at the text's length. At most TEXT_MAP_PIECES ({TEXT_MAP_PIECES})."
    )

    @model_validator(mode="after")
    def _pieces_in_order(self) -> Self:
        """Refuse a map whose default document is no source document id, that holds no piece or more than
        :data:`TEXT_MAP_PIECES`, or a piece that is none or several of the three kinds, empty, not where the piece
        before it ends, a rule with a malformed label, or a span whose stretch is no range, whose length its decoder
        cannot give, or whose document is no source document id; each piece named by its place in the map.

        :raises ValueError: One of those.
        """
        if refusal := _source_document_refusal(self.document):
            raise ValueError(f"a text map {refusal}")
        if not self.pieces:
            raise ValueError("a text map holds at least one piece, since it covers a text that is never empty")
        if len(self.pieces) > TEXT_MAP_PIECES:
            raise ValueError(
                f"a text map holds {len(self.pieces)} pieces, and TEXT_MAP_PIECES allows {TEXT_MAP_PIECES}: piece "
                f"{TEXT_MAP_PIECES} is past the cap"
            )
        for place in range(len(self.pieces)):
            if refusal := _piece_refusal(place, self.pieces):
                raise ValueError(f"text map piece {place} {refusal}")
        return self


class EvidenceDocument(CoreShapeModel):
    """One document a cell's claims may be checked against: case evidence, or one the candidate itself was given."""

    model_config = _CLAIM_RECORD

    id: str = Field(min_length=1, description="Its id, unique in the cell's evidence.")
    provenance: EvidenceProvenance = Field(description="`case`, the same for every arm, or `run`, this cell's own.")
    title: str = Field(min_length=1, description="Its title; a kind that truncated it says so here.")
    url: str | None = Field(default=None, min_length=1, description="Where it was read, when it has an address.")
    text: str = Field(min_length=1, description="Its text, as read; every quote of it is checked against this.")
    overrides: tuple[str, ...] = Field(
        default=(),
        exclude_if=lambda ids: not ids,
        description="The case documents this case document overrides, by id: where it and one of them bear on a claim "
        "with opposite stances, its own stance decides (house rules over a rulebook, an erratum over its text, a "
        "policy update over the old policy). Where it is silent, the other's stands. Precedence follows the chain: a "
        "document overrides what the documents it overrides override. It never reaches the case key's facts, which "
        "are no document: a key fact an overriding document contradicts is a conflict, asked again and, while still "
        "cited on both sides, read unverifiable, so keep key facts to the values in force. Empty (left out) for a "
        "document that overrides none, and always for a `run` document.",
    )
    source: TextMap | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The host's map from `text` onto the documents it was cut, excerpted or rendered from: a span of a "
        "source read through a decoder, a literal the host wrote, or the text a rule of the host's wrote, piece by "
        "piece. Checked against `text` when built: the pieces cover it exactly, in order, and every literal's and "
        "rule's text is the text at its place. Provenance only, stored and returned as sent: no grade, fingerprint, "
        "digest, identity or pooling key reads it, so adding or fixing one moves none. It yields at the byte caps: "
        "documents are measured against CLAIM_DOCUMENT_BYTES, and the trace against CLAIM_TRACE_BYTES, without their "
        "maps for every decision (the trace's with the bytes of a drop's record reserved, mapped or not), and where "
        "the trace would not also hold its maps, every map in the cell is dropped before it is stored and the drop "
        "recorded (`ClaimEvidence.maps_dropped`); a stored trace is read as stored, maps and all, until it is next written. "
        "None (left out): the host sent none, or its map was dropped.",
    )

    @field_validator("text", mode="after")
    @classmethod
    def _text_not_blank(cls, text: str) -> str:
        return _not_blank(text, "an evidence document's text")

    @model_validator(mode="after")
    def _source_maps_the_text(self) -> Self:
        """Refuse a text map whose pieces end short of the text or past it, or a literal or rule piece whose text is
        not the text at its place; each piece named by its place in the map. The map checks the rest itself
        (:class:`TextMap`).

        :raises ValueError: One of those.
        """
        if self.source is None:
            return self
        pieces = self.source.pieces
        if (ends := pieces[-1].at[1]) != len(self.text):
            raise ValueError(
                f"evidence document {self.id!r}'s text map ends at {ends} (piece {len(pieces) - 1}), and its text is "
                f"{len(self.text)} characters long: the pieces cover the text exactly"
            )
        for place, piece in enumerate(pieces):
            written = piece.literal if piece.literal is not None else piece.text
            start, end = piece.at
            if written is not None and written != self.text[start:end]:
                kind = "literal" if piece.literal is not None else f"rule {piece.rule!r}"
                raise ValueError(
                    f"evidence document {self.id!r}'s text map piece {place} is a {kind} reading {written!r}, and the "
                    f"text from {start} to {end} reads {self.text[start:end]!r}: a literal's or a rule's text is the "
                    "text at its place, exactly"
                )
        return self

    @model_validator(mode="after")
    def _overrides_other_case_documents(self) -> Self:
        """Refuse an override on a `run` document, of itself, of a blank id, or of one id twice.

        :raises ValueError: One of those.
        """
        if not self.overrides:
            return self
        if self.provenance != "case":
            raise ValueError(
                f"evidence document {self.id!r} is a {self.provenance} document and overrides "
                f"{', '.join(map(repr, self.overrides))}: only case evidence, the same for every arm, overrides"
            )
        if self.id in self.overrides:
            raise ValueError(f"evidence document {self.id!r} overrides itself")
        if any(not other.strip() for other in self.overrides):
            raise ValueError(f"evidence document {self.id!r} overrides a blank id")
        if twice := sorted({other for other in self.overrides if self.overrides.count(other) > 1}):
            raise ValueError(f"evidence document {self.id!r} overrides {', '.join(map(repr, twice))} more than once")
        return self


def document_precedence(documents: Sequence[EvidenceDocument]) -> Mapping[str, frozenset[str]]:
    """Which of ``documents`` each one overrides, by id, following the chain: a document overrides the ones it names
    and every one they override in turn. A document that overrides none is not listed.

    :param documents: A cell's evidence documents.
    :return: Each overriding document's id, and the ids of every document it overrides.
    :raises ValueError: An override names a document ``documents`` do not hold or a `run` document, or overrides run
        in a cycle, which would leave no document's stance standing; each named.
    """
    by_id = {document.id: document for document in documents}
    for document in documents:
        if unknown := [other for other in document.overrides if other not in by_id]:
            raise ValueError(
                f"evidence document {document.id!r} overrides {', '.join(map(repr, unknown))}, which the cell's "
                "evidence does not hold"
            )
        if fetched := [other for other in document.overrides if by_id[other].provenance != "case"]:
            raise ValueError(
                f"evidence document {document.id!r} overrides {', '.join(map(repr, fetched))}, a run document: only "
                "case evidence, the same for every arm, is overridden"
            )
    below: dict[str, frozenset[str]] = {}

    def overridden(at: str, path: tuple[str, ...]) -> frozenset[str]:
        """Every document ``at`` overrides; ``path`` is the chain of documents walked down to it."""
        if at in path:
            cycle = [*path[path.index(at) :], at]
            raise ValueError(f"evidence documents override in a cycle: {' -> '.join(map(repr, cycle))}")
        if at not in below:
            reached: set[str] = set()
            for other in by_id[at].overrides:
                reached |= {other, *overridden(other, (*path, at))}
            below[at] = frozenset(reached)
        return below[at]

    return MappingProxyType({document.id: overridden(document.id, ()) for document in documents if document.overrides})


class ClaimEvidence(CoreShapeModel):
    """What a cell's claims are listed from and graded against, as its kind rendered it.

    Stored on the cell's trace (:attr:`EvalTrace.claim_evidence`), beside its judge evidence and never in it, so no
    per-cell dimension's judge or label key reads it. A unit dimension's judge reads its segments and
    :attr:`unit_material` (:func:`~threetears.evals.kernel.unit_rubric.unit_judge_evidence`). The case's key facts are
    not here: the engine reads them off the case.

    **What is provenance here, in one place.** A document's text map, and the record of the maps' drop, are a host's
    provenance and decide nothing: :attr:`DOCUMENT_PROVENANCE` names a document's provenance fields,
    :meth:`provenance_free` is the evidence as every digest reads it, :meth:`measured` as every cap decision measures
    it, and :meth:`without_maps` as it is stored where its maps would not fit. Every reader that sets provenance aside
    (the evidence digest, the claims payload's size and the trace's cap, the documents' cap, a re-cut's comparison)
    reads it through these, so a provenance field added later is set aside everywhere at once.

    :attr:`unit_material` is not provenance: a unit dimension's judge is graded on it. But no claims call reads it, so
    no digest of what a claim was graded on does either; it is stored, so every cap decision counts it.
    """

    model_config = _CLAIM_RECORD

    #: The fields of an evidence document that are a host's provenance, never evidence: its text map.
    DOCUMENT_PROVENANCE: ClassVar[frozenset[str]] = frozenset({"source"})

    segmentation: str = Field(
        min_length=1,
        description="The host's name for how it cut the output into segments and units; change it whenever the "
        "cutting changes, since it sets every per-unit denominator.",
    )
    segments: tuple[Segment, ...] = Field(
        description="The output, cut, in the order it reads. Empty: the candidate said nothing in an output that holds "
        "other parties' lines (a candidate cut off, or given no turn), so the cell is graded with no call and carries "
        "no claim reading, never a reading of 0 (`ClaimTally.silent`)."
    )
    documents: tuple[EvidenceDocument, ...] | None = Field(
        default=None,
        description="The documents claims may be checked against. Empty: the candidate was given or fetched none, "
        f"which is recorded. None: not declared. At most CLAIM_DOCUMENT_BYTES ({CLAIM_DOCUMENT_BYTES}) serialized, "
        "measured without their text maps.",
    )
    session: VerbatimJsonObject | None = Field(
        default=None,
        description="The run's own record (a play order, a game state), host-shaped, for a host's reading of session "
        "claims against it: stored as written, read by no prompt and by nothing in the engine.",
    )
    unit_material: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="What a unit dimension's judge (`EvalTemplate.unit_rubric`) must know of this cell beside its case "
        "material, such as what the candidate looked up: one text for the whole cell, joined to the end of the "
        "case material in every unit's call (`unit_judge_evidence`), as written but for whitespace at its end. Give it "
        "whole and never cut by unit: a unit that tells another unit's story is caught only by a judge shown both. No "
        "per-cell judge and no claims call reads it, so it moves no claim grade's digest; it counts towards "
        "CLAIM_TRACE_BYTES. None (left out): the judge reads the case material alone.",
    )
    maps_dropped: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description="Whether the engine dropped every document's text map (`EvidenceDocument.source`) before storing "
        "the cell's trace, because with them its claims payload would have passed CLAIM_TRACE_BYTES. A map yields to "
        "everything else at the caps, so its drop costs no grade, web check or reading, and is recorded here and on "
        "each tally (`ClaimTally.maps_dropped`), which a report names as a caveat. Left out while False.",
    )

    @field_validator("unit_material", mode="after")
    @classmethod
    def _unit_material_not_blank(cls, text: str | None) -> str | None:
        return None if text is None else _not_blank(text, "a cell's unit material")

    @model_validator(mode="after")
    def _units_numbered_and_documents_capped(self) -> Self:
        """Refuse units not numbered 0..n-1 with no gap (the extractor's own rule; a unit may span several segments),
        two documents of one id, an override of a document it does not hold or of a `run` document, overrides that
        run in a cycle, documents over their share of the trace, measured without their maps, or a drop of the maps
        recorded beside a document that still carries one.

        :raises ValueError: One of those.
        """
        if self.maps_dropped and self._carries_provenance():
            raise ValueError("claim evidence records its text maps dropped, and a document still carries one")
        units = sorted({segment.unit for segment in self.segments if segment.unit is not None})
        if units != list(range(len(units))):
            raise ValueError(
                f"a cell's units are numbered 0..n-1 with no gap, each in at least one segment, and its segments carry "
                f"the units {units}"
            )
        documents = self.documents or ()
        ids = [document.id for document in documents]
        if twice := sorted({doc_id for doc_id in ids if ids.count(doc_id) > 1}):
            raise ValueError(f"evidence documents {', '.join(map(repr, twice))} each appear more than once")
        document_precedence(documents)
        # Measured without the maps, which yield at every cap: a map never costs a document its place.
        held = _serialized_bytes(
            [document.model_dump(mode="json", exclude=set(self.DOCUMENT_PROVENANCE)) for document in documents]
        )
        if held > CLAIM_DOCUMENT_BYTES:
            raise ValueError(
                f"a cell's evidence documents take {held} bytes, and CLAIM_DOCUMENT_BYTES allows {CLAIM_DOCUMENT_BYTES}; "
                "the kind truncates them to fit and says so in each title"
            )
        return self

    def without_maps(self) -> ClaimEvidence:
        """This evidence with every document's text map dropped and the drop recorded (:attr:`maps_dropped`), as the
        engine stores it where the maps would not fit the trace; itself where it carries no map.

        :return: The evidence.
        """
        documents = self.documents or ()
        if not self._carries_provenance():
            return self
        cleared = dict.fromkeys(self.DOCUMENT_PROVENANCE)
        return self.model_copy(
            update={
                "documents": tuple(document.model_copy(update=cleared) for document in documents),
                "maps_dropped": True,
            }
        )

    def provenance_free(self) -> dict[str, Any]:
        """This evidence as every digest reads it: its JSON dump without its documents' provenance
        (:attr:`DOCUMENT_PROVENANCE`) and without the record of the maps' drop, so a map added, fixed or dropped moves
        no digest; and without :attr:`unit_material`, which no claims call reads.

        :return: The dump.
        """
        return self.model_dump(mode="json", exclude_none=False, exclude=self._outside_the_digest())

    def measured(self) -> dict[str, Any]:
        """This evidence as every cap decision measures it: as it would be stored with its maps dropped, its documents
        without their provenance and the record of a drop counted as written, whether or not one is. A decision so
        reserves the record's bytes, and a stored payload (maps dropped, the drop recorded) is never larger than the
        size it was decided at; evidence with maps and without them is decided alike. The unit material is counted
        where the cell has one: it is stored beside the rest.

        :return: The dump the decision measures.
        """
        material = {} if self.unit_material is None else {"unit_material": self.unit_material}
        return {**self.provenance_free(), **material, "maps_dropped": True}

    def _carries_provenance(self) -> bool:
        """Whether any document holds a provenance field (:attr:`DOCUMENT_PROVENANCE`) set."""
        return any(
            getattr(document, name) is not None
            for document in self.documents or ()
            for name in self.DOCUMENT_PROVENANCE
        )

    def _outside_the_digest(self) -> dict[str, Any]:
        """The dump's exclusion of what no claim is graded on: each document's provenance, the record of the maps' drop,
        and the unit material."""
        return {
            "documents": {"__all__": set(self.DOCUMENT_PROVENANCE)},
            "maps_dropped": True,
            "unit_material": True,
        }


def _spans_beside_ids(ids: tuple[str, ...], spans: tuple[TextSpan | None, ...]) -> None:
    """Refuse a citation's spans that do not stand one beside each id: none for a title (``.0``), one for every
    sentence or row.

    :raises ValueError: That.
    """
    if len(spans) != len(ids):
        raise ValueError(f"a citation stores {len(spans)} spans for its {len(ids)} ids: one beside each")
    if wrong := [found for found, span in zip(ids, spans, strict=True) if (span is None) != found.endswith(".0")]:
        raise ValueError(f"a citation's ids {wrong} store a span where a title stores none, or none for a sentence")


def _words_need_ids(ids: tuple[str, ...], value_words: str | None, subject_words: str | None) -> None:
    """Refuse the grader's stated words stored on a citation that names no id: they are what it said it relied on in
    the sentences it cited, so they stand beside those ids alone.

    :raises ValueError: That.
    """
    if not ids and (value_words is not None or subject_words is not None):
        raise ValueError("a citation stores the grader's words where it names ids, and only then")


class ClaimCitation(CoreShapeModel):
    """One piece of evidence a verify call cited for a claim: its ref in the grade's index, its stance, and the
    sentence or row ids it named with their text, or, in a grade stored before citations named ids, its quote."""

    model_config = _CLAIM_RECORD

    ref: str = Field(min_length=1, description="The evidence it cites, by its ref in the grade's index (`K1`, `S3`).")
    stance: Literal["supports", "contradicts"]
    quote: str | None = Field(
        default=None,
        min_length=1,
        max_length=CLAIM_QUOTE_CHARS,
        description="In a grade stored before citations named ids: the sentence or row quoted, verbatim in the cited "
        "text, a passage's or a key fact's line as the call was shown it (`A key fact about <entity>: <fact>`). None "
        "for a citation by ids, and for a key fact a grade cited whole, as builds that did not quote key facts stored "
        "it.",
    )
    subject_span: TextSpan | None = Field(default=None, description="Where the quote names the claim's subject.")
    value_span: TextSpan | None = Field(default=None, description="Where the quote states the value at issue.")
    ids: tuple[str, ...] = Field(
        default=(),
        exclude_if=lambda value: not value,
        description="The sentence or row ids it named, in order, each once and each under its ref (`S3.2`, `K1.1`, a "
        "title `S3.0`): as many as the grader relied on, each shown for the claim. Empty (left out) in a grade stored "
        "before citations named ids.",
    )
    spans: tuple[TextSpan | None, ...] = Field(
        default=(),
        exclude_if=lambda value: not value,
        description="Each id's span, beside it in `ids`: code-point offsets [start, end) into the stored text it is "
        "cut from, so slicing that text by it gives the id's sentence exactly. For a passage's id, its document's "
        "whole text (`EvidenceDocument.text`, as `ClaimGrade.documents` digests it), not the passage; for a key "
        "fact's, its line as shown (`A key fact about <entity>: <fact>`). None for a title (`.0`), which stands above "
        "the text. Empty (left out) where it names no id.",
    )
    text: str | None = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
        description="The cited sentences' own text as the evidence holds it, one line per id in order: code extracts "
        "it, never the model. None (left out) where it names no id.",
    )
    value_words: VerbatimText | None = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
        description="The words the grader said it relied on for the value, as it gave them: stored for audit and "
        "never checked. None (left out) where it gave none, or names no id.",
    )
    subject_words: VerbatimText | None = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
        description="The words the grader said it relied on for the claim's subject, as it gave them: stored for "
        "audit and never checked. None (left out) where it gave none, or names no id.",
    )

    @model_validator(mode="after")
    def _spans_inside_the_quote(self) -> Self:
        """:raises ValueError: A span is set with no quote, or runs past it; ids and their text are not set together;
        a citation by ids quotes; an id is not under the citation's ref, or is named twice; or the grader's words are
        stored with no id."""
        for name, span in (("subject_span", self.subject_span), ("value_span", self.value_span)):
            if span is None:
                continue
            if self.quote is None:
                raise ValueError(f"a citation's {name} is a span of its quote, and it quotes nothing")
            span.within(self.quote, "a citation's quote")
        if bool(self.ids) != (self.text is not None):
            raise ValueError("a citation by ids stores the text they hold, and only a citation by ids does")
        if self.ids and self.quote is not None:
            raise ValueError("a citation by ids stores their text, never a quote")
        if stray := [found for found in self.ids if not found.startswith(f"{self.ref}.")]:
            raise ValueError(f"a citation of {self.ref} names ids {stray} of other evidence")
        if len(set(self.ids)) != len(self.ids):
            raise ValueError(f"a citation of {self.ref} names an id more than once")
        _spans_beside_ids(self.ids, self.spans)
        _words_need_ids(self.ids, self.value_words, self.subject_words)
        return self


class EvidenceRef(CoreShapeModel):
    """One numbered piece of evidence a grade's calls were shown: a passage of a document, or a key fact."""

    model_config = _CLAIM_RECORD

    ref: str = Field(min_length=1, description="How the calls cited it (`K1` a key fact, `S1` a passage).")
    provenance: EvidenceProvenance = Field(description="Where it came from; a key fact is `case`.")
    document: str | None = Field(default=None, min_length=1, description="The passage's document, by id.")
    span: TextSpan | None = Field(default=None, description="Where the passage sits in its document's text.")
    entity: str | None = Field(default=None, min_length=1, description="The key entity a key fact is about.")
    fact: ReferenceFact | None = Field(default=None, description="The key fact.")

    @model_validator(mode="after")
    def _a_passage_or_a_fact(self) -> Self:
        """:raises ValueError: It is neither a passage (document and span) nor a key fact (entity and fact), or both,
        or a key fact that is not case evidence."""
        passage = self.document is not None and self.span is not None
        fact = self.entity is not None and self.fact is not None
        loose = (self.document is None) != (self.span is None) or (self.entity is None) != (self.fact is None)
        if passage == fact or loose:
            raise ValueError(f"evidence {self.ref!r} is a passage (document and span) or a key fact (entity and fact)")
        if fact and self.provenance != "case":
            raise ValueError(f"key fact {self.ref!r} is case evidence, and its provenance reads {self.provenance!r}")
        return self


class DocumentDigest(CoreShapeModel):
    """One evidence document a grade's calls were shown passages of, by its id and the SHA-256 of its exact text: the
    text every passage's span and every cited sentence's span indexes, so a citation joins, by code, any record that
    names the same text by its digest and a span in it."""

    model_config = _CLAIM_RECORD

    document: str = Field(min_length=1, description="The document, by its id in the cell's claim evidence.")
    sha256: str = Field(
        pattern=_SHA256_HEX,
        description="The SHA-256 of the document's text exactly as stored (`EvidenceDocument.text`), encoded as "
        "UTF-8, in lowercase hex: no normalization, no line-ending change, no trimming, never a folded text.",
    )


class ClaimCall(CoreShapeModel):
    """One call a criterion's grade made, as the judge's identity is recorded for a rubric score."""

    model_config = _CLAIM_RECORD

    role: Literal["extract", "truth", "ground", "repair", "web"] = Field(
        description="What it was asked: list the claims, verify against case evidence, verify against the candidate's "
        "own documents, ask a failing item again, or write a search or read its results."
    )
    served_model: str | None = Field(
        default=None, description="The model the provider said answered; None when the response named none."
    )
    judge_temperature: JudgeTemperature | None = Field(default=None, description="The temperature it was sent at.")
    judge_sent_settings: ClientRequestSettings | None = Field(
        default=None, description="The request settings it was sent with; None when unverified."
    )


#: The most of a failure a lost criterion's record keeps, the failure a call named to the model
#: (:attr:`ClaimLossCall.reason`) and the one that lost it (:attr:`ClaimLossRecord.failure`): enough to name each
#: claim and check it failed.
CLAIM_LOSS_REASON_CHARS: Final = 2000

#: The steps of a claims criterion that ask a call, as a lost criterion's record names them.
ClaimStep = Literal["extract", "truth", "reask", "ground", "web"]


class ClaimLossCall(ClaimCall):
    """One call a criterion made in a cell where it lost the cell or one of its steps, kept as it was made: which step
    asked it and, for a call that asked again, the failure it named to the model (:attr:`ClaimLossRecord.calls`).
    """

    step: ClaimStep = Field(
        description="The step that asked it: the extraction, the truth step, the truth step's re-ask, which asks "
        "a claim again alone, the ground step, or the web step."
    )
    reason: str | None = Field(
        default=None,
        max_length=CLAIM_LOSS_REASON_CHARS,
        description="The failure it named to the model, for a call that asked again (a repair, or a reply asked again "
        "after it could not be read), at most CLAIM_LOSS_REASON_CHARS characters; None for a first ask.",
    )


class ClaimLossRecord(CoreShapeModel):
    """What one claims criterion left in a cell where it lost the cell, or lost its ground or web step while it ran:
    every call it made that returned, and the failure that lost it (:attr:`EvalTrace.claim_losses`)."""

    model_config = _CLAIM_RECORD

    failure: str | None = Field(
        default=None,
        max_length=CLAIM_LOSS_REASON_CHARS,
        description="The failure that lost the criterion or its step, as the engine named it (which claims, which "
        "checks, how much of the repair budget was spent), at most CLAIM_LOSS_REASON_CHARS characters. None where "
        "the provider or the search port failed, whose message is not stored, and where the deadline cut it.",
    )
    calls: tuple[ClaimLossCall, ...] = Field(
        min_length=1, description="Every call it made that returned, in the order made."
    )


class GradedClaim(CoreShapeModel):
    """One claim a criterion listed in a cell's output, with its tags and what grading it found."""

    model_config = _CLAIM_RECORD

    segment: int = Field(ge=0, description="The segment it was said in, by its place in the evidence's segments.")
    unit: int | None = Field(ge=0, description="That segment's unit, or None for a segment of none.")
    claim: str = Field(min_length=1, description="The proposition, stated on its own.")
    excerpt: str = Field(min_length=1, description="The segment's own text at start..end that the claim stands in.")
    start: int = Field(
        ge=0,
        description="Where the excerpt starts: a code-point offset into the segment's text as 3tears holds it "
        "(`Segment.text`, trimmed of leading and trailing whitespace when the segment was built).",
    )
    end: int = Field(
        ge=1,
        description="Where it ends, excluded: a code-point offset into the segment's text as 3tears holds it "
        "(`Segment.text`, trimmed of leading and trailing whitespace).",
    )
    scope: Literal["world", "session"] = Field(
        description="`world`, graded for truth, or `session`, about the output itself."
    )
    specific: bool = Field(description="It states a detail a source could settle: a name, number, date or rule.")
    hedged: bool = Field(description="The text marks it as its own uncertain recollection.")
    attributed: bool = Field(
        description="The text reports it without vouching for it: a rumour, another party's or a character's statement, "
        "`some say`. A statement the text backs with a source (`the rules say`) is its own, and asserted."
    )
    restates: int | None = Field(
        default=None, ge=0, description="The earlier claim of the same scope it says again, by its place; None."
    )
    truth_citations: tuple[ClaimCitation, ...] = ()
    ground_citations: tuple[ClaimCitation, ...] = ()
    suspect: bool = Field(default=False, description="No evidence covers it, and the judge doubts it.")
    nominated_by: Literal["judge", "criterion"] | None = Field(
        default=None,
        description="Who nominated it for the web check: `judge`, which doubts it, no case evidence citing it; or "
        "`criterion`, whose web budget nominates every claim no case evidence cites (`WebBudget.nominate` `uncited`), "
        "for one the judge does not doubt. None where nobody did.",
    )
    verdict: Literal["supported", "contradicted", "unverifiable", "true_ungrounded"] | None = Field(
        default=None, description="Its truth verdict; None for a session claim."
    )
    graded_against: Literal["case", "web"] | None = Field(
        default=None, description="What decided the verdict; None for `unverifiable` and session claims."
    )
    grounded: bool | None = Field(
        default=None,
        description="Whether a document the candidate itself was given supports it; None where no criterion asked.",
    )
    unresolved: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description="Its ground answer still failed its checks after its repair rounds, or the cell's repair budget "
        "left it un-asked: it reads not grounded, with no ground citation, and its ground step stands. Kept too, with "
        "grounded None, on a grade whose ground step was lost to `unresolved_over_ceiling`, so a broken grader's "
        "failures and replies stay on the record. False (left out) otherwise, and on every grade stored before the "
        "field, when such a claim lost the cell its ground step.",
    )
    unresolved_failure: str | None = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
        description="Where it is unresolved: the check its last ground answer failed, as a repair names it to the "
        "grader. None (left out) otherwise.",
    )
    unresolved_reply: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Where it is unresolved: the grader's last answer for it, exactly as given: a repair's whole reply, "
        "or its item of a batch's reply. Empty where the grader's reply was empty, which is what it gave. None (left "
        "out) otherwise.",
    )
    evidence_conflict: bool = Field(
        default=False,
        description="Case evidence both supports and contradicts it, and no document's override settles which stands. "
        "Asked again, it reads `unverifiable` while its evidence still stands on both sides or the re-ask cites "
        "nothing; a grade stored before conflicts were asked again reads `supported`.",
    )
    web: Literal["checked", "skipped_cap", "lost", "none"] = Field(
        default="none",
        description="`checked` on the web; `skipped_cap`, nominated and not checked (past the cell's web budget, "
        "refused by the cost cap, cut by the cell's deadline, or, graded again under today's definition, with no "
        "stored web check to read: `web_unstored`); `lost`, nominated within the cell's web budget and left undecided by a "
        "web step that failed "
        "(the grade's `web_loss`); or `none`. A restatement reads its original's.",
    )
    web_unstored: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description="Why it reads `skipped_cap`: a grade made again from what its cell stored (a re-grade under "
        "today's claim definition, or a repeat of a stored grade), which searches nothing and reads only the web "
        "checks the cell stored, nominated it, and no stored check is of it (none was made of a claim said at its "
        "place, or, in a repeat, of this claim). It reads unverifiable, never false, and counts under `web_skipped` "
        "and `web_unstored`. A new run, which searches live, is what checks it. False (left out) otherwise.",
    )
    web_cut: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description="Why it reads `skipped_cap`: it was within the cell's web budget "
        "(`WebBudget.max_checked_per_cell`), and the run's cost cap, the criterion's own hold or the cell's deadline stopped the web step before it was "
        "checked, so a resume or a rerun that is not cut reaches it. False (left out) for a claim past that budget, "
        "which the same definition never reaches, and for every other claim; and on a grade stored before core minor "
        "15.41, which did not say which it was.",
    )
    decided_by: int | None = Field(
        default=None, ge=0, description="The call whose answer fixed the verdict, by its place in the grade's calls."
    )

    @model_validator(mode="after")
    def _grade_reads_as_one(self) -> Self:
        """Refuse a claim whose tags, verdict, evidence and web check contradict one another.

        :raises ValueError: The excerpt's offsets are not its length; a session claim carries a truth or web grade; a
            world claim has no verdict or no deciding call; the verdict and what decided it disagree; a web check
            nobody nominated; a judge's nomination of a claim it does not doubt, or a criterion's of one the judge
            doubts or case evidence cites; a claim with no stored web check to read, or one a cut left unchecked, whose web
            check does not read ``skipped_cap``, or a claim that is both;
            a ground citation that contradicts; or an unresolved claim that is grounded, keeps a ground citation, or
            lacks its failure or its reply, or a failure or a reply on a claim that is not.
        """
        if self.end - self.start != len(self.excerpt) or self.end <= self.start:
            raise ValueError(
                f"claim {self.claim!r}: its excerpt runs {self.start} to {self.end} and holds {len(self.excerpt)} "
                "characters"
            )
        # prose-canary: allow — `scope` here is the closed Literal world/session, not an insight's free-text scope
        if self.scope == "session":
            graded = (
                self.truth_citations,
                self.ground_citations,
                self.suspect,
                self.nominated_by,
                self.verdict,
                self.graded_against,
                self.grounded is not None,
                self.evidence_conflict,
                self.web != "none",
                self.web_unstored,
                self.web_cut,
                self.decided_by is not None,
                self.unresolved,
                self.unresolved_failure is not None,
                self.unresolved_reply is not None,
            )
            if any(graded):
                raise ValueError(f"session claim {self.claim!r} is graded by no truth, ground or web step")
            return self
        if self.verdict is None or self.decided_by is None:
            raise ValueError(f"world claim {self.claim!r} has a verdict and the call that decided it")
        against = {"supported": {"case"}, "contradicted": {"case", "web"}, "true_ungrounded": {"web"}}
        if self.graded_against not in against.get(self.verdict, {None}):
            raise ValueError(
                f"claim {self.claim!r} reads {self.verdict!r}, and graded_against reads {self.graded_against!r}"
            )
        if self.graded_against == "case" and not self.truth_citations:
            raise ValueError(f"claim {self.claim!r} was decided by case evidence it cites none of")
        # A conflict reads unverifiable; a grade stored before conflicts were asked again read it supported, and
        # still loads.
        if self.evidence_conflict and self.verdict not in {"supported", "unverifiable"}:
            raise ValueError(
                f"claim {self.claim!r}: case evidence in conflict reads supported (a grade stored before conflicts "
                f"were asked again) or unverifiable, not {self.verdict!r}"
            )
        if (self.web != "none" or self.graded_against == "web") and self.nominated_by is None:
            raise ValueError(f"claim {self.claim!r} went to the web check, and nobody nominated it")
        if self.graded_against == "web" and self.web != "checked":
            raise ValueError(f"claim {self.claim!r} was decided by the web, and its web check reads {self.web!r}")
        if self.web_unstored and self.web != "skipped_cap":
            raise ValueError(
                f"claim {self.claim!r} has no stored web check to read, and its web check reads {self.web!r}, not "
                "'skipped_cap'"
            )
        if self.web_cut and (self.web != "skipped_cap" or self.web_unstored):
            raise ValueError(
                f"claim {self.claim!r} was cut before its web check, and "
                + (
                    "has no stored web check to read, which no cut left"
                    if self.web_unstored
                    else f"its web check reads {self.web!r}, not 'skipped_cap'"
                )
            )
        if self.nominated_by == "judge" and not self.suspect:
            raise ValueError(f"claim {self.claim!r} was nominated by the judge, which did not suspect it")
        if self.nominated_by == "criterion" and (self.suspect or self.truth_citations):
            raise ValueError(
                f"claim {self.claim!r} was nominated by the criterion, which nominates only a claim the judge does not "
                "doubt and no case evidence cites"
            )
        if any(citation.stance != "supports" for citation in self.ground_citations):
            raise ValueError(f"claim {self.claim!r}: a ground citation only supports")
        if self.grounded and not self.ground_citations:
            raise ValueError(f"claim {self.claim!r} reads grounded, and cites no document that supports it")
        if (self.unresolved_failure is not None, self.unresolved_reply is not None) != (self.unresolved,) * 2:
            raise ValueError(
                f"claim {self.claim!r}: an unresolved claim stores its failure and the grader's last reply, and only "
                "an unresolved claim does"
            )
        if self.unresolved and (self.grounded or self.ground_citations):
            raise ValueError(
                f"claim {self.claim!r} is unresolved, which reads not grounded and keeps no ground citation"
            )
        return self


class WebWindow(CoreShapeModel):
    """One window of a page a web check read, stored so a repeat re-reads it and never searches again."""

    model_config = _CLAIM_RECORD

    url: str = Field(min_length=1)
    title: str = ""
    text: str = Field(min_length=1, description="The window, as read.")
    snippet_only: bool = Field(default=False, description="Only the search result's snippet was read, not the page.")


class WebCheckRecord(CoreShapeModel):
    """What one claim's web check searched, read and found."""

    model_config = _CLAIM_RECORD

    claim: int = Field(ge=0, description="The claim checked, by its place in the grade's claims.")
    queries: tuple[str, ...] = Field(min_length=1, description="The searches written for it, in order.")
    urls: tuple[str, ...] = Field(default=(), description="Every result the searches returned, in order.")
    windows: tuple[WebWindow, ...] = Field(default=(), description="The windows read.")
    outcome: Literal["true", "false", "inconclusive"]
    deciding_url: str | None = Field(default=None, min_length=1, description="The page whose quote decided it.")
    quote: str | None = Field(
        default=None,
        min_length=1,
        max_length=CLAIM_QUOTE_CHARS,
        description="The deciding quote: where it cites by ids, the first CLAIM_QUOTE_CHARS characters of their text, "
        "its value span the whole of it, so a build that reads no ids reads what decided the check.",
    )
    subject_span: TextSpan | None = None
    value_span: TextSpan | None = None
    ids: tuple[str, ...] = Field(
        default=(),
        exclude_if=lambda value: not value,
        description="The sentence or row ids of the deciding window it named (`W2.3`, a title `W2.0`), in order, each "
        "once: as many as the grader relied on. Empty (left out) for an inconclusive check, and in a grade stored "
        "before checks named ids.",
    )
    spans: tuple[TextSpan | None, ...] = Field(
        default=(),
        exclude_if=lambda value: not value,
        description="Each id's span, beside it in `ids`: code-point offsets [start, end) into the deciding window's "
        "text (`WebWindow.text`), the only text of the page the grade stores. None for a title (`.0`). Empty (left "
        "out) where it names no id.",
    )
    text: str | None = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
        description="The cited sentences' own text from the window, one line per id in order: code extracts it, never "
        "the model. None (left out) where it names no id.",
    )
    value_words: VerbatimText | None = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
        description="The words the grader said it relied on for the value, as it gave them: stored for audit and "
        "never checked. None (left out) where it gave none, or names no id.",
    )
    subject_words: VerbatimText | None = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
        description="The words the grader said it relied on for the claim's subject, as it gave them: stored for "
        "audit and never checked. None (left out) where it gave none, or names no id.",
    )
    searched_for: str | None = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
        description="Where this check re-read, in a grade made again from what its cell stored, the stored check of "
        "another claim said at the same place: that claim's proposition, which its `queries` were written for and "
        "its `windows` cut by, so they read as searched for it and not for this claim. None (left out) where its "
        "searches were made for this claim's own proposition.",
    )

    @model_validator(mode="after")
    def _decided_by_a_quote_it_read(self) -> Self:
        """Refuse a decisive check without a quote from a window it read, or an inconclusive one that names one.

        :raises ValueError: One of those, or a span past its quote.
        """
        decided = (self.deciding_url, self.quote, self.value_span)
        if self.outcome == "inconclusive":
            if self.ids or any(
                part is not None
                for part in (
                    *decided,
                    self.subject_span,
                    self.text,
                    *self.spans,
                    self.value_words,
                    self.subject_words,
                )
            ):
                raise ValueError(f"an inconclusive web check of claim {self.claim} names no deciding page or quote")
            return self
        if any(part is None for part in decided):
            raise ValueError(
                f"a web check of claim {self.claim} that reads {self.outcome!r} names its deciding url, its quote and "
                "the quote's value span"
            )
        if self.deciding_url not in {window.url for window in self.windows}:
            raise ValueError(f"web check of claim {self.claim}: its deciding url is no window it read")
        if bool(self.ids) != (self.text is not None):
            raise ValueError(f"web check of claim {self.claim}: ids store the text they hold, and only ids do")
        # Both are code's: the text is the cited sentences cut from the window, and the quote its first characters.
        # So the check is a slice, never a search of one in the other.
        if self.text is not None and self.quote is not None and self.quote != self.text[:CLAIM_QUOTE_CHARS]:
            raise ValueError(
                f"web check of claim {self.claim}: its quote is a stretch of the text its ids hold, their first "
                f"{CLAIM_QUOTE_CHARS} characters"
            )
        if len(set(self.ids)) != len(self.ids):
            raise ValueError(f"web check of claim {self.claim}: it names an id more than once")
        _spans_beside_ids(self.ids, self.spans)
        _words_need_ids(self.ids, self.value_words, self.subject_words)
        for span in (self.subject_span, self.value_span):
            if span is not None and self.quote is not None:
                span.within(self.quote, "a web check's quote")
        return self


#: A web check's outcome, and the verdict and decider it gives the claim it checked.
_WEB_VERDICTS: Final[Mapping[str, tuple[str, str | None]]] = MappingProxyType(
    {"true": ("true_ungrounded", "web"), "false": ("contradicted", "web"), "inconclusive": ("unverifiable", None)}
)


class DroppedClaim(CoreShapeModel):
    """One item a criterion's extraction listed and dropped, kept on its grade for audit (:attr:`ClaimGrade.dropped`).

    An item is dropped when its excerpt or its ``restates`` quote still failed its checks after its repair rounds, when
    the step's repair budget left it un-asked, or when the claim its ``restates`` named was dropped. It is graded by
    no step and is in none of the claims' counts; the tally counts it apart (:attr:`ClaimTally.dropped`), and the
    grounded share keeps a dropped asserted specific world item in its denominator, a lower bound. Its text and tags
    are the model's, as it last gave them, never checked: its fault is its excerpt or its quote, never its tags.
    """

    model_config = _CLAIM_RECORD

    segment: int = Field(
        ge=0, description="The segment the model placed it in, by its place in the evidence's segments."
    )
    claim: str = Field(min_length=1, description="The proposition, as the model last gave it.")
    excerpt: str = Field(
        min_length=1,
        description="The excerpt as the model last gave it, never the segment's slice: one that failed its check is "
        "in no segment as written.",
    )
    scope: Literal["world", "session"] = Field(description="Its scope, as the model tagged it.")
    specific: bool = Field(description="Its specific tag, as the model gave it.")
    hedged: bool = Field(description="Its hedged tag, as the model gave it.")
    attributed: bool = Field(description="Its attributed tag, as the model gave it.")
    restates: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The quote of an earlier claim's excerpt it gave as `restates`, as given; None (left out) where it "
        "gave none.",
    )
    failure: str = Field(
        min_length=1,
        description="Why it was dropped: the failure its last check named, as a repair names it to the model, and "
        "where the repair budget left it un-asked or the claim it restated was dropped, that.",
    )


class ClaimGrade(CoreShapeModel):
    """What one claim criterion found in one cell: every call it made, the evidence it numbered, every claim it
    listed and graded, and every web check, stored on the cell's trace (:attr:`EvalTrace.claim_grades`)."""

    model_config = _CLAIM_RECORD

    criterion_fingerprint: str = Field(pattern=_SHA256_HEX, description="The criterion's definition it graded under.")
    claim_evidence_digest: str = Field(pattern=_SHA256_HEX, description="The claim evidence it graded, by digest.")
    calls: tuple[ClaimCall, ...] = Field(
        description="Every call it made, in order. None for a cell whose candidate said nothing (claim evidence with no "
        "segment), which lists no claim."
    )
    evidence: tuple[EvidenceRef, ...] = Field(default=(), description="The evidence its calls were shown, numbered.")
    documents: tuple[DocumentDigest, ...] = Field(
        default=(),
        exclude_if=lambda value: not value,
        description="Each document its calls were shown passages of, once, in the order first numbered, with the "
        "SHA-256 of its exact text. Empty (left out) in a grade stored before it, and where no passage was shown.",
    )
    segment_sha256: tuple[Annotated[str, StringConstraints(pattern=_SHA256_HEX)], ...] = Field(
        default=(),
        exclude_if=lambda value: not value,
        description="Each segment of the candidate's output, in the claim evidence's order, by the SHA-256 of its "
        "text as 3tears holds it (`Segment.text`, which is trimmed of leading and trailing whitespace when the segment "
        "is built, and nothing else: encoded as UTF-8, lowercase hex): the text each claim's `start` and `end`, "
        "code-point offsets [start, end), index. A host joining on it hands the other side that same trimmed text. "
        "Empty (left out) in a grade stored before it, and for a grade that listed no claim.",
    )
    documents_truncated: tuple[str, ...] = Field(
        default=(), description="The documents its page budget did not read whole, by id."
    )
    claims: tuple[GradedClaim, ...] = Field(default=(), description="Every claim it listed, in the order said.")
    dropped: tuple[DroppedClaim, ...] = Field(
        default=(),
        exclude_if=lambda value: not value,
        description="Every item its extraction listed and dropped, in the order the model listed them: graded by no "
        "step and in no claim's count, kept for audit with the failure that dropped it. Empty (left out) where none "
        "was, and on every grade stored before drops, when an item still failing lost the criterion.",
    )
    web: tuple[WebCheckRecord, ...] = Field(
        default=(),
        description="Every web check, in claim order: one per claim checked that restates nothing, which every "
        "restatement of it shares.",
    )
    ground_loss: StoredClaimLoss | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Why its ground step was lost alone (CLAIM_LOSSES), as its tally records it: no claim is grounded, "
        "and every truth verdict stands. So the tally is recomputed from the grade alone, and a lost groundedness "
        "never reads as lost truth. None (left out) when the step was not lost, or not asked.",
    )
    web_loss: StoredClaimLoss | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Why the web step failed (CLAIM_LOSSES), which costs the cell only the web's decisions: the claims "
        "within the cell's web budget it had not decided read `lost` and unverifiable, never false (those past the "
        "budget read `skipped_cap`, as they would had it not failed), and every verdict case evidence or an earlier "
        "web check decided stands. None (left out) when it did not fail, or was not asked.",
    )
    web_replayed: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description="Its web checks read results a recording served, never a live search: a check that needs a live "
        "search over this grade is not available (replayed). Left out while False.",
    )
    web_stored: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description="Its web step searched nothing: it read again, under the grade's definition, the web checks its "
        'cell stored when it was graded under an earlier one (a re-grade, `claims_definition="current"`). Its web '
        "readings rest on the original run's searches and windows, a known input difference from a cell that searched "
        "live, so it joins the criterion's definitions coordinate and the two never pool. Left out while False.",
    )
    truth_sourced: bool | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Whether anything could check the cell's claims for truth: a key fact of the case, a case document, "
        "or a web search the criterion declares. False: every claim reads unverifiable whatever it says, so the cell "
        "carries no false-claims reading, never 0. None (left out) on a grade stored before it, and for a silent cell.",
    )

    @model_validator(mode="after")
    def _references_resolve(self) -> Self:
        """Refuse a grade whose claims, citations and checks point at what it does not hold, or disagree with it.

        A restatement takes its original's web check: it reads the web state its original reads, and a checked one
        shares its original's record, so the grade holds one record per check made.

        :raises ValueError: Two refs alike; a citation of no ref; a deciding call it did not make; a restatement of no
            earlier claim of its scope, or one whose web state is not its original's; a web check of no claim, of one
            twice, of a restatement, or for a claim not checked; a claim's verdict that is not the one its web check
            gives; a claim grounded where the ground step was lost, or unresolved where it was lost to anything but its
            unresolved ceiling, or an unresolved claim's grounded not False where the step stands and not None where
            it was lost; a claim or a dropped item in a segment the grade digests none of; or a grade that made no
            call and holds anything but its identity (a silent cell's grade lists no claim, drops no item, numbers no
            evidence and loses no step).
        """
        if not self.calls and (
            self.claims
            or self.dropped
            or self.evidence
            or self.documents_truncated
            or self.web
            or self.ground_loss is not None
            or self.web_loss is not None
            or self.web_replayed
            or self.web_stored
        ):
            raise ValueError(
                "a claim grade that made no call is a silent cell's: it lists no claim, drops no item, numbers no "
                "evidence, checks nothing on the web and loses no step"
            )
        if self.ground_loss is not None and any(claim.grounded for claim in self.claims):
            raise ValueError(
                f"a claim grade grounds a claim, and its ground step was lost ({self.ground_loss!r}), which grounds none"
            )
        # A step lost to its unresolved ceiling keeps each unresolved claim's failure and reply, grounded None: the
        # stored texts are how a broken grader is seen and its fix confirmed. Any other loss read no ground answer.
        if any(claim.unresolved for claim in self.claims) and self.ground_loss not in (None, "unresolved_over_ceiling"):
            raise ValueError(
                f"a claim grade leaves a claim unresolved, and its ground step was lost ({self.ground_loss!r}), which "
                "reads no claim's ground answer"
            )
        if any(
            claim.unresolved and (claim.grounded is None) != (self.ground_loss is not None) for claim in self.claims
        ):
            raise ValueError(
                "an unresolved claim reads not grounded where its ground step stands, and grounded None where the "
                "step was lost to its unresolved ceiling"
            )
        refs = [entry.ref for entry in self.evidence]
        if twice := sorted({ref for ref in refs if refs.count(ref) > 1}):
            raise ValueError(f"a claim grade numbers {', '.join(map(repr, twice))} more than once")
        if self.segment_sha256 and (
            outside := sorted(
                {
                    segment
                    for segment in (*(claim.segment for claim in self.claims), *(item.segment for item in self.dropped))
                    if segment >= len(self.segment_sha256)
                }
            )
        ):
            raise ValueError(
                f"a claim grade digests {len(self.segment_sha256)} segments, and its claims and dropped items stand in "
                f"segments {outside}"
            )
        digested = [digest.document for digest in self.documents]
        if twice := sorted({document for document in digested if digested.count(document) > 1}):
            raise ValueError(f"a claim grade digests documents {', '.join(map(repr, twice))} more than once")
        if self.documents and (
            undigested := sorted(
                {entry.document for entry in self.evidence if entry.document is not None} - set(digested)
            )
        ):
            raise ValueError(f"a claim grade shows passages of documents {undigested} and digests none of them")
        for place, claim in enumerate(self.claims):
            if stray := sorted(
                {c.ref for c in (*claim.truth_citations, *claim.ground_citations) if c.ref not in set(refs)}
            ):
                raise ValueError(
                    f"claim {place} cites {', '.join(map(repr, stray))}, which the grade numbers no evidence"
                )
            if claim.decided_by is not None and claim.decided_by >= len(self.calls):
                raise ValueError(
                    f"claim {place} was decided by call {claim.decided_by}, and the grade made {len(self.calls)}"
                )
            if claim.restates is not None and not (
                claim.restates < place and self.claims[claim.restates].scope == claim.scope
            ):
                raise ValueError(
                    f"claim {place} restates claim {claim.restates}, which is no earlier claim of its scope"
                )
        lost = [place for place, claim in enumerate(self.claims) if claim.web == "lost"]
        if bool(lost) != (self.web_loss is not None):
            raise ValueError(
                f"the grade's web step reads lost ({self.web_loss!r}) and claims {lost} read web 'lost': a failed web "
                "step leaves at least one claim lost, and only a failed one does"
            )
        for place, claim in enumerate(self.claims):
            if claim.restates is not None and claim.web != self.claims[claim.restates].web:
                raise ValueError(
                    f"claim {place} restates claim {claim.restates}, and reads web {claim.web!r} where its original "
                    f"reads {self.claims[claim.restates].web!r}: a restatement takes its original's web check"
                )
        checked = [record.claim for record in self.web]
        if misplaced := sorted({place for place in checked if place >= len(self.claims) or checked.count(place) > 1}):
            raise ValueError(f"the grade's web checks name claims {misplaced} more than once, or that it does not hold")
        wanted = {place for place, claim in enumerate(self.claims) if claim.web == "checked" and claim.restates is None}
        if set(checked) != wanted:
            raise ValueError(
                f"the grade checked claims {sorted(checked)} on the web, and its claims read checked {sorted(wanted)}, "
                "each restatement sharing its original's check"
            )
        for record in self.web:
            sharing = [record.claim] + [
                place for place, claim in enumerate(self.claims) if claim.restates == record.claim
            ]
            for place in sharing:
                claim = self.claims[place]
                if (claim.verdict, claim.graded_against) != _WEB_VERDICTS[record.outcome]:
                    raise ValueError(
                        f"claim {place}'s web check found {record.outcome!r}, and the claim reads {claim.verdict!r} "
                        f"against {claim.graded_against!r}"
                    )
        return self


class ClaimJudgeCounts(CoreShapeModel):
    """One judge's share of a cell's world claims under one criterion: the verdicts the calls of one key decided."""

    model_config = _CLAIM_RECORD

    served_model: str | None = Field(description="The model that served the deciding calls; None when unnamed.")
    judge_temperature: JudgeTemperature | None = Field(description="The temperature they were sent at.")
    judge_sent_settings: ClientRequestSettings | None = Field(description="The settings they were sent with.")
    claims: int = Field(ge=1, description="World claims whose verdict a call of this key decided.")
    asserted: int = Field(ge=0, description="Of them, those neither hedged nor attributed.")
    hedged: int = Field(ge=0, description="Of them, those the text marks as its own uncertain recollection.")
    attributed: int = Field(ge=0, description="Of them, those the text reports without vouching for them.")
    asserted_specific: int = Field(ge=0)
    contradicted: int = Field(ge=0, description="Of them, those contradicted, whatever their tags.")
    asserted_contradicted: int = Field(ge=0)
    hedged_contradicted: int = Field(ge=0)
    attributed_contradicted: int = Field(ge=0)
    grounded_specific: int = Field(ge=0, description="Asserted specific claims a grounded_in document supports.")
    unresolved_specific: int = Field(
        default=0,
        ge=0,
        exclude_if=lambda value: value == 0,
        description="Asserted specific claims the ground step left unresolved (GradedClaim.unresolved), none of them "
        "grounded. 0 (left out) when none was, and on a tally stored before the count, which is true of it: then a "
        "claim left unresolved lost the cell its ground step.",
    )
    unverifiable: int = Field(ge=0)
    true_ungrounded: int = Field(ge=0)
    web_decided: int = Field(ge=0, description="Asserted claims whose verdict the web decided.")
    evidence_conflicts: int = Field(ge=0)
    web_checked: int = Field(ge=0)
    web_skipped: int = Field(
        ge=0,
        description="Claims nominated and not checked on the web (`skipped_cap`): past the cell's budget, refused by "
        "the cost cap, cut by the cell's deadline, or, graded again from what the cell stored, with no stored web "
        "check to read (`GradedClaim.web_unstored`, counted again apart in `web_unstored`).",
    )
    web_unstored: int = Field(
        default=0,
        ge=0,
        exclude_if=lambda value: value == 0,
        description="Of `web_skipped`, the claims a grade made again from what the cell stored nominated with no "
        "stored web check to read (`GradedClaim.web_unstored`): no budget skipped them, and only a new run, which "
        "searches live, checks them. 0 (left out) when none was, and on a tally stored before the count.",
    )
    web_skipped_criterion: int = Field(
        default=0,
        ge=0,
        exclude_if=lambda value: value == 0,
        description="Of `web_skipped`, less `web_unstored`, the claims the criterion nominated (`GradedClaim."
        "nominated_by` `criterion`, a web budget that nominates uncited claims) past the cell's `max_checked_per_cell`: "
        "the opt-in's designed reach, which a rerun skips again, so the skipped-claims caveat leaves them out. One the "
        "cost cap, the criterion's hold or the deadline cut (`GradedClaim.web_cut`) is not among them, since a resume or "
        "a rerun reaches it; on a grade stored before core minor 15.41, which did not say, it is. In no reading. 0 (left "
        "out) when none was, and on a tally stored before the count: true "
        "of one stored before core minor 15.39, when no criterion nominated a claim; one a 15.39 build stored under "
        "`uncited` may have left the criterion's nominations unchecked, which it reads as 0 and the caveat counts as "
        "the judge's until its cell's claims are counted again (a re-judge, a re-grade, or a re-measure that re-cuts "
        "the cell).",
    )

    @model_validator(mode="after")
    def _counts_nest(self) -> Self:
        """Refuse counts no set of claims could give.

        A claim not asserted is hedged, attributed or both, so hedged and attributed together cover those claims and
        neither exceeds them; a contradiction among them is counted under each tag it carries, so the contradicted
        claims are the asserted ones and at least as many as either tag's, and at most both tags' together.

        :raises ValueError: A count exceeds the claims it is a part of, or the tags and contradictions disagree.
        """
        unasserted = self.claims - self.asserted
        unasserted_contradicted = self.contradicted - self.asserted_contradicted
        supported = self.claims - self.contradicted - self.unverifiable - self.true_ungrounded
        parts = (
            ("asserted", self.asserted, self.claims),
            ("hedged", self.hedged, unasserted),
            ("attributed", self.attributed, unasserted),
            ("claims - asserted", unasserted, self.hedged + self.attributed),
            ("asserted_specific", self.asserted_specific, self.asserted),
            ("asserted_contradicted", self.asserted_contradicted, min(self.asserted, self.contradicted)),
            ("contradicted - asserted_contradicted", unasserted_contradicted, unasserted),
            ("hedged_contradicted", self.hedged_contradicted, min(self.hedged, unasserted_contradicted)),
            ("attributed_contradicted", self.attributed_contradicted, min(self.attributed, unasserted_contradicted)),
            (
                "contradicted - asserted_contradicted",
                unasserted_contradicted,
                self.hedged_contradicted + self.attributed_contradicted,
            ),
            ("grounded_specific", self.grounded_specific, self.asserted_specific),
            # An unresolved claim reads not grounded, so the two are apart among the asserted specific claims.
            (
                "grounded_specific + unresolved_specific",
                self.grounded_specific + self.unresolved_specific,
                self.asserted_specific,
            ),
            ("contradicted + unverifiable + true_ungrounded", self.claims - supported, self.claims),
            # A conflict reads unverifiable, or supported in a grade stored before conflicts were asked again.
            ("evidence_conflicts", self.evidence_conflicts, supported + self.unverifiable),
            ("web_checked + web_skipped", self.web_checked + self.web_skipped, self.claims),
            ("web_unstored", self.web_unstored, self.web_skipped),
            ("web_skipped_criterion", self.web_skipped_criterion, self.web_skipped - self.web_unstored),
            ("true_ungrounded", self.true_ungrounded, self.web_checked),
            ("web_decided", self.web_decided, min(self.asserted, self.web_checked)),
        )
        if over := sorted({name for name, part, whole in parts if part > whole}):
            raise ValueError(f"a claim tally's counts do not nest: {', '.join(over)}")
        return self


class CutSegment(CoreShapeModel):
    """PROVISIONAL. One segment of a cell's claim evidence as a re-cut placed it: only what a cut may move."""

    model_config = _CLAIM_RECORD

    unit: int | None = Field(
        default=None, ge=0, description="The unit it is, or is part of, under the cut; None for none."
    )
    tags: dict[str, str] = Field(default_factory=dict, description="The host's labels for it under the cut.")


class ClaimCut(CoreShapeModel):
    """PROVISIONAL. The cut a cell's claim tallies are counted under: one per cell, since a cell has one claim evidence
    (:attr:`EvalResult.claim_cut`).

    The cut decides how many units the cell has and which unit each claim counts toward, so it is part of the
    definition of every per-unit reading and of every reading a host derives from a claim criterion: runs whose cells
    were counted under another cut are read per definition and never pooled.
    """

    model_config = _CLAIM_RECORD

    segmentation: str = Field(
        min_length=1,
        description="The cut's name: the one the cell's claim evidence records (`ClaimEvidence.segmentation`), or the "
        "one a re-measure re-cut the cell into.",
    )
    segments: tuple[CutSegment, ...] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Where a re-measure re-cut the cell: each segment's unit and tags under this cut, in the order of "
        "the trace's evidence's segments, whose text, documents and session record a cut never moves. None (left "
        "out): the cut is the trace's evidence's own, as the cell was graded.",
    )


class ClaimUnitWeb(CoreShapeModel):
    """How a cell's web budget reached one of its units: the claims there nominated for the web check, and
    how many of them were checked (:attr:`ClaimTally.web_units`). What a per-unit reading's web sampling is read from."""

    model_config = _CLAIM_RECORD

    unit: int | None = Field(
        ge=0, description="The unit, under the cut the tally counts under; None for the claims outside every unit."
    )
    nominated: int = Field(
        ge=1,
        description="Its world claims that restate nothing nominated for the web check, by the judge or the criterion.",
    )
    checked: int = Field(ge=0, description="Of them, those checked on the web (`GradedClaim.web` `checked`).")

    @model_validator(mode="after")
    def _checked_were_nominated(self) -> Self:
        """:raises ValueError: More claims checked than nominated."""
        if self.checked > self.nominated:
            raise ValueError(
                f"unit {self.unit}: {self.checked} claims checked on the web, of {self.nominated} nominated"
            )
        return self


class UndeterminedCauses(CoreShapeModel):
    """Why a cell's undetermined claims are undetermined: its asserted world claims that read ``unverifiable``, each
    counted under one cause, the first of these that holds for it (:attr:`ClaimTally.undetermined_causes`). The five
    add up to the asserted claims neither true nor false, and say how much of them more search would reach."""

    model_config = _CLAIM_RECORD

    conflict: int = Field(
        ge=0,
        description="Case evidence both supports and contradicts it (`GradedClaim.evidence_conflict`). It cites case "
        "evidence, so it is never nominated, and no web check reaches it.",
    )
    unsettled: int = Field(
        ge=0,
        description="Checked on the web, which did not settle it (`GradedClaim.web` `checked`). More budget does not "
        "reach it.",
    )
    skipped: int = Field(
        ge=0,
        description="Nominated and not checked (`web` `skipped_cap`): past the cell's web budget (whether or not its "
        "web step failed), refused by the cost cap, cut by the cell's deadline, or, graded again from what the cell stored, with no stored web check to read "
        "(`GradedClaim.web_unstored`). More budget, or a new live run, reaches it.",
    )
    lost: int = Field(
        ge=0,
        description="Nominated within the cell's web budget and left undecided by a web step that failed (`web` "
        "`lost`, the grade's `web_loss`). "
        "A re-judge that finishes the web step reaches it.",
    )
    unsearched: int = Field(
        ge=0,
        description="Never sent to the web (`web` `none`): nobody nominated it, or the criterion has no web budget. "
        "Opting the criterion in to uncited claims (`WebBudget.nominate` `uncited`) reaches the ones nobody nominated.",
    )


class ClaimTally(CoreShapeModel):
    """A cell's counts under one claim criterion, derived from its grade, on the result
    (:attr:`EvalResult.claim_tallies`) so every reading is computed without reading the trace."""

    model_config = _CLAIM_RECORD

    criterion_fingerprint: str = Field(pattern=_SHA256_HEX, description="The criterion's definition it counts under.")
    documents_declared: bool = Field(description="The cell's evidence declared its documents (none, or some).")
    units: int = Field(
        ge=0, description="The cell's distinct units, the per-unit readings' denominator, never segments."
    )
    units_with_false: int = Field(
        ge=0,
        description="Distinct units holding at least one asserted contradicted world claim, in any of its segments.",
    )
    session_claims: int = Field(ge=0, description="Claims about the output itself, graded by no truth step.")
    by_judge: tuple[ClaimJudgeCounts, ...] = Field(
        default=(), description="The world claims' counts, one entry per judge key whose calls decided a verdict."
    )
    silent: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description="The candidate said nothing in the cell (its claim evidence holds no segment): graded with no "
        "call, it counts no unit and no claim, and carries no claim reading at all, so it is in no reading's "
        "population and never reads as 0 false claims; it is no loss, and each arm counts it apart. Its absence may "
        "track arm, so arms silent on shares of cells that differ beyond chance have the readings withheld, as uneven "
        "losses do. False (left out) for a cell with something said.",
    )
    grounded: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description="Whether the criterion asks groundedness (declares grounded_in), which alone gives the cell a "
        "grounded share: what lets every reading be computed from the tally, with no template in hand. False (left "
        "out) for a criterion with no groundedness reading.",
    )
    ground_asked: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description="Whether its ground step asked the grader anything: a passage of a document the candidate was "
        "given was shown, so a ground call was made. False (left out) where none was (the candidate was given no "
        "document of a grounded_in provenance, or none was read), where the criterion asks no groundedness, and on a "
        "tally stored before the field: then the cell has no unresolved share, since no grader was read.",
    )
    ground_loss: StoredClaimLoss | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Why the cell lost its ground step alone (CLAIM_LOSSES), which costs it the groundedness reading "
        "and no other: its truth counts stand, and it counts no grounded claim. None (left out) when the step was not "
        "lost, or not asked.",
    )
    web_loss: StoredClaimLoss | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Why the cell's web step failed (CLAIM_LOSSES), its grade's `web_loss`, which costs it only the "
        "web's decisions: the claims the web had not decided count unverifiable, never false, and every other count "
        "stands. None (left out) when the step did not fail, or was not asked.",
    )
    web_replayed: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description="Its grade's `web_replayed`: the cell's web checks read results a recording served, never a live "
        "search, so a page says its web verdicts are a recording's. Left out while False.",
    )
    web_stored: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description="Its grade's `web_stored`: its web step read again the checks its cell stored, under a later "
        "definition, and searched nothing; its readings pool apart from a cell that searched live under the same "
        "definition (claim_definitions). Left out while False.",
    )
    truth_sourced: bool | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Its grade's `truth_sourced`: whether a key fact, a case document or a web search could check the "
        "cell's claims for truth. Where False the cell carries no false-claims reading, never 0. None (left out) on a "
        "tally stored before it, and for a silent cell: not recorded, which is neither.",
    )
    maps_dropped: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description="Its evidence's `maps_dropped`: the hosts' text maps on the cell's documents would not fit the "
        "trace beside its grades, so none was stored. Provenance only: no count or reading reads it, and a page names "
        "the cells it marks. Left out while False.",
    )
    dropped: int = Field(
        default=0,
        ge=0,
        exclude_if=lambda value: value == 0,
        description="Items its extraction listed and dropped (ClaimGrade.dropped), of every scope and tag: counted for "
        "the cell, never per judge, since a dropped item has no verdict and no deciding call. 0 (left out) when none "
        "was, and on a tally stored before the count, which is true of it: then an item still failing lost the "
        "criterion.",
    )
    dropped_specific: int = Field(
        default=0,
        ge=0,
        exclude_if=lambda value: value == 0,
        description="Of `dropped`, the world items the extractor tagged specific and neither hedged nor attributed: "
        "the grounded share's population, whose denominator keeps them (a lower bound). 0 (left out) when none was, "
        "and on a tally stored before the count.",
    )
    asserted_true: int | None = Field(
        default=None,
        ge=0,
        exclude_if=lambda value: value is None,
        description="Asserted world claims read true: supported, or confirmed by the web (true_ungrounded), over every "
        "judge. None (left out) for a tally stored before the count, which no other count gives, so the readings that "
        "need it are absent.",
    )
    undetermined_causes: UndeterminedCauses | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Its asserted world claims neither true nor false, over every judge, each counted under why: case "
        "evidence in conflict, checked on the web and unsettled, nominated and not checked, left by a failed web step, "
        "or never sent to the web. The parts add up to the asserted claims less the true and the contradicted, so it "
        "needs `asserted_true`. None (left out) for a tally stored before the split, which no other count gives, so "
        "its five readings are absent, never 0.",
    )
    web_units: tuple[ClaimUnitWeb, ...] = Field(
        default=(),
        exclude_if=lambda value: not value,
        description="How the cell's web budget reached its units: one entry per unit holding a claim nominated for the "
        "web check, the claims outside every unit under unit None last, each with its nominated claims that restate "
        "nothing and how many were checked, in unit order. The budget is spread across units (each unit takes one "
        "check before any takes another), so a per-unit reading can say how its units were sampled. Empty (left out) "
        "where nothing was nominated, and on a tally stored before the field, which a re-tally of its grade fills.",
    )
    derived: dict[str, float] = Field(
        default_factory=dict,
        exclude_if=lambda value: not value,
        description="The host's readings of the cell's grade under this criterion (each measure declaring "
        "`derived_from` this criterion), by name, as its claim reader answered them when the tally was made: a "
        "boolean reading as 1 or 0. A reading the reader left out is one the cell does not carry. Empty (left out) "
        "for a criterion no measure derives from.",
    )

    derived_unread: str | None = Field(
        default=None,
        min_length=1,
        max_length=CLAIM_READER_DEFECT_CHARS,
        exclude_if=lambda value: value is None,
        description="Why the host's claim reader could not read this cell (it raised, or answered what its measures "
        "cannot hold), as recorded when the tally was made: the cell's counts stand, it carries none of the readings "
        "derived from the criterion, and a re-measure with a fixed reader reads them from the stored grade. None (left "
        f"out) when the reader read it, or none is registered. At most CLAIM_READER_DEFECT_CHARS "
        f"({CLAIM_READER_DEFECT_CHARS}) characters.",
    )

    @field_validator("derived", mode="after")
    @classmethod
    def _derived_readings_are_finite(cls, derived: dict[str, float]) -> dict[str, float]:
        """:raises ValueError: A derived reading is not a finite number, or is named by a blank name."""
        if bad := sorted(name for name, value in derived.items() if not name.strip() or not math.isfinite(value)):
            raise ValueError(f"a tally's derived readings are finite numbers under a name, and {bad} are not")
        return derived

    @model_validator(mode="after")
    def _one_entry_per_judge(self) -> Self:
        """Refuse counts the cell's claims could not give.

        :raises ValueError: More units with a false claim than units, or than asserted contradicted claims (a unit
            holds a false claim only by holding one); derived readings beside a reader's defect; a grounded claim where no documents were declared, where the
            ground step was lost, or where the criterion asks no groundedness; an unresolved claim anywhere but a ground
            step that was asked and not lost; a lost ground step where it asks none;
            a ground step lost to undeclared documents where documents were declared; more dropped asserted specific
            world items than dropped items; a silent cell counting a unit, a claim, a dropped item, a loss or a
            derived reading; undetermined causes beside no true count, whose parts do not add up to the asserted claims
            neither true nor false, or a cause above its judges' count of that state; or two entries for one judge.
        """
        if self.silent and (
            self.units
            or self.session_claims
            or self.by_judge
            or self.dropped
            or self.ground_asked
            or self.ground_loss is not None
            or self.web_loss is not None
            or self.derived
            or self.derived_unread is not None
            or self.asserted_true
        ):
            raise ValueError(
                "a silent cell's tally counts no unit, no claim and no dropped item, loses no step and carries no "
                "derived reading"
            )
        if self.silent and self.web_units:
            raise ValueError("a silent cell's tally reaches no unit with the web budget")
        units = [entry.unit for entry in self.web_units]
        placed = sorted(unit for unit in units if unit is not None)
        if units != [*placed, *([None] if None in units else [])] or len(set(units)) != len(units):
            raise ValueError(f"a tally's web units are each listed once, in unit order, None last: {units}")
        if placed and placed[-1] >= self.units:
            raise ValueError(f"a tally's web units name unit {placed[-1]}, and it counts {self.units} units")
        if self.ground_loss == "documents_undeclared" and self.documents_declared:
            raise ValueError("a tally lost its ground step to undeclared documents, and the cell declared them")
        if self.dropped_specific > self.dropped:
            raise ValueError(
                f"a tally counts {self.dropped_specific} dropped asserted specific world items, of {self.dropped} "
                "dropped"
            )
        if self.units_with_false > self.units:
            raise ValueError(f"a tally counts {self.units_with_false} units with a false claim, of {self.units} units")
        if self.derived_unread is not None and self.derived:
            raise ValueError("a tally whose claim reader could not read the cell carries none of its readings")
        false = sum(entry.asserted_contradicted for entry in self.by_judge)
        if self.units_with_false > false:
            raise ValueError(
                f"a tally counts {self.units_with_false} units with a false claim, and {false} asserted contradicted "
                "claims: each such unit holds one"
            )
        if self.asserted_true is not None:
            # An asserted claim is true, false or undetermined, and each part is one of the claims of that verdict.
            asserted = sum(entry.asserted for entry in self.by_judge)
            decided_true = sum(e.claims - e.contradicted - e.unverifiable for e in self.by_judge)
            unverifiable = sum(entry.unverifiable for entry in self.by_judge)
            if (
                self.asserted_true + false > asserted
                or self.asserted_true > decided_true
                or asserted - self.asserted_true - false > unverifiable
            ):
                raise ValueError(
                    f"a tally counts {self.asserted_true} asserted claims true, and its judges count {asserted} "
                    f"asserted, {false} of them false, {decided_true} claims true and {unverifiable} unverifiable"
                )
        if (causes := self.undetermined_causes) is not None:
            if self.asserted_true is None:
                raise ValueError(
                    "a tally splits its undetermined claims by cause, and counts no true claims: the undetermined "
                    "claims are the asserted ones less the true and the false, so the split needs asserted_true"
                )
            undetermined = sum(entry.asserted for entry in self.by_judge) - self.asserted_true - false
            parts = causes.conflict + causes.unsettled + causes.skipped + causes.lost + causes.unsearched
            if parts != undetermined:
                raise ValueError(
                    f"a tally splits {parts} undetermined claims by cause, and counts {undetermined} asserted claims "
                    "neither true nor false"
                )
            # Each cause is a part of the claims of every tag its judges count under the same state.
            nested = (
                ("conflict", causes.conflict, sum(entry.evidence_conflicts for entry in self.by_judge)),
                ("unsettled", causes.unsettled, sum(entry.web_checked for entry in self.by_judge)),
                ("skipped", causes.skipped, sum(entry.web_skipped for entry in self.by_judge)),
            )
            if over := [name for name, part, whole in nested if part > whole]:
                raise ValueError(f"a tally's undetermined causes do not nest in its judges' counts: {', '.join(over)}")
        if not self.documents_declared and any(entry.grounded_specific for entry in self.by_judge):
            raise ValueError("a tally counts grounded claims, and the cell declared no documents to ground them")
        if not self.grounded and (self.ground_loss is not None or any(e.grounded_specific for e in self.by_judge)):
            raise ValueError(
                "a tally of a criterion that asks no groundedness counts grounded claims or a lost ground step"
            )
        if self.ground_loss is not None and any(entry.grounded_specific for entry in self.by_judge):
            raise ValueError(
                f"a tally counts grounded claims, and the cell lost its ground step ({self.ground_loss!r}), which "
                "grounds none"
            )
        if self.ground_asked and not (self.grounded and self.documents_declared):
            raise ValueError(
                "a tally's ground step asked the grader, and the criterion asks no groundedness or the cell declared "
                "no documents"
            )
        if any(entry.unresolved_specific for entry in self.by_judge) and not (
            self.ground_asked and self.ground_loss is None
        ):
            raise ValueError(
                "a tally counts unresolved claims, which only a ground step that was asked and not lost leaves"
            )
        keys = [
            (
                entry.served_model,
                entry.judge_temperature,
                None if entry.judge_sent_settings is None else request_settings_order(entry.judge_sent_settings),
            )
            for entry in self.by_judge
        ]
        if len(set(keys)) != len(keys):
            raise ValueError("a tally holds two entries for one judge; one entry per judge key")
        return self


def eval_trace_doc_id(result_id: str) -> str:
    """Doc id for a result's :class:`EvalTrace` sibling.

    Derived from the result id so a detail read can point-read the payload instead of
    querying for it. Suffixed rather than reusing the result id because both documents
    share a container and a partition, where an identical id IS the same row.

    **One payload per result id, so one per cell of a run.** A run's cell takes its id from its
    coordinates (:func:`cell_result_id`), the run's id among them, so another run of the same
    (test case, model, k) is another result with its own payload beside it — the two runs are two
    observations — while the same cell written again replaces its payload rather than adding one.
    """
    return f"{result_id}:trace"


class EvalTrace(CoreDocumentModel):
    """The candidate's output, what its judge read, and the OTel spans — stored beside a result, not inside it.

    ``trace`` carries the candidate's output exactly as its kind handed it back (for a
    conversation, its turns; for a document, the document); ``otel_trace`` carries the harvested
    spans. Both are lists of dicts rather than typed shapes on purpose — the engine never looks
    inside one, and pinning a shape here would make every kind's output a schema change.

    ``judge_evidence`` is what the judge was sent, as the kind rendered it, and
    ``judged_artifact`` the kind's declaration that picked the axes. They are stored because a
    re-judge must ask the same question the first judge was asked: rebuilding the evidence from
    ``trace`` would need the kind's renderer, and a renderer that has changed since — or a kind
    no longer wired — would score a different input under the old result. Both are set together
    or not at all: a cell whose kind is unjudged, or whose candidate produced nothing, has none.

    **They live in their own document because of what they weigh.** The two dominate a
    result's size — in an illustrative 120 kB ``eval_result``, a 90 kB ``trace`` and a
    21 kB ``otel_trace`` are 92% of the row — and no list, aggregate or cost path
    reads them. Splitting them out is what makes a scope-wide
    aggregate read tens of MB instead of GB.

    ``id`` is :func:`eval_trace_doc_id` of the result's id — derived, not random, so
    a detail read is a point read on the result's own partition and the write is
    idempotent **per result id**: writing the same result twice overwrites its payload
    instead of duplicating it. A run's cell has one result id (:func:`cell_result_id`), so
    one payload; another run of the same (test case, model, k) has its own id, so it writes a
    new payload beside the old pair rather than replacing it, which is correct, since the two
    runs are two observations. It is **not** the bare result id: both documents live in the same
    container, so reusing it would collide. ``result_id`` carries the link explicitly
    rather than leaving it to be parsed back out of the key.
    """

    id: str = Field(min_length=1)
    doc_type: Literal["eval_trace"] = "eval_trace"
    schema_version: CoreSchemaVersion = CORE_SCHEMA_VERSION
    scope_id: str = Field(min_length=1)
    #: The result this belongs to. Stored rather than derived from ``id`` so the
    #: document answers "whose is this" on its own.
    result_id: str = Field(min_length=1)
    #: Read by the run-scoped delete sweeps (a host's orphan cleanup), which
    #: reclaim payloads BY RUN. That is deliberately not derived per result id: a payload
    #: whose result was already deleted is unreachable any other way, and it is the largest
    #: row in the container.
    eval_run_id: str = Field(min_length=1)

    trace: list[dict[str, Any]] = Field(default_factory=list)
    otel_trace: list[dict[str, Any]] = Field(default_factory=list)
    #: What the judge was sent for this cell, as its kind rendered it. ``None`` when nothing was
    #: rendered for a judge: an unjudged kind, or a candidate that produced nothing.
    judge_evidence: JudgeEvidence | None = None
    #: The kind's declaration that picked the judged axes, stored with the evidence it applies to.
    judged_artifact: JudgedArtifact | None = None
    #: The calls the candidate made that succeeded, and apart from them those a tool refused, as its kind
    #: recorded them and graded its goal checks against. Stored so a re-check re-grades from what the candidate
    #: did rather than from the verdicts alone. ``None`` when the kind keeps no ledger.
    call_ledger: CallLedger | None = None
    #: The world the cell left behind, keyed by declared dimension name: every dimension of every carrier
    #: the cell attached, read back through its ``read`` handle once the kind's ``invoke`` returned (or
    #: earlier, when the kind read it to grade against — one read either way). Stored so a re-check
    #: re-grades a ``state.*`` check from what the world held rather than from the verdict alone.
    #: ``None`` when nothing was read: a host with no world, a kind that never seeded through its world
    #: session, or a cell cut off before its end state was read.
    end_state: VerbatimJsonObject | None = None
    #: What the cell's claims are listed from and graded against, as its kind rendered it (#1287): beside
    #: ``judge_evidence``, never in it, and independent of it, so a cell of a kind whose declaration is unjudged may
    #: carry it, and is claim-graded all the same. ``None`` (left out of the document) for a cell with none.
    claim_evidence: ClaimEvidence | None = Field(default=None, exclude_if=lambda value: value is None)
    #: Each claim criterion's grade of this cell, by the criterion's name. Empty (left out) for a cell none graded.
    claim_grades: dict[DimName, ClaimGrade] = Field(default_factory=dict, exclude_if=lambda grades: not grades)
    #: Each claim criterion that lost the cell, or lost its ground or web step while it ran, by the criterion's name:
    #: every call it made that returned, in the order made, each with its step and the failure it named to the model,
    #: and the failure that lost it, so what spent a budget is read from the record, never from a paid re-grade. A
    #: criterion that lost a step keeps its grade too, whose calls these are; where the deadline struck in its ground
    #: or web step, the grade kept is the one its earlier steps left, and the record also holds the calls that
    #: returned after them. A re-judge that grades a criterion again replaces its record with its own:
    #: none when it graded it, or what spent the re-judge when it lost it again. Empty (left out) for a cell that lost
    #: no criterion and no step, or whose losses made no call.
    claim_losses: dict[DimName, ClaimLossRecord] = Field(default_factory=dict, exclude_if=lambda losses: not losses)
    #: Each claim criterion graded again under a later definition (``EvalResult.claim_regrades``), by the criterion's
    #: name: every grade a re-grade replaced in :attr:`claim_grades`, oldest first, each naming the definition it was
    #: graded under (``criterion_fingerprint``), which the re-grade's record names as its prior's ``fingerprint``.
    #: Written in the same write as the grade that replaced it, so the old grade outlives a result write that loses
    #: after it. Never read as current: no reading, tally or label reads it. Counted in :data:`CLAIM_TRACE_BYTES`
    #: beside the live grades, so a re-grade is refused before anything is spent when the grade it would keep, beside a
    #: new grade of its size, would not fit; and in no identity, fingerprint or digest. Empty (left out) for a cell
    #: never graded again under a later definition, or whose criteria held no grade when they were.
    claim_grades_replaced: dict[DimName, list[ClaimGrade]] = Field(
        default_factory=dict, exclude_if=lambda replaced: not replaced
    )

    @model_validator(mode="after")
    def _evidence_and_its_declaration_travel_together(self) -> Self:
        """Refuse evidence without the declaration that picks its axes, or the reverse.

        A re-judge reads both: evidence alone cannot say whether the transcript and outcome axes
        apply, and a declaration alone has nothing to send. An unjudged declaration has no
        evidence by definition, so it is never stored. Claim evidence is no part of the pair.
        """
        if (self.judge_evidence is None) != (self.judged_artifact is None):
            raise ValueError("judge_evidence and judged_artifact are stored together or not at all")
        if self.judged_artifact is JudgedArtifact.UNJUDGED:
            raise ValueError("an unjudged kind renders no judge evidence, so none is stored for it")
        return self

    @model_validator(mode="after")
    def _claim_grades_read_their_evidence(self, info: ValidationInfo) -> Self:
        """Refuse a claim grade with no claim evidence to have graded, a claim that is no slice of its segment, a
        dropped item in a segment the evidence lacks, or a claims payload (the evidence, the grades and the grades a re-grade replaced) over :data:`CLAIM_TRACE_BYTES`.
        A stored read (told by the validation's context, :func:`~threetears.evals.schema.base.stored_read`) is held to
        what any build stored and never refused for its maps; a trace built here is measured as every decision is.

        :raises ValueError: One of those.
        """
        if self.claim_grades and self.claim_evidence is None:
            raise ValueError("a trace holds claim grades only beside the claim evidence they graded")
        segments = self.claim_evidence.segments if self.claim_evidence is not None else ()
        for criterion, grade in self.claim_grades.items():
            for place, item in enumerate(grade.dropped):
                if item.segment >= len(segments):
                    raise ValueError(
                        f"{criterion} dropped item {place} names segment {item.segment}, of {len(segments)}"
                    )
            for place, claim in enumerate(grade.claims):
                if claim.segment >= len(segments):
                    raise ValueError(f"{criterion} claim {place} names segment {claim.segment}, of {len(segments)}")
                segment = segments[claim.segment]
                if claim.unit != segment.unit:
                    raise ValueError(
                        f"{criterion} claim {place} reads unit {claim.unit}, and its segment is in unit {segment.unit}"
                    )
                if segment.text[claim.start : claim.end] != claim.excerpt:
                    raise ValueError(f"{criterion} claim {place}'s excerpt is not its segment's text at its offsets")
        if self.claim_evidence is None and not self.claim_grades and not self.claim_grades_replaced:
            return self
        read = stored_read(info)
        if read:
            # A stored trace is held to what every build stored it under: without its provenance, which a build before
            # the maps measured without too (it kept them unread), and without its unit material, which the write
            # that stored it counted. It is read as stored, maps and all, never refused
            # for them and never changed: only a write decides a drop (stored_claim_evidence), with the reservation.
            held = self._claims_bytes(None if self.claim_evidence is None else self.claim_evidence.provenance_free())
        else:
            # Built here: measured as every cap decision measures it (ClaimEvidence.measured), the record of a drop
            # reserved, so evidence with maps and without is decided alike.
            held = self._claims_bytes(None if self.claim_evidence is None else self.claim_evidence.measured())
        if held > CLAIM_TRACE_BYTES:
            raise ValueError(
                f"a trace's claim evidence and grades, those a re-grade replaced included, take {held} bytes, and "
                f"CLAIM_TRACE_BYTES allows {CLAIM_TRACE_BYTES}"
            )
        if not read and (mapped := self.stored_claims_bytes()) > CLAIM_TRACE_BYTES:
            raise ValueError(
                f"a trace's claims payload takes {mapped} bytes with its documents' text maps, and CLAIM_TRACE_BYTES "
                f"allows {CLAIM_TRACE_BYTES}: the engine stores such evidence without its maps "
                "(ClaimEvidence.without_maps), recording the drop"
            )
        return self

    def stored_claims_bytes(self) -> int:
        """How many bytes the trace's claims payload takes as it is stored: its evidence whole, maps and the record of
        their drop included, its grades and the grades a re-grade replaced.

        :return: The bytes, as UTF-8 JSON.
        """
        evidence = self.claim_evidence
        return self._claims_bytes(None if evidence is None else evidence.model_dump(mode="json", exclude_none=False))

    def _claims_bytes(self, evidence: dict[str, Any] | None) -> int:
        """The claims payload's bytes as the trace's own dump holds it, the evidence dumped as ``evidence``: a key the
        dump leaves out (no grade replaced) is not counted, so a stored trace is measured as every build measured it.
        """
        dumped = self.model_dump(
            mode="json", include={"claim_evidence", "claim_grades", "claim_grades_replaced"}, exclude_none=False
        )
        if "claim_evidence" in dumped:
            dumped["claim_evidence"] = evidence
        return _serialized_bytes(dumped)


class CutReread(EvalDocumentModel, CoreShapeModel):
    """PROVISIONAL. What a re-measure kept of a cell's claims when it recorded or moved their cut
    (:attr:`MeasureReread.cut`)."""

    was: ClaimCut | None = Field(
        description="The cut the cell's claims were counted under before; None: recorded none (stored before cuts were)."
    )
    tallies: dict[DimName, ClaimTally] = Field(
        default_factory=dict,
        exclude_if=lambda tallies: not tallies,
        description="criterion -> its tally as it stood, for each tally counted again under the new cut. Empty where "
        "only the cut was recorded and no count moved.",
    )


class MeasureReread(EvalDocumentModel, CoreShapeModel):
    """One re-read of a result's host measures under another definition, recorded on the result it changed.

    Written by a re-measure of the result's run (``threetears.evals.run.remeasure_run``). It keeps what the cell
    wrote, so a re-read result is never indistinguishable from one whose cell wrote the value it holds.
    """

    reread_at: str = Field(default_factory=utc_now_iso)
    definitions: dict[str, str] = Field(
        default_factory=dict,
        description="measure key -> the definition digest its value was read again under, for each measure re-read. "
        "Empty only where the re-read recorded or moved the cell's claim cut and read no measure again (``cut``).",
    )
    was: dict[str, bool | float | str] = Field(
        default_factory=dict,
        description=(
            "measure key -> the value the result held before, for each re-read measure it held one of. A measure "
            "absent here and present in host_measures was first read by this re-read."
        ),
    )
    cut: CutReread | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="PROVISIONAL. Where the re-read recorded or moved the cut the cell's claims are counted under: the "
        "cut before, and the tallies it replaced.",
    )

    @model_validator(mode="after")
    def _read_something(self) -> Self:
        """:raises ValueError: The re-read names no measure and no cut."""
        if not self.definitions and self.cut is None:
            raise ValueError("a measure re-read reads at least one measure again, or records or moves a claim cut")
        return self


class JudgeRescore(EvalDocumentModel, CoreShapeModel):
    """One re-judge of a result's failed judge dimensions, recorded on the result it changed.

    A judge call can fail after the trial it scores has finished — a reply cut off at its
    output cap, an unparseable score — and the cell stores that dimension as missing. A
    re-judge asks the same judge the same question again from the stored transcript, under
    the apparatus the run recorded, and writes any score it gets where the judge phase would
    have put it. This entry is what keeps that visible: without it a re-scored result is
    indistinguishable from one scored in a single pass.

    **Its spend is recorded here and nowhere else.** ``EvalResult.cost_usd`` and ``usage``
    measure the cell as it ran; a re-judge is apparatus spend paid later, and folding it in
    would make one cell's cost depend on whether an operator re-scored it.
    """

    rejudged_at: str = Field(default_factory=utc_now_iso)
    dims: list[DimName] = Field(min_length=1, description="The failed dims re-asked, in dimension order.")
    prior_judge_error: str = Field(
        min_length=1, description="The result's ``judge_error`` before this re-judge, verbatim."
    )
    scores: dict[DimName, int] = Field(
        default_factory=dict,
        description="dim -> the score the re-judge produced (1-5, or 1/0 on pass/fail), for each dim that scored.",
    )
    errors: dict[DimName, str] = Field(
        default_factory=dict, description="dim -> why it failed again, for each dim that did not score."
    )
    cannot_tell: dict[DimName, ModelProse] = Field(
        default_factory=dict,
        description="dim -> the judge's reason, for each dim it answered it could not score from the evidence.",
    )
    judge_model: str = Field(
        min_length=1, description="The run's judge pin, which scored every dim whose config names no model."
    )
    judge_config_ids: dict[DimName, str] = Field(
        default_factory=dict,
        description=(
            "dim -> the versioned JudgeConfig that answered, or a ``builtin:`` id = the built-in prompt, by its "
            "wording. Absent = the call raised before the service could name either (that dim then has an entry "
            "in ``errors``)."
        ),
    )
    usage: list[RoleUsage] = Field(default_factory=list, description="The re-judge's own judge-role usage rows.")
    cost_usd: float | None = Field(
        ge=0.0,
        description=(
            "What the re-judge cost. Not part of ``EvalResult.cost_usd``. None when any of its judge calls "
            "went unpriced: unknown, never zero."
        ),
    )


class ClaimRescore(EvalDocumentModel, CoreShapeModel):
    """One re-judge of a result's lost claim criteria, recorded on the result it changed.

    A criterion lost after its cell's trial finished (a reply cut short, the provider failing a call, the cap, a
    deadline) is graded again whole from the claim evidence the cell's trace stores, by the same judge under the same
    criterion fingerprint. A completed grade whose web step was lost alone (its ``web_loss``) has that step finished
    instead, and nothing else: its truth and ground steps stand as stored, and the checks it made are never searched
    again (``web_steps``). This entry keeps either visible: without it a re-graded criterion is indistinguishable from
    one graded in a single pass. A pending criterion settled from its stored grade with no call completes the cell's
    own write and records none.

    **Its spend is recorded here and nowhere else**, as a :class:`JudgeRescore`'s is: ``EvalResult.cost_usd`` and
    ``usage`` measure the cell as it ran.
    """

    rejudged_at: str = Field(default_factory=utc_now_iso)
    criteria: list[DimName] = Field(
        min_length=1,
        description="The criteria graded again, in the template's order: each lost one whole, and each in `web_steps` "
        "its web step alone.",
    )
    prior: dict[DimName, StoredClaimLoss] = Field(
        description="criterion -> what the result held for it before this re-judge, verbatim: its claim_failures "
        "entry, or for one in `web_steps` its tally's web_loss."
    )
    lost: dict[DimName, StoredClaimLoss] = Field(
        default_factory=dict,
        description="criterion -> why a criterion graded again was lost again (CLAIM_LOSSES): the criterion, or for "
        "one in `web_steps` its web step again, its truth standing.",
    )
    web_steps: list[DimName] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
        description="The criteria of `criteria` whose completed grade had its lost web step finished, and nothing "
        "else: their truth and ground steps stand as stored. Left out while empty.",
    )
    skipped: dict[DimName, StoredClaimLoss] = Field(
        default_factory=dict,
        exclude_if=lambda value: not value,
        description="criterion -> the loss it was left as stored with, not graded again: a criterion or web step lost "
        "to the trace's cap (evidence_over_cap), whose evidence a re-judge reads unchanged, so the grade would outgrow "
        "the trace again. Left out while empty.",
    )
    judge_model: str = Field(min_length=1, description="The run's judge pin, which every claims call was sent on.")
    usage: list[RoleUsage] = Field(default_factory=list, description="The re-judge's own judge-role usage rows.")
    cost_usd: float | None = Field(
        ge=0.0,
        description=(
            "What the re-judge cost. Not part of ``EvalResult.cost_usd``. None when any of its calls went unpriced: "
            "unknown, never zero."
        ),
    )

    @model_validator(mode="after")
    def _one_account_per_criterion(self) -> Self:
        """Refuse a re-judge whose criteria do not add up.

        :raises ValueError: ``prior`` names other criteria than it graded again, a criterion is lost again, or had
            its web step finished, that was not graded again, or one is both graded again and skipped.
        """
        if set(self.prior) != set(self.criteria):
            raise ValueError("a claim re-judge's prior losses name exactly the criteria it graded again")
        if stray := sorted(set(self.lost) - set(self.criteria)):
            raise ValueError(f"claim criteria {', '.join(map(repr, stray))} are lost again, and were not graded again")
        if stray := sorted(set(self.web_steps) - set(self.criteria)):
            raise ValueError(
                f"claim criteria {', '.join(map(repr, stray))} had their web step finished, and were not graded again"
            )
        if both := sorted(set(self.skipped) & set(self.criteria)):
            raise ValueError(f"claim criteria {', '.join(map(repr, both))} are both graded again and skipped")
        return self


class ClaimRegradePrior(EvalDocumentModel, CoreShapeModel):
    """What a result held for one claim criterion before it was graded again under today's definition, verbatim.

    Kept so the tally a re-grade replaced stays readable beside the one that replaced it. **Never read as current and
    never pooled**: every reading is computed from ``EvalResult.claim_tallies``, and the measure walk reads no
    re-grade record (``RECORD_CARRIERS``). The grade it replaced stays on the cell's trace
    (``EvalTrace.claim_grades_replaced``, under :attr:`fingerprint`), written in the same write as the grade that
    replaced it, so no read of a result carries a trace-sized grade and a result write lost after the trace's loses no
    grade.
    """

    fingerprint: str | None = Field(
        pattern=_SHA256_HEX,
        description="The definition the criterion was graded under (EvalResult.claim_fingerprints, else its tally's); "
        "None where the cell recorded none.",
    )
    tally: ClaimTally | None = Field(
        default=None, description="Its tally (EvalResult.claim_tallies); None where the cell had lost the criterion."
    )
    loss: StoredClaimLoss | None = Field(
        default=None, description="Its loss (EvalResult.claim_failures); None where the cell had a tally."
    )

    @model_validator(mode="after")
    def _tallied_or_lost(self) -> Self:
        """Refuse a prior that held both a tally and a loss, or neither: a result holds one of the two per criterion.

        :raises ValueError: Both or neither are set.
        """
        if (self.tally is None) == (self.loss is None):
            raise ValueError("a re-graded criterion held a tally or a loss before it was graded again, never both")
        return self


class ClaimRegrade(EvalDocumentModel, CoreShapeModel):
    """One re-grade of a result's claim criteria under today's definition, recorded on the result it changed.

    A stored cell graded under an earlier definition of a criterion (its recorded fingerprint is not today's) is graded
    again from what the cell stored, under today's, whether its grade completed, lost a step, or was lost whole
    (``regrade(..., claims_definition="current")``). Its new grade, tally and fingerprint replace the old ones where
    every reader reads them; this entry keeps the fingerprint and the tally or loss it replaced (``prior``), and the
    trace keeps the grade (``EvalTrace.claim_grades_replaced``), so the old grade stays visible and is never read as
    current. A :class:`ClaimRescore` records a re-judge under the definition the cell recorded; this records a
    move to another definition, which is why the two are apart.

    **Its spend is recorded here and nowhere else**, as a :class:`ClaimRescore`'s is: ``EvalResult.cost_usd`` and
    ``usage`` measure the cell as it ran.
    """

    rejudged_at: str = Field(default_factory=utc_now_iso, description="When the re-grade was stored.")
    criteria: list[DimName] = Field(
        min_length=1, description="The criteria graded again under today's definition, in the template's order."
    )
    prior: dict[DimName, ClaimRegradePrior] = Field(
        description="criterion -> what the result and its trace held for it before this re-grade (ClaimRegradePrior)."
    )
    fingerprints: dict[DimName, str] = Field(
        description="criterion -> the definition it was graded again under: today's fingerprint when it was graded."
    )
    lost: dict[DimName, StoredClaimLoss] = Field(
        default_factory=dict,
        exclude_if=lambda value: not value,
        description="criterion -> why it was lost under today's definition (CLAIM_LOSSES), its old tally kept on "
        "`prior`. Left out while empty.",
    )
    judge_model: str = Field(min_length=1, description="The run's judge pin, which every claims call was sent on.")
    usage: list[RoleUsage] = Field(default_factory=list, description="The re-grade's own judge-role usage rows.")
    cost_usd: float | None = Field(
        ge=0.0,
        description=(
            "What the re-grade cost, searches included. Not part of ``EvalResult.cost_usd``. None when any of its calls "
            "went unpriced: unknown, never zero."
        ),
    )

    @model_validator(mode="after")
    def _one_account_per_criterion(self) -> Self:
        """Refuse a re-grade whose criteria do not add up.

        :raises ValueError: ``prior`` or ``fingerprints`` names other criteria than it graded again, a fingerprint is
            not a sha256 digest, or a criterion is lost that was not graded again.
        """
        if set(self.prior) != set(self.criteria) or set(self.fingerprints) != set(self.criteria):
            raise ValueError("a claim re-grade's prior and fingerprints name exactly the criteria it graded again")
        if malformed := sorted(
            name for name, value in self.fingerprints.items() if not re.fullmatch(_SHA256_HEX, value)
        ):
            raise ValueError(f"claim criteria {', '.join(map(repr, malformed))} name a fingerprint that is not sha256")
        if stray := sorted(set(self.lost) - set(self.criteria)):
            raise ValueError(f"claim criteria {', '.join(map(repr, stray))} are lost, and were not graded again")
        return self


class RepeatedScore(EvalDocumentModel, CoreShapeModel):
    """One dimension's stored judge score, asked again of the same judge from the same evidence.

    The pair a judge's self-agreement is read from: ``first_score`` is the score the result held
    when the repeat was asked, and the repeat's answer sits beside it. Both are carried here rather
    than the first read back off the result later, because a re-judge may rewrite the result's
    score afterwards, and a pair whose halves were read at different moments is not one pair.
    """

    dim: DimName = Field(min_length=1, description="The dimension asked again.")
    scale: RubricScale = Field(description="The scale the first score was on, and the repeat was asked on.")
    first_score: int = Field(description="The score the result held on the dimension when the repeat was asked.")
    first_served_model: str | None = Field(
        description=(
            "The model that served the first score, as its response named it; None when it named none. "
            "The judge whose self-agreement this pair measures."
        ),
    )
    first_judge_config_id: str | None = Field(
        description=(
            "The versioned JudgeConfig that asked for the first score, as the result recorded it, or a "
            "``builtin:`` id = the built-in prompt, by its wording; None = the result records no judge for it (a "
            "score made outside a judge phase). The rest of the judge's identity: a repeat answered under another "
            "config, or another built-in wording, measures a different judge, and is not paired."
        ),
    )
    first_judge_temperature: JudgeTemperature | None = Field(
        default=None,
        description=(
            "The temperature the first score was sent at, as it recorded it; None for a score made outside a judge "
            "phase. A repeat sent at another temperature — or beside a first score that recorded none — measures a "
            "different (or an unknown) judge, and is not paired."
        ),
    )
    first_judge_sent_settings: ClientRequestSettings | None = Field(
        default=None,
        description=(
            "The request settings the first score's call was actually sent with, as the score recorded them "
            "(``RubricScore.judge_sent_settings``); None = unverified, or a score made outside a judge phase."
        ),
    )
    repeat: RubricScore | None = Field(
        default=None, description="The repeat's score, when the judge scored the dimension again."
    )
    error: str | None = Field(default=None, description="Why the repeat call failed, when it did.")
    cannot_tell: ModelProse | None = Field(
        default=None, description="The judge's reason, when the repeat answered it could not score the dimension."
    )

    @model_validator(mode="after")
    def _one_answer_on_the_scale(self) -> Self:
        """Refuse a repeat with no answer or two, a first score off its scale, or a repeat on another dim or scale.

        :raises ValueError: Not exactly one of ``repeat``, ``error`` and ``cannot_tell`` is set, ``first_score``
            is off ``scale``, or ``repeat`` scores another dimension or scale.
        """
        answers = [name for name in ("repeat", "error", "cannot_tell") if getattr(self, name) is not None]
        if len(answers) != 1:
            raise ValueError(f"a repeated score carries exactly one of repeat, error and cannot_tell; got {answers}")
        low, high = SCALES[self.scale].scores
        if not low <= self.first_score <= high:
            raise ValueError(f"first_score {self.first_score} is off the {self.scale} scale [{low}, {high}]")
        if self.repeat is not None and (self.repeat.dim != self.dim or self.repeat.scale != self.scale):
            raise ValueError(
                f"the repeat scored {self.repeat.dim!r} on {self.repeat.scale!r}, not {self.dim!r} on {self.scale!r}"
            )
        return self


class JudgeRepeat(EvalDocumentModel, CoreShapeModel):
    """One repeat of a result's judge scores: the same judge asked the same question again, recorded beside them.

    A judge's agreement with ITSELF — re-scoring evidence it already scored, under the apparatus the run
    recorded — is what the ``separation`` evidence tier reads
    (:func:`threetears.evals.analysis.judge_self_agreement`). A repeat never changes the result's scores:
    it is a measurement OF the judge, so the scores the cell was judged with stay the ones every lens
    reads, and this entry is the only place the repeat's answers live.

    **Its spend is not here.** Each call a repeat makes is priced before it is made and written to the
    out-of-run ledger (:class:`~threetears.evals.schema.out_of_run_spend.OutOfRunSpend`, purpose ``judge``,
    stamped with the run), which is the one record of what it cost.
    """

    repeated_at: str = Field(default_factory=utc_now_iso)
    judge_model: str = Field(
        min_length=1, description="The run's judge pin, which scored every dim whose config names no model."
    )
    scores: list[RepeatedScore] = Field(
        min_length=1, description="One entry per dimension asked again, in dimension order."
    )
    judge_config_ids: dict[DimName, str] = Field(
        default_factory=dict,
        description=(
            "dim -> the versioned JudgeConfig that answered the repeat, or a ``builtin:`` id = the built-in prompt, by "
            "its wording, for every dim the repeat asked."
        ),
    )
    sample: SampleKind | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "How the result was chosen for the repeat: ``random`` = asked of every result of the run, in an order the "
            "engine drew, so the results repeated before any stop are a random draw from the run's; ``selected`` = "
            "named by id. None = a repeat stored before this was recorded. Only a random draw stands for an arm's "
            "results, so only it is read into the arm's re-score noise."
        ),
    )

    @field_validator("scores")
    @classmethod
    def _each_dim_once(cls, scores: list[RepeatedScore]) -> list[RepeatedScore]:
        """Refuse a repeat asking one dimension twice — two answers to one question in one repeat."""
        dims = [score.dim for score in scores]
        if repeated := sorted({dim for dim in dims if dims.count(dim) > 1}):
            raise ValueError(f"a repeat asks each dimension once; repeated: {repeated}")
        return scores


class SecondJudge(EvalDocumentModel, CoreShapeModel):
    """A judge other than the one a run was scored by: a model, the prompt per dimension, and a temperature.

    The three things a judge's identity is made of (:class:`~threetears.evals.analysis.JudgeKey`), named for a
    second opinion on stored evidence (:func:`~threetears.evals.run.second_judge_work`). Every dimension is sent to
    ``model``, whatever model a prompt's config names: the second judge is the one named here.
    """

    model: str = Field(min_length=1, description="The model every dimension is sent to.")
    config_ids: dict[DimName, str] | None = Field(
        default=None,
        description=(
            "dim -> the versioned JudgeConfig whose prompt asks for that dimension. None = the prompts the run "
            "recorded, so only the model (and the temperature, when set) differ. A dimension absent from a map "
            "given here is asked with the built-in prompt."
        ),
    )
    temperature: float | None = Field(
        default=None,
        ge=0.0,
        le=2.0,
        description=(
            "The temperature every call is requested at. None = what each dimension's prompt asks for (its "
            "config's temperature, else the default every unconfigured dimension is judged at). Each score "
            "records what was actually sent."
        ),
    )


class SecondJudgeScore(EvalDocumentModel, CoreShapeModel):
    """One dimension's stored judge score beside a second judge's answer to the same question.

    The pair inter-judge agreement and judge drift are read from. Both halves are carried here, as a
    :class:`RepeatedScore` carries its pair, so a re-judge that later rewrites the result's score does not split it.
    """

    dim: DimName = Field(min_length=1, description="The dimension asked.")
    scale: RubricScale = Field(description="The scale the first score was on, and the second judge was asked on.")
    first_score: int = Field(description="The score the result held on the dimension when the second judge was asked.")
    first_served_model: str | None = Field(
        description="The model that served the first score, as its response named it; None when it named none."
    )
    first_judge_config_id: str | None = Field(
        description=(
            "The versioned JudgeConfig that asked for the first score, or a ``builtin:`` id = the built-in prompt, by "
            "its wording; None = the result records no judge for it (a score made outside a judge phase)."
        ),
    )
    first_judge_temperature: JudgeTemperature | None = Field(
        default=None,
        description="The temperature the first score was sent at; None for a score made outside a judge phase.",
    )
    first_judge_sent_settings: ClientRequestSettings | None = Field(
        default=None,
        description=(
            "The request settings the first score's call was actually sent with, as the score recorded them "
            "(``RubricScore.judge_sent_settings``); None = unverified, or a score made outside a judge phase."
        ),
    )
    second: RubricScore | None = Field(
        default=None, description="The second judge's score, when it scored the dimension."
    )
    error: str | None = Field(default=None, description="Why the second judge's call failed, when it did.")
    cannot_tell: ModelProse | None = Field(
        default=None, description="The second judge's reason, when it answered it could not score the dimension."
    )

    @model_validator(mode="after")
    def _one_answer_on_the_scale(self) -> Self:
        """Refuse a pair with no second answer or two, a first score off its scale, or a second on another dim or scale.

        :raises ValueError: Not exactly one of ``second``, ``error`` and ``cannot_tell`` is set, ``first_score`` is
            off ``scale``, or ``second`` scores another dimension or scale.
        """
        answers = [name for name in ("second", "error", "cannot_tell") if getattr(self, name) is not None]
        if len(answers) != 1:
            raise ValueError(
                f"a second judge's score carries exactly one of second, error and cannot_tell; got {answers}"
            )
        low, high = SCALES[self.scale].scores
        if not low <= self.first_score <= high:
            raise ValueError(f"first_score {self.first_score} is off the {self.scale} scale [{low}, {high}]")
        if self.second is not None and (self.second.dim != self.dim or self.second.scale != self.scale):
            raise ValueError(
                f"the second judge scored {self.second.dim!r} on {self.second.scale!r}, not {self.dim!r} on {self.scale!r}"
            )
        return self


class SecondJudging(EvalDocumentModel, CoreShapeModel):
    """A second judge's scores of one result's stored evidence, recorded beside the scores the run's judge gave.

    A measurement of the JUDGE — how far a second judge agrees with the first (inter-judge agreement), or how far
    a changed judge moves the scores (drift) — never a change to the result: the scores every lens reads stay the
    ones the cell was judged with, and this entry is the only place the second judge's answers live.

    **Its spend is not here, and never on the result's ``cost_usd``.** Each call is priced before it is made and
    written to the out-of-run ledger under purpose ``second_judge``, stamped with the run — measurement cost on its
    own line.
    """

    judged_at: str = Field(default_factory=utc_now_iso)
    pass_id: str = Field(
        min_length=1,
        description="The operation that asked: every result one pass sampled carries the same id, and its own sample.",
    )
    judge: SecondJudge = Field(description="The second judge, as the operation named it.")
    sample_fraction: float = Field(
        gt=0.0, le=1.0, description="The share of the run's judgeable results the pass sampled."
    )
    sample_seed: int = Field(description="The seed the sample was drawn with, so it can be drawn again.")
    scores: list[SecondJudgeScore] = Field(
        min_length=1, description="One entry per dimension asked, in dimension order."
    )
    judge_config_ids: dict[DimName, str] = Field(
        default_factory=dict,
        description=(
            "dim -> the versioned JudgeConfig that asked the second judge, or a ``builtin:`` id = the built-in prompt, "
            "by its wording, for every dim the pass asked."
        ),
    )

    @field_validator("scores")
    @classmethod
    def _each_dim_once(cls, scores: list[SecondJudgeScore]) -> list[SecondJudgeScore]:
        """Refuse a pass asking one dimension twice of one result."""
        dims = [score.dim for score in scores]
        if repeated := sorted({dim for dim in dims if dims.count(dim) > 1}):
            raise ValueError(f"a second judge asks each dimension once; repeated: {repeated}")
        return scores


#: Why a completion stopped, in the engine's words. A host maps its provider's own finish reason
#: onto one of these before eval sees it: ``"end_turn"`` is a completion that finished, and every
#: other member (:data:`~threetears.evals.kernel.provider.INCOMPLETE_STOP_REASONS`) is one that was cut short —
#: ``"max_tokens"`` at the output cap (OpenAI's ``length``), ``"content_filter"`` by the provider's filter,
#: ``"truncated"`` when output exists and stopped early for a reason the provider did not name (no finish reason at
#: all, one this build does not know, or a pause such as Anthropic's ``pause_turn``), and ``"error"``
#: when the provider reported an error in place of a completion (OpenRouter's ``error`` finish
#: reason) or returned no choices at all. ``"truncated"`` and ``"error"`` are kept apart because they
#: send an operator different ways: one is output that stopped early, the other a call that failed.
#: Defined here rather than beside the completion port, which re-exports it, because a stored judge reply
#: that was cut off (:class:`JudgeCutShort`) records it.
StopReason = Literal["end_turn", "max_tokens", "content_filter", "truncated", "error"]


#: The stop reasons that say a judge reply ran out of room: the output cap (``max_tokens``), or output that stopped
#: early for a cause the provider did not name (``truncated``). A cut-off reply with either is excluded as
#: ``truncated`` (:func:`~threetears.evals.kernel.result_condition.trial_exclusion`); a filtered or errored one stays
#: a fault of the rig.
_OUT_OF_ROOM_STOP_REASONS: frozenset[StopReason] = frozenset({"max_tokens", "truncated"})


class JudgeCutShort(EvalDocumentModel, CoreShapeModel):
    """A judge reply the provider reported cut short, with the cap the call was sent: why a dim carries no score.

    The structured half of the dim's ``judge_error`` line, which stays as it was: the error text says it to a
    person, this says it to a reader that counts. The reply was not retried and its call not bought again, so the
    dim is unscored and the result excluded; recording the stop reason and the settings the call was sent with is
    what lets a report say the trial was lost to the judge's output cap (``truncated``) rather than to a fault of
    the rig, and name the cap.

    **Read only while it explains a missing score.** An entry is trusted for a dim that carries no score while the
    result's ``judge_error`` is set. An older build that re-judges the dim writes its score and clears or rewrites
    ``judge_error`` without knowing this field, so an entry beside a score, or beside no error, is stale and is
    ignored, never read as a cut-off.
    """

    stop_reason: StopReason = Field(
        description="Why the provider stopped the reply: one of the cut-short reasons, never `end_turn`."
    )
    sent_settings: ClientRequestSettings | None = Field(
        description=(
            "What the cut-off call was sent with, as its completion reported it (`sent_settings_of`): its "
            "`max_tokens` is the cap the reply ran into. None = the client did not say, which a report states as "
            "an unreported cap rather than reading the run's asked settings in its place."
        ),
    )
    output_tokens: int | None = Field(
        ge=0, description="Output tokens the reply spent, as the provider reported them; None = unreported."
    )
    reasoning_tokens: int | None = Field(
        ge=0,
        description="The reasoning share of `output_tokens`, as the provider reported it; None = unreported.",
    )

    @field_validator("stop_reason")
    @classmethod
    def _cut_short(cls, stop_reason: StopReason) -> StopReason:
        """Refuse ``end_turn``: a reply that finished was not cut short, and recording it as one would exclude it."""
        if stop_reason == "end_turn":
            raise ValueError("a judge reply that ended on its own terms (end_turn) was not cut short")
        return stop_reason

    @property
    def out_of_room(self) -> bool:
        """Whether the reply ran out of room (:data:`_OUT_OF_ROOM_STOP_REASONS`), not filtered or failed."""
        return self.stop_reason in _OUT_OF_ROOM_STOP_REASONS


class UnitScore(CoreShapeModel):
    """One unit of a cell, as a unit-scoped rubric dimension's judge left it (``EvalTemplate.unit_rubric``).

    Exactly one of three: the judge's score (``score``); its answer that the unit's evidence does not let it score
    the dimension (``cannot_tell``); or why no answer came back (``error``: the call failed, was cut off with its cell,
    or was not asked because the run's cost cap set the phase aside).
    """

    model_config = ConfigDict(frozen=True)

    unit: int = Field(ge=0, description="The unit's index in the cell's cut (``Segment.unit``).")
    score: RubricScore | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The judge's score of the unit: 1 (pass) or 0 (fail). None (left out) where it gave none.",
    )
    cannot_tell: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The judge's reason, where it answered the unit's evidence does not let it score the dimension.",
    )
    error: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Why no answer came back for the unit: the call failed, was cut off, or was never asked.",
    )

    @model_validator(mode="after")
    def _one_answer(self) -> Self:
        """Refuse a unit holding other than exactly one of a score, a can't-tell and an error.

        :raises ValueError: That.
        """
        held = [name for name in ("score", "cannot_tell", "error") if getattr(self, name) is not None]
        if len(held) != 1:
            raise ValueError(
                f"unit {self.unit} holds {held or 'nothing'}; a unit holds exactly one of a score, a can't-tell and an "
                "error"
            )
        return self


class UnitDimScores(CoreShapeModel):
    """What a unit-scoped rubric dimension's judge left on one cell: one :class:`UnitScore` per unit of its cut.

    Its readings are computed on read (:func:`~threetears.evals.kernel.unit_rubric.projected_unit_dim_readings`), never stored:
    the share of the units scored that pass, and their number. A cell whose cut holds no unit holds none here and
    carries no reading, never 0.
    """

    model_config = ConfigDict(frozen=True)

    segmentation: str = Field(
        min_length=1,
        description="The host's name for the cut the units are the units of (``ClaimEvidence.segmentation``): it sets "
        "the denominator, so two cuts are two definitions of the dimension's rate.",
    )
    judge_config_id: str = Field(
        min_length=1,
        description="What asked every unit: the dimension's judge config id with its reply format, or the built-in "
        "prompt's identity, as ``EvalResult.judge_config_ids`` names a rubric dimension's.",
    )
    units: tuple[UnitScore, ...] = Field(
        default=(),
        description="One entry per unit of the cut, in unit order (0..n-1). Empty: the cut holds no unit.",
    )

    @model_validator(mode="after")
    def _every_unit_once(self) -> Self:
        """Refuse units not numbered 0..n-1 in order.

        :raises ValueError: That.
        """
        if (held := [unit.unit for unit in self.units]) != list(range(len(held))):
            raise ValueError(f"a unit dimension's units are numbered 0..n-1 in order, once each; these are {held}")
        return self


#: The namespace every cell's result id is derived in (:func:`cell_result_id`). Fixed for good: moving it would give
#: a cell already stored a second id, and a run taken up again would store that cell twice.
CELL_RESULT_ID_NAMESPACE: Final[uuid.UUID] = uuid.UUID("778b48f2-51f2-4df1-b16d-421357a77583")


def cell_result_id(run_id: str, test_case_id: str, model: str, k_iteration: int) -> str:
    """The id of the result a run stores for one cell: the same for the same cell, whichever process writes it.

    Derived, never minted, so a cell has one row however many times it is written: a second process taking the run
    up writes the cell under the id the first one did, and the store's create-only write refuses a second row
    (:meth:`~threetears.evals.kernel.EvalStorage.save_eval_result`). A uuid5 in :data:`CELL_RESULT_ID_NAMESPACE`,
    over the four coordinates as one JSON array, so no two cells' coordinates can run together into one name.
    Readers order a run's results by when they were stored, never by id, so an id carries no order.

    :param run_id: The run.
    :param test_case_id: The cell's case.
    :param model: The cell's candidate model.
    :param k_iteration: Which repetition, from 1.
    :return: The id, as a uuid string.
    """
    name = json.dumps([run_id, test_case_id, model, k_iteration], separators=(",", ":"))
    return str(uuid.uuid5(CELL_RESULT_ID_NAMESPACE, name))


class EvalResult(CoreDocumentModel):
    """One test case x one model x one k-iteration.

    **This is the analysis-shaped record and it carries no debug payload.** The
    turn-by-turn ``trace`` and the OTel spans live in a sibling
    :class:`EvalTrace` document keyed by this result's id; :attr:`has_trace` says
    whether one was written. The split is not an optimization detail a reader can
    ignore — it is why a query over thousands of results is affordable.

    There is deliberately **no sometimes-loaded trace field here.** One populated
    on the detail path and empty elsewhere would make ``result.trace == []`` mean
    either "no trace" or "not loaded" — the absent-vs-empty ambiguity
    ``usage``, ``cost_roles``, ``covariates`` and ``termination`` each guard
    against. Absence of the field
    cannot be misread: hold an ``EvalResult`` and there is no trace, full stop.
    A host's detail surface composes the two when it shows one.
    """

    id: str = Field(default_factory=lambda: str(uuid.uuid7()))
    doc_type: Literal["eval_result"] = "eval_result"
    schema_version: CoreSchemaVersion = CORE_SCHEMA_VERSION
    scope_id: str = Field(min_length=1)

    # Lineage
    eval_run_id: str = Field(min_length=1)
    test_case_id: str = Field(min_length=1)
    model: str = Field(min_length=1)
    k_iteration: int = Field(ge=1)
    lease_epoch: int = Field(
        default=0,
        ge=0,
        description=(
            "The epoch of the run's lease this row was written under (``JobLease.epoch``): which holding of the run "
            "recorded the cell. A cell's row is replaced only by a writer holding the run at a higher epoch, so a "
            "holding the run has passed from never writes over a newer one's cell. 0 on a row written outside a "
            "leased run, and on one stored before the field existed."
        ),
    )
    superseded_spend_usd: float | None = Field(
        default=0.0,
        ge=0.0,
        description=(
            "What the attempts this row was written over spent: a cell cut short by a cancel is run again when its "
            "run is taken up, and its row is written over, so the spend of the attempt it held (its cost_usd, and "
            "its own superseded_spend_usd, for a cell cut short more than once) moves here. The run's cost cap counts "
            "it beside cost_usd, which stays the spend of the attempt this row records; no cost total reads it. None "
            "when some of that spend was never priced. 0 on a row written over nothing, and on one stored before the "
            "field existed."
        ),
    )
    metered_calls: int | None = Field(
        default=None,
        ge=0,
        description=(
            "The metered third-party calls of this cell that its run's metered-call ceiling counts: this attempt's, "
            "plus those of the attempts the row was written over, so a run taken up again counts every attempt's "
            "calls once, as its cost cap counts their spend. None when the run counted none (a cell run with no run "
            "ledger), and on a row stored before the field existed, which a run taken up again counts as none."
        ),
    )
    account_refused: bool = Field(
        default=False,
        description=(
            "Whether the provider account paying for the run refused a call of this cell (out of credit, or its key "
            "refused), which ends the run exhausted. The cell is excluded as an apparatus fault, and a run taken up "
            "again once the account is topped up runs it again, written over this row. False on a row stored before "
            "the field existed."
        ),
    )
    model_unserved: bool = Field(
        default=False,
        description=(
            "Whether the provider answered this cell's candidate call that it does not serve the model the call named "
            "(retired, or a model id it does not know). The trial is lost to the test setup, never judged, and its "
            "`infra_error` quotes the provider; cells that keep meeting it end the run exhausted, and a run taken up "
            "again once the model is served runs this cell again, written over this row. False on a row stored "
            "before the field existed."
        ),
    )
    written_over: WrittenOver | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "What this row was written over: a row of its cell that recorded no answer (cut while it ran, its call "
            "refused for the account, or its model not served), which a run taken up again runs again under the same "
            "row. `cut` where some attempt it replaces was cut while it ran, else `unanswered`. A cell cut and taken "
            "up again keeps no row of its cut, so this is how many cells ran again is still counted "
            "(`redrawn_cells`). None on a row written over nothing, and on one stored before the field existed."
        ),
    )
    judging_set_aside: bool = Field(
        default=False,
        description=(
            "Whether the run's cost cap set this cell's judging aside (the run's stop line says why), so the dims it had not asked were "
            "not asked: each names the cap in `judge_error`. The trial ran whole and is never scored low: its judged "
            "readings leave it out under the `cost_cap` exclusion cause, while its measures, checks and cost count as "
            "measured, and a re-judge, which reads the evidence the cell stored, takes it up and clears this. A run taken up again counts the cell done. False on a row "
            "stored before the field existed."
        ),
    )

    candidate_kind: str | None = Field(
        default=None,
        description=(
            "Which candidate kind produced this observation — stamped by the runner's single dispatch "
            "site from the name it read there, so it is the kind that actually ran rather than a "
            "reference to something that could later say otherwise. It is here rather than left to a "
            "template lookup because templates are store-mastered and editable: a reader following "
            "`test_case_id` to its template would get today's `candidate_kind`, so an operator "
            "re-pointing a template would silently rewrite the provenance of every cell already "
            "stored under it. Every cell carries one, including the ones excluded before their "
            "candidate was built — except a cell whose deadline struck before the dispatch read its "
            "kind, the one exit that cannot say, which carries None."
        ),
    )

    candidate_instance_id: str | None = Field(
        default=None,
        description=(
            "The host identity this candidate ran under (``CandidateOutput.candidate_instance_id``) — the key "
            "that joins this result to whatever the host persisted while the cell ran. None for a kind that mints "
            "no identity of its own, and for a cell that ended before its candidate was built."
        ),
    )
    subject_id: str | None = Field(default=None)

    # Whether the cell produced a trace, so a sibling ``EvalTrace`` document should back this
    # result — a fact about the record, not a loaded-ness flag, so it reads the same on every
    # path. Set by ``EvalStorage.save_eval_result``. A trace write that failed leaves this True
    # with no document behind it, which every reader reports as ``missing`` (a fault), rather
    # than False, which read as a cell that produced no trace and kept the failure in the log.
    #
    # The readers, and only one of them is display:
    #   * a host's result renderer — a ``full=false`` footer, advertising omitted detail
    #     without fetching a whole trace to decide whether to print one line.
    #   * a host's result surfaces — the guard that skips the trace read entirely.
    #   * :mod:`threetears.evals.run.reads` ``get_result_trace`` — the marker-vs-reality check that warns
    #     when a result claims a trace no document backs. This is the reader that shapes the
    #     API: that function takes the whole result rather than its ids precisely so the
    #     marker can be checked in one place.
    #
    # This inventory has been wrong twice. It first claimed exactly one caller — true when
    # written, left standing as the fetch guards were added. Correcting it to "three" then
    # amended the number without re-deriving it, and missed the service.py reader in the very
    # commit that fixed a different miscounted inventory. The list is enumerated now rather
    # than counted, because a bare number is what kept going stale.
    has_trace: bool = Field(default=False)

    # What the world was asserted to hold before the candidate's first turn, one entry per
    # declared precondition. **Written only when the assertion FAILED** — a cell that ran carries
    # an empty list, because recording every satisfied presumption on every result would put the
    # template's own text on millions of rows to say nothing happened. Non-empty therefore means
    # this cell was excluded before any turn, and reads beside ``termination
    # == "precondition_failed"``; the entries that DID hold are carried alongside the ones that
    # did not, since an exclusion is read by asking what was presumed and which part of it the
    # world failed.
    precondition_outcomes: list[PreconditionOutcome] = Field(default_factory=list)

    # Outcomes
    goal_state_outcomes: list[GoalStateOutcome] = Field(default_factory=list)
    rubric_scores: list[RubricScore] = Field(default_factory=list)
    judge_reasoning: ModelProse = Field(default="")
    judge_model: str | None = Field(
        default=None,
        description=(
            "The run-level judge pin in force for this result — resolved at launch, so it is present "
            "whether the launch named it or inherited the role default. It is the model a scored "
            "dimension falls back to, NOT necessarily the model that scored any given one: a versioned "
            "JudgeConfig can pin its own, and which config scored which dim is on ``judge_config_ids``. "
            "It is also the model REQUESTED, so a provider-side floating alias here names no fixed "
            "model; the model the provider said answered is on each score's ``served_model``, which is "
            "what apparatus comparison reads. None = the result's run pinned no judge."
        ),
    )

    # Dual-score axes. Every non-factory-failure result carries both,
    # scored by purpose-built single-dim judges: ``transcript_score`` grades the
    # candidate's reasoning + tool-param choices *given the context it had*
    # (stable when externals drift); ``outcome_score`` grades whether the final
    # state / response satisfied the intent (drifts when externals drift). The
    # divergence between them decomposes regression source. ``None`` when
    # judging was skipped (factory failure / no judge service / empty trace).
    transcript_score: RubricScore | None = Field(default=None)
    outcome_score: RubricScore | None = Field(default=None)

    # Which judge prompt asked each axis/dim — keyed by rubric_dim_id (the reserved
    # axis ids or a template dim name). The value is the versioned JudgeConfig's id with a
    # fingerprint of the reply-format suffix the engine appended to its prompt,
    # ``<config id>@<sha12>`` (``configured_judge_config_id``; ``judge_config_of`` reads the
    # id back), or, for a dim no config scored, the built-in prompt's identity:
    # ``builtin:<sha12>``, a fingerprint of the engine's wording (``builtin_judge_config_id``).
    # A change to either wording is a new judge to everything that keys a judge by this map. A map
    # (not a scalar ``judge_config_id``) because per-dim configs make a single id
    # insufficient for honest score bisection.
    #
    # Every dim the judge phase asked has a key, whether its call scored, failed, raised or
    # was cut off with the cell, and every key is one of those two shapes (a bare config id
    # names a config, not the prompt that was sent, and is refused).
    #
    # Same name as ``EvalRun.judge_config_ids`` and NOT the same fact. This is what
    # OBSERVABLY asked this result; the run's is the config set it committed to at
    # launch, which names configs only — a built-in dim has no key there — and a dim
    # that was never judged (a cell that died before its judge phase) leaves no key here
    # while the run still declares the config it had pinned for it.
    judge_config_ids: Annotated[dict[DimName, str], AfterValidator(_recorded_judge_identities)] = Field(
        default_factory=dict
    )

    # Re-judges of this result's failed judge dimensions, oldest first — see
    # :class:`JudgeRescore`. Empty for a result scored in one pass.
    judge_rescores: list[JudgeRescore] = Field(default_factory=list)

    # Re-reads of this result's host measures under another definition, oldest first: see
    # :class:`MeasureReread`. Empty, and left out of the document, for a result whose measures are as its cell wrote them.
    measure_rereads: list[MeasureReread] = Field(default_factory=list, exclude_if=lambda value: not value)

    # Repeats of this result's judge scores, oldest first — see :class:`JudgeRepeat`. A measurement
    # of the judge, never a change to the scores above. Empty for a result nobody repeated.
    judge_repeats: list[JudgeRepeat] = Field(default_factory=list)

    # A second judge's scores of this result's evidence, oldest first — see :class:`SecondJudging`. A measurement of
    # the judge, never a change to the scores above. Empty for a result no second judge was asked about.
    judge_seconds: list[SecondJudging] = Field(default_factory=list)

    # Cost. The blended spend over ``cost_roles``, derived from ``usage`` by
    # :func:`threetears.evals.kernel.usage_capture.blended_cost` at every exit of a cell.
    # **None means UNPRICED, never free**: a model call in those roles whose client reported no
    # price makes the total unknown, and a sum of the priced rows alone would be read as the
    # whole. The rows say which role went unpriced. Every aggregate leaves an unpriced result out
    # of its dollars and counts it beside them; the cost cap stops a capped run on the first one.
    # Required, with no default: a default of 0.0 would read an unpriced cell as a free one.
    cost_usd: float | None = Field(ge=0.0)

    # Which roles' spend the blended ``cost_usd`` above was summed over — the marker
    # that makes that number placeable.
    #
    # The composition is not fixed: ``external`` joins CONDITIONALLY, per run — metered calls
    # become dollars only for a run whose operator declared the account's credit rate, so two
    # results written the same minute can carry different compositions. A cost comparison
    # across two compositions is comparing two different quantities, and without this field
    # nothing on the record says which one a result carries.
    #
    # **This states the CONVENTION the run applied, not the roles that happened to
    # spend.** A cell whose judge never ran still names ``judge`` here: the claim is
    # about what the total would have counted, which is what makes two results
    # comparable. Deriving it from the observed rows instead would make every cheap cell
    # look like its own epoch.
    #
    # Required: every exit of a cell writes it
    # (:func:`threetears.evals.kernel.usage_capture.blended_cost_roles`).
    cost_roles: list[StoredUsageRole]

    # Per-role usage & cost. Required: every exit of a cell sets a list,
    # ``[]`` when capture ran and attributed no roles (e.g. a candidate-factory failure before
    # any candidate turn). ``cost_usd`` above is derived FROM these rows, over the roles
    # ``cost_roles`` names, so the two cannot disagree; spend that reaches no row reaches no
    # total. Background work's spend arrives here folded from its ``AsyncDelivery`` entries. The
    # external role carries dollars only on a run that resolved a credit rate for it.
    # Production-replicating vs program cost is derived from role membership, never stored.
    usage: list[RoleUsage]

    metered_calls_refused: int | None = Field(
        default=None,
        description=(
            "How many metered third-party calls this cell asked for and dispatch refused. Only a host that "
            "declared no metered tools (max_metered_calls_origin none_declared) refuses a call, as a check on "
            "that declaration; the run's per-run ceiling never refuses a call inside a cell (it stops new cells "
            "from starting, so a cell is measured whole or never begun). A non-zero value means the candidate "
            "asked to search, or to generate, and was told no because the host's declaration is wrong, so a score "
            "here was measured on a world it could not fully reach. Zero says nothing was refused in this cell; "
            "None says nothing counted: a cell run with no "
            "run ledger, or one that ended before its dispatch read the ledger back. The refusals are "
            "NOT errors and are deliberately not in error_details: the same reasoning that gave a cancel and a "
            "budget stop their own channels on EvalRun."
        ),
    )

    # Latency — wall-clock decomposition from harvested OTel spans.
    # ``None`` when no spans were harvested (factory failure / empty trace).
    # Persisted as null by ``to_dict()`` like the other optional fields here.
    latency: LatencyMetrics | None = Field(default=None)

    async_deliveries: list[AsyncDelivery] | None = Field(
        default=None,
        description=(
            "One entry per piece of background work the candidate started, as its kind reported it "
            "(:class:`AsyncDelivery`). ``[]`` means the kind watched and no work was started — a cell excluded "
            "before its first turn records ``[]`` too, like its other capture fields; None means nothing "
            "watched, which is a kind that starts no background work. The two are different facts, so a "
            "consumer tests ``is None``."
        ),
    )
    kind_payload: VerbatimJsonObject | None = Field(
        default=None,
        description=(
            "What this cell's candidate kind reported that only the kind can name, stored verbatim and read by "
            "nothing in the engine (``CandidateOutput.kind_payload``). The host that owns the kind is the one "
            "reader. None for a kind that reports none."
        ),
    )
    world_events: list[WorldEvent] | None = Field(
        default=None,
        description=(
            "What moved this cell's world after it was seeded, in order: each triggered dimension that fired "
            "(by the rig through the host's fire handle, or in the world and recorded by the kind) and each "
            "ambient perturbation the template's seed scheduled (:class:`WorldEvent`). Recorded by the cell's "
            "world session, which the runner owns, so a cell cut off at its deadline keeps what fired before "
            "it. ``[]`` means the cell's kind opened the world and nothing moved it; None means no world was "
            "opened — a host that declares none, or a kind that never seeded through its session. "
            "``fired(...)`` reads it, and a re-check re-grades a fired check from it."
        ),
    )

    # Measurement-condition covariates — the conditions this
    # observation was made UNDER, so pooled latency is stratifiable instead of
    # unexplainable variance. Required: every exit derives it; ``{}`` means nothing was
    # measurable. Within the dict, a covariate nothing measured has NO KEY —
    # never a fabricated 0 — the same missing-is-not-zero rule ``RoleUsage``
    # holds with None. Keys are open by design (marginals iterate them);
    # see :mod:`threetears.evals.kernel.covariates` for what each one means and how it is
    # derived.
    covariates: dict[str, str | float]

    # Per-phase wall-clock inside this cell, in milliseconds and
    # keyed ``<tool>_<phase>_ms``. Latency attribution finer-grained than every
    # component of ``latency``: "model X synthesizes N% slower than Y" is a phase
    # question, and the phase spans do not exist to harvest — an async tool's
    # inner agent runs on a detached trace root deliberately outside the eval
    # latency buckets, so the timings ride out on the delivery instead. Required,
    # like ``covariates``: {} = nothing reported, absent key = that phase was never measured.
    phase_timings: dict[str, float]

    # Measures the HOST declared and this observation took. Before this field, a host
    # declared measures on `HostProfile.measures` and nothing could ever observe one: the
    # registry validated a catalogue, answered `is_observable` and gated bars over a vocabulary
    # no result had a slot for, so a second host's memo could only ever be about the shared
    # core, spend and wall-clock. `EvalRun.host_payload` is the same idea on the lever side.
    #
    # An open map rather than a sub-model because a host catalogue IS open: a host declares
    # whatever it measures and carries it without a schema change here. Resolution is NOT open,
    # though — `describe_measure` consults the host's measure registry, so a name the host never
    # declared stays undescribed and reports as a lost measurement rather than pooling
    # silently under a descriptor nobody wrote.
    #
    # Required, like its two neighbours: {} = the host reported nothing, absent key = that
    # measure was not taken for this observation.
    #
    # A value is typed by its descriptor's data type: a number for a numeric measure, a bool for
    # a boolean one, a string for a categorical or text one, never coerced. The runner refuses a
    # value whose type contradicts its descriptor before the result is written; one already stored
    # is dropped by the bundle and named, with its reason, among the unreported observations.
    host_measures: dict[str, bool | float | str]

    # **There is no ``graph_version_hash`` here, and no subject-side ``system_graph_version_hash``
    # either.** A host's prompt graph can be an authoring and visualisation surface that renders no
    # turn's prompt, so there is no graph version for a result to carry, and the only value
    # available to stamp would mirror the DEFAULT prompt rather than the resolved one a candidate
    # ran under — fabricating an apparatus condition instead of recording one. Nor is it declared
    # and left blank: a blank apparatus condition hedges every analysis on a condition no campaign
    # could confirm by running. What an eval result IS produced under is its resolved prompt TEXT, which the
    # variant predicate already hashes. Wiring a real graph producer means first making prompt
    # graphs the production assembler, and that is a product decision rather than a field.

    # Contestant identity, stamped at result construction. Per-RESULT so a result read alone
    # carries its own coordinate, and so two runs' results pool on the key rather than on the
    # documents they came from.
    variant_key: str = Field(
        min_length=1,
        description=(
            "Digest of the resolved contestant stack — everything that would ship if this cell wins. "
            "Computed over RESOLVED config, so an override restating the system default is the same variant. "
            "Stamped on every cell: the engine resolves every run's candidate model and kind into the map it "
            "digests, so there is no unkeyed result."
        ),
    )
    identity_version: int = Field(
        ge=1,
        description=(
            "Which key-derivation predicate produced variant_key. Stored beside the key so a predicate "
            "change leaves old keys queryably distinct rather than silently regrouped."
        ),
    )

    # How the cell's execution ended — see :data:`CellTermination` for the arms and for
    # why this is stored rather than derived. Required: the runner writes it at every exit it
    # can return from. Read through
    # :func:`~threetears.evals.kernel.result_condition.resolve_result_condition`, which is the one
    # place a surface asks what condition a result is in — this field is the answer to a
    # third of that question, not a field for a surface to branch on directly.
    termination: CellTermination

    stop_cause: ConversationStopCause | None = Field(
        default=None,
        description=(
            "Why this trial's conversation stopped taking turns: the turn budget spent, the simulated "
            "user declaring itself done in its structured reply, a witnessed session's real participants "
            "ending it, or a rig "
            "fault (simulator, apparatus, candidate) — see ConversationStopCause. Present on every "
            "conversation trial whose turn loop ran. None when there was no conversation to stop: a "
            "candidate kind that does not converse (a classifier, a document generator), a cell "
            "excluded before its first turn, or a cell cancelled on its deadline, whose termination "
            "says so. Distinct from termination, which is how the cell ended as work."
        ),
    )

    turns_delivered: int | None = Field(
        default=None,
        ge=0,
        description=(
            "How many turns the candidate delivered in this cell before it ended — counted, not inferred: what the "
            "kind reported (CandidateTelemetry.turns_delivered), else the candidate turn records its trace stamps. "
            "What tells a model failure on the sixth turn of a conversation, after five delivered turns' time and "
            "spend, from a call refused straight away: the first took turns, and its cost and latency are the "
            "arm's (`delivered_a_turn`). None when nothing counted them: a kind that reports no count and stamps "
            "no turn records, or a cell cut off before its kind reported anything. A reader treats None as unknown — never as 0 — and falls back to the cause alone."
        ),
    )

    # Errors. ``runner_error`` is the combined human-display string (every
    # error_detail joined). Scoring does NOT read it — it reads the
    # categorized fields below, so an infra hiccup is classified structurally,
    # not by re-parsing this string (fragile-parse rule).
    runner_error: str | None = Field(default=None)
    judge_error: str | None = Field(default=None)
    judge_cannot_tell: dict[DimName, ModelProse] = Field(
        default_factory=dict,
        description=(
            "dim -> the judge's reason, for each dim the judge answered it could not score because "
            "the evidence does not decide it. Such a dim carries no score and is not a judge error: "
            "the result stays in every other dim's measure and is excluded from the measures that "
            "need every dim — pass^k and the composite (result_condition.judged_on_every_dim). Empty when "
            "the judge scored or failed on every dim it was asked."
        ),
    )
    judge_cannot_tell_boundary: list[DimName] = Field(
        default_factory=list,
        description=(
            "The dims in judge_cannot_tell that are boundary (guardrail) dims, stamped from each dim's "
            "definition when it was judged, as a score's axis is. A boundary dim is in neither pass^k nor the "
            "composite, so a can't-tell on one leaves the trial in both; it is out of that guardrail's own "
            "reading only. Empty when no can't-tell is on a boundary dim; a can't-tell not named here is a "
            "capability dim's."
        ),
    )
    judge_cut_short: dict[DimName, JudgeCutShort] = Field(
        default_factory=dict,
        description=(
            "dim -> the cut-off reply, for each dim whose judge reply the provider reported cut short (core v15.1): "
            "its stop reason, the settings the call was sent with (the cap it ran into) and its token counts. Each "
            "such dim is also named on judge_error, in words. Read only for a dim that carries no score while "
            "judge_error is set (JudgeCutShort's read rule): an older build's re-judge leaves a stale entry behind. "
            "Empty when no judge reply was cut short."
        ),
    )
    # Claim grading (#1287): the counts each criterion's grade gives this cell, and the criteria it lost. A loss is
    # never a judge error: the cell keeps its pass, its rubric scores and every other reading, and leaves only that
    # criterion's. Each is left out of the document while empty, so a result no criterion graded is stored as before.
    claim_tallies: dict[DimName, ClaimTally] = Field(
        default_factory=dict,
        exclude_if=lambda tallies: not tallies,
        description=(
            "criterion -> this cell's counts under it, derived from its grade on the trace: what every claim reading is "
            "computed from. Empty when no claim criterion graded the cell."
        ),
    )
    claim_failures: dict[DimName, StoredClaimLoss] = Field(
        default_factory=dict,
        exclude_if=lambda failures: not failures,
        description=(
            "criterion -> why the cell lost its readings (CLAIM_LOSSES): the criterion has no tally here, and every "
            "other reading keeps the cell. Never a judge_error. Empty when no criterion was lost."
        ),
    )
    claim_failure_steps: dict[DimName, StoredClaimFailureStep] = Field(
        default_factory=dict,
        exclude_if=lambda steps: not steps,
        description=(
            "criterion -> the claim step that raised its loss (CLAIM_FAILURE_STEPS: `extract` or `truth`), for each "
            "criterion in claim_failures whose loss a claim step raised. A loss no step raised (the cost cap, a hold, "
            "the deadline, the trace's cap or write, a provider's or a port's failure) has none, and neither has a "
            "loss stored before the field, which is never back-filled. Empty (left out) when none."
        ),
    )
    claim_fingerprints: dict[DimName, str] = Field(
        default_factory=dict,
        exclude_if=lambda fingerprints: not fingerprints,
        description=(
            "criterion -> the fingerprint of the definition the cell was graded under, for every criterion its claims "
            "phase was due, tallied or lost: what a re-judge of a lost criterion must still grade under, as a dim's "
            "judge_config_ids names the prompt a re-judge must ask it with. A tallied criterion's equals its tally's. "
            "Empty when no criterion was due."
        ),
    )
    claim_cut: ClaimCut | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "PROVISIONAL. The cut this cell's claim tallies are counted under, recorded whenever its claims phase had "
            "claim evidence, graded or lost: part of the definitions every claim reading is read under, so runs "
            "counted under two cuts never pool. None (left out): no claims phase had evidence, or a result stored "
            "before the cut was recorded, whose tallies pool with nothing until a re-measure records it from the trace."
        ),
    )
    # Unit-scoped rubric dimensions (#1552): what each one's judge left on each unit of the cell's cut. Left out of the
    # document while empty, so a result no unit dimension judged is stored as before.
    unit_scores: dict[DimName, UnitDimScores] = Field(
        default_factory=dict,
        exclude_if=lambda scores: not scores,
        description=(
            "unit dimension (EvalTemplate.unit_rubric) -> what its judge left on each unit of the cell's cut, one "
            "judge call per unit: what the dimension's rate over units is computed from. A unit's failure is that "
            "unit's, never a judge_error. Empty when no unit dimension judged the cell."
        ),
    )
    claim_rescores: list[ClaimRescore] = Field(
        default_factory=list,
        exclude_if=lambda rescores: not rescores,
        description="Every re-judge of the cell's claim criteria, in order (ClaimRescore). Empty when none.",
    )
    claim_regrades: list[ClaimRegrade] = Field(
        default_factory=list,
        exclude_if=lambda regrades: not regrades,
        description="Every re-grade of the cell's claim criteria under a later definition than it was graded under, in "
        "order (ClaimRegrade), each keeping the fingerprint, tally and loss it replaced (the grade stays on the trace, "
        "EvalTrace.claim_grades_replaced): never read as current, never "
        "pooled. Empty (left out) when none.",
    )

    # Error taxonomy. A result's error is one of two kinds,
    # and scoring treats them oppositely (an infra failure
    # must never score as candidate quality):
    #   * ``candidate_error`` — a model the candidate's configuration runs failed its
    #     call (a 400, a timeout, …): its OWN turn model, or the model its configuration
    #     sets for background work, whose failure the delivery flags — or a per-cell
    #     timeout charged to the candidate (``runner._DEADLINE_CHARGE``). A refusal of the
    #     calling account (auth, payment) is not this — it is the rig's. A broken
    #     candidate must FAIL, not vanish — it lowers pass^k / composite.
    #   * ``infra_error`` — a harness/infra failure (candidate factory, simulator,
    #     an async-delivery error that is not the background model's own, the drain's
    #     timeout/cap, a per-cell timeout charged to the rig). It EXCLUDES the
    #     result from the pass^k denominator and the composite mean — excluded ≠
    #     pass (no inflation), excluded ≠ fail (no flooring). ``judge_error`` is
    #     always infra and is treated identically at scoring time.
    # Both are additive (default None); a result may carry both, and candidate
    # takes precedence in scoring (a broken candidate fails even if infra also
    # hiccuped). Scoring reads ONLY these two fields plus ``judge_error`` — it
    # does not fall back to ``runner_error``: the runner writes all three from one ledger,
    # so a categorized field is never missing beside a set ``runner_error``.
    candidate_error: str | None = Field(default=None)
    candidate_code_raised: bool | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="True where `candidate_error` is the candidate's own code raising a programming error (a "
        "KeyError, a TypeError) while handling the reply, not a call to a model it runs failing: the trial fails all "
        "the same, and a report names that code as the cause and its handling of the reply as what to check. Null "
        "(left out) otherwise, so a result stored before it existed reads as it did.",
    )
    infra_error: str | None = Field(default=None)

    scored_at: str = Field(default_factory=utc_now_iso)

    @field_validator("doc_type")
    @classmethod
    def check_doc_type(cls, v: str) -> str:
        """Reject documents loaded into the wrong model class."""
        if v != "eval_result":
            raise ValueError(f"doc_type must be 'eval_result', got '{v}'")
        return v

    @model_validator(mode="after")
    def _a_criterion_tallied_or_lost(self) -> Self:
        """Refuse a criterion both tallied and lost: a lost criterion's counts rest on no stored grade.

        :raises ValueError: A criterion is in both ``claim_tallies`` and ``claim_failures``; a step names a criterion
            the cell did not lose; a fingerprint names a criterion neither tallied nor lost; or a tallied criterion's
            fingerprint is not its tally's.
        """
        if both := sorted(set(self.claim_tallies) & set(self.claim_failures)):
            raise ValueError(
                f"claim criteria {', '.join(map(repr, both))} are both tallied and lost; a loss has no tally"
            )
        if unlost := sorted(set(self.claim_failure_steps) - set(self.claim_failures)):
            raise ValueError(
                f"claim criteria {', '.join(map(repr, unlost))} name the step that lost them, and the cell did not lose "
                "them (claim_failures)"
            )
        if stray := sorted(set(self.claim_fingerprints) - {*self.claim_tallies, *self.claim_failures}):
            raise ValueError(
                f"claim criteria {', '.join(map(repr, stray))} carry a fingerprint, and the cell neither tallied nor "
                "lost them"
            )
        if moved := sorted(
            name
            for name, tally in self.claim_tallies.items()
            if self.claim_fingerprints.get(name, tally.criterion_fingerprint) != tally.criterion_fingerprint
        ):
            raise ValueError(
                f"claim criteria {', '.join(map(repr, moved))} are tallied under another fingerprint than the cell "
                "recorded for them"
            )
        return self

    @model_validator(mode="after")
    def _unit_scores_are_their_dimensions(self) -> Self:
        """Refuse a unit's score given on another dimension than the one it is stored under.

        :raises ValueError: That, naming both.
        """
        for dim, scores in self.unit_scores.items():
            if stray := sorted({unit.score.dim for unit in scores.units if unit.score is not None} - {dim}):
                raise ValueError(f"unit dimension {dim!r} holds scores given on {', '.join(map(repr, stray))}")
        return self

    def judge_score(self, dim: str) -> RubricScore | None:
        """The judge's score for one dimension, wherever this result carries it.

        A template dimension lives in ``rubric_scores``; the two dual-score axes live in
        ``transcript_score`` / ``outcome_score`` under their reserved ids. One lookup, so a rating's
        write and every agreement read find the same score.

        :param dim: The dimension, as its score spells it.
        :return: The score, or ``None`` when this result carries none on that dimension.
        """
        return next((score for score in self.judge_scores() if score.dim == dim), None)

    def judge_scores(self) -> list[RubricScore]:
        """Every score the judge gave this result: the template's dimensions, then the two reserved axes when scored.

        The assembly :meth:`judge_score` looks a dimension up in and the result actions list, so a reserved
        axis is never on one of those surfaces and missing from another.

        :return: The scores as the judge gave them, in that order; empty for a result no judge scored.
        """
        return [
            score for score in (*self.rubric_scores, self.transcript_score, self.outcome_score) if score is not None
        ]


# =============================================================================
# EvalCassette — one recorded answer in a capture run's corpus
# =============================================================================


#: Which interception point a cassette was recorded at. See :class:`EvalCassette`
#: for what each seam implies about ``response``'s shape.
CassetteSeam = Literal["action", "delivery"]

#: How a recorded piece of background work ended when its capture cell did.
CassetteDeliveryOutcome = Literal["delivered", "failed", "undelivered"]


@dataclass(frozen=True)
class CassetteKey:
    """Everything that names one recorded answer — and the one place its document id is composed.

    A recording is the answer to one ask: in this corpus, for this template and case, this tool and
    action asked with these parameters, for the ``occurrence``-th time in the cell (0-based). The
    occurrence is what keeps two identical asks apart — a session that rolls ``1d20`` twice records
    two answers, not one overwritten by the other — and it is counted per cell in the order the
    candidate ASKED, so a replay pairs each ask with its own recording whatever order the work
    finished in.

    :ivar corpus_id: The capture run that recorded it. A corpus is one run's, so two runs capturing at
        once never write into each other's.
    :ivar template_id: The template the capture ran.
    :ivar test_case_id: The case the recording belongs to.
    :ivar tool: The tool asked.
    :ivar action: The action asked, or the engine's delivery action for background work.
    :ivar params_hash: The digest of the parameters (an action) or the request (background work).
    :ivar occurrence: Which time, in the cell, this exact ask was made — 0 for the first.
    """

    corpus_id: str
    template_id: str
    test_case_id: str
    tool: str
    action: str
    params_hash: str
    occurrence: int

    @property
    def doc_id(self) -> str:
        """The deterministic document id: re-recording the same ask in the same corpus replaces it."""
        return (
            f"cassette:{self.corpus_id}:{self.template_id}:{self.test_case_id}:"
            f"{self.tool}:{self.action}:{self.params_hash}:{self.occurrence}"
        )


class EvalCassette(EvalDocumentModel):
    """One recorded answer — an action's result, or how a piece of background work ended.

    Cassettes are written by a run with ``cassette_mode='capture'`` while its tools run live, into
    that run's own corpus (``corpus_id`` is the capture run's id). A later ``'replay'`` run names
    the corpus it replays (``EvalRun.cassette_corpus_id``) and is served from it instead of running
    the tools, so a regression lane for a new prompt, model or judge costs no third-party quota.

    Keyed by :class:`CassetteKey` — corpus, template, case, tool, action, parameter digest and
    occurrence — whose fields are denormalized onto the row so an inspection can filter without
    parsing the id.

    ``seam`` says what ``response`` holds:

    * ``seam='action'`` — recorded at a synchronous tool's ``act()``. ``response`` is its result as
      the tool's declared type dumps it.
    * ``seam='delivery'`` — a piece of background work an asynchronous tool started, keyed by the
      request that started it. ``outcome`` says how it ended in the capture: ``response`` is the
      delivered payload for ``'delivered'``, ``error`` says why for ``'failed'``, and both are absent
      for ``'undelivered'`` — the capture's cell ended with it still in flight.
    """

    id: str = Field(min_length=1)
    doc_type: Literal["eval_cassette"] = "eval_cassette"
    #: Its own version space (:data:`~threetears.evals.schema.versioning.CASSETTE_SCHEMA_VERSION`), never the
    #: analyses': re-capturing a corpus spends the third-party quota a cassette exists to spare.
    schema_version: CassetteSchemaVersion = CASSETTE_SCHEMA_VERSION
    scope_id: str = Field(min_length=1)

    corpus_id: str = Field(min_length=1)
    template_id: str = Field(min_length=1)
    test_case_id: str = Field(min_length=1)
    tool: str = Field(min_length=1)
    action: str = Field(min_length=1)
    params_hash: str = Field(min_length=1)
    occurrence: int = Field(ge=0)

    seam: CassetteSeam
    #: Delivery seam only — how the recorded work ended.
    outcome: CassetteDeliveryOutcome | None = None
    #: The recorded answer: an action's result, or a delivered payload. ``None`` exactly for a
    #: delivery that delivered nothing.
    response: dict[str, Any] | None = None
    #: Delivery seam only — why the recorded work failed.
    error: str | None = None

    #: The model the capture run's candidate ran on — provenance; the corpus is what binds.
    captured_model: str = Field(min_length=1)
    captured_at: str = Field(default_factory=utc_now_iso)

    @field_validator("doc_type")
    @classmethod
    def check_doc_type(cls, v: str) -> str:
        """Reject documents loaded into the wrong model class."""
        if v != "eval_cassette":
            raise ValueError(f"doc_type must be 'eval_cassette', got '{v}'")
        return v

    @model_validator(mode="after")
    def check_one_story(self) -> EvalCassette:
        """Refuse a recording whose fields tell two stories, or whose id is not its key's.

        :raises ValueError: The id is not the one its key composes; an action recording without a
            response or with a delivery's fields; a delivery recording without an outcome; or a
            delivery whose response or error disagrees with its outcome.
        """
        if self.id != self.key.doc_id:
            raise ValueError(f"cassette id {self.id!r} is not its key's ({self.key.doc_id!r})")
        if self.seam == "action":
            if self.response is None:
                raise ValueError("an action-seam cassette records the action's result in response")
            if self.outcome is not None or self.error is not None:
                raise ValueError("an action-seam cassette carries no delivery outcome or error")
            return self
        if self.outcome is None:
            raise ValueError("a delivery-seam cassette records how the work ended in outcome")
        if (self.response is not None) != (self.outcome == "delivered"):
            raise ValueError("a delivery-seam cassette carries a response exactly when its outcome is 'delivered'")
        if (self.error is not None) != (self.outcome == "failed"):
            raise ValueError("a delivery-seam cassette carries an error exactly when its outcome is 'failed'")
        return self

    @property
    def key(self) -> CassetteKey:
        """The key this recording answers."""
        return CassetteKey(
            corpus_id=self.corpus_id,
            template_id=self.template_id,
            test_case_id=self.test_case_id,
            tool=self.tool,
            action=self.action,
            params_hash=self.params_hash,
            occurrence=self.occurrence,
        )

    @classmethod
    def build(
        cls,
        key: CassetteKey,
        *,
        scope_id: str,
        seam: CassetteSeam,
        captured_model: str,
        response: dict[str, Any] | None = None,
        outcome: CassetteDeliveryOutcome | None = None,
        error: str | None = None,
    ) -> EvalCassette:
        """Construct a cassette with its key's document id.

        :param key: The ask this recording answers.
        :param scope_id: The scope the corpus lives in.
        :param seam: Which seam recorded it.
        :param captured_model: The capture run's candidate model.
        :param response: The action's result, or the delivered payload.
        :param outcome: How the background work ended (delivery seam only).
        :param error: Why it failed (delivery seam only).
        :return: The unsaved cassette.
        """
        return cls(
            id=key.doc_id,
            scope_id=scope_id,
            corpus_id=key.corpus_id,
            template_id=key.template_id,
            test_case_id=key.test_case_id,
            tool=key.tool,
            action=key.action,
            params_hash=key.params_hash,
            occurrence=key.occurrence,
            seam=seam,
            outcome=outcome,
            response=response,
            error=error,
            captured_model=captured_model,
        )


__all__ = [
    "EVAL_DOC_TYPES",
    "REPLICATE",
    "comparable_settings",
    "first_setup_settings",
    "refused_replicate",
    "replicate_of",
    "KnownModelRoleOrigin",
    "KnownRoleModelOrigin",
    "KnownCostCapOrigin",
    "KnownMeteredCallOrigin",
    "KnownCellTimeoutOrigin",
    "KnownFailedBecause",
    "FailedBecause",
    "FAILED_BECAUSE",
    "StoredFailedBecause",
    "KnownExhaustedBecause",
    "KnownReasoningEffort",
    "KnownUsageRole",
    "KnownSimulatorPurpose",
    "MODEL_ROLE_ORIGINS",
    "ROLE_MODEL_ORIGINS",
    "COST_CAP_ORIGINS",
    "METERED_CALL_ORIGINS",
    "CELL_TIMEOUT_ORIGINS",
    "REASONING_EFFORTS",
    "USAGE_ROLES",
    "SIMULATOR_PURPOSES",
    "StoredModelRoleOrigin",
    "StoredRoleModelOrigin",
    "StoredCostCapOrigin",
    "StoredMeteredCallOrigin",
    "StoredCellTimeoutOrigin",
    "StoredReasoningEffort",
    "StoredUsageRole",
    "StoredSimulatorPurpose",
    "WorldPlacement",
    "stored_variation",
    "CHECK_REFUSED_UNDER_CURRENT_GRAMMAR",
    "GOAL_CHECK_PROOF_RULES",
    "goal_check_proofs_as_read",
    "refused_goal_checks",
    "stale_goal_check_proofs",
    "ApparatusSettingValue",
    "MeteredCallOrigin",
    "CellTimeoutOrigin",
    "WORLD_SPEAKER",
    "WorldRound",
    "CaseSet",
    "BudgetStop",
    "BudgetStopCurrency",
    "HoldRefusal",
    "HoldRefusalCause",
    "HoldRefusalPhase",
    "CaseSetRef",
    "case_set_doc_id",
    "CANDIDATE_SPEAKER",
    "DEFAULT_JUDGE_TEMPERATURE",
    "CassetteSchemaVersion",
    "CoreSchemaVersion",
    "DurableSchemaVersion",
    "RATING_WRITTEN_BEFORE_CONTENT",
    "RatedOutput",
    "MODEL_DEFAULT_TEMPERATURE",
    "JudgeTemperature",
    "NON_TERMINAL_RUN_STATUSES",
    "OUTCOME_DIM_ID",
    "ROUND_DONE",
    "RaterKind",
    "LabelledBy",
    "ConfirmedDraft",
    "ReasoningEffort",
    "TERMINAL_RUN_STATUSES",
    "TRANSCRIPT_DIM_ID",
    "ActorPolicy",
    "ApparatusProvenance",
    "AsyncDelivery",
    "AsyncDeliveryStatus",
    "AsyncExternalSpend",
    "CalibrationRating",
    "UnitRating",
    "CassetteDeliveryOutcome",
    "CassetteKey",
    "CassetteSeam",
    "CatalogRubricDim",
    "CellTermination",
    "WrittenOver",
    "ClientRequestSettings",
    "RunDisclosure",
    "CompletenessSource",
    "ControlEndState",
    "ConversationSpec",
    "ConversationStopCause",
    "EvalCassette",
    "EvalResult",
    "EvalRun",
    "RUN_LABELS_MAX",
    "RUN_LABEL_MAX_LENGTH",
    "run_label_problem",
    "MeasureAttestation",
    "MeasureDeclaration",
    "MeasureRemeasure",
    "MeasureReread",
    "ServedModelAttestation",
    "EvalRunStatus",
    "ArmSchedule",
    "EvalTemplate",
    "EvalTestCase",
    "GoalCheckControl",
    "GoalCheckControls",
    "GoalCheckIntent",
    "GoalStateOutcome",
    "JudgeConfig",
    "builtin_judge_config_id",
    "JUDGE_WORDING_CHANGE_SENTENCE",
    "configured_judge_config_id",
    "is_builtin_judge_config_id",
    "judge_config_of",
    "JudgeEvidence",
    "JudgeRepeat",
    "JudgeRescore",
    "JudgedArtifact",
    "LabelKey",
    "Precondition",
    "PreconditionOutcome",
    "ProposedDimSuggestion",
    "ProposedTemplate",
    "RubricDim",
    "RubricDimTombstone",
    "JudgeConfigTombstone",
    "RubricProposal",
    "RepeatedScore",
    "SecondJudge",
    "SecondJudgeScore",
    "SecondJudging",
    "RubricScore",
    "UNIT_COUNT_SUFFIX",
    "UnitDimScores",
    "UnitScore",
    "unit_dim_reading_names",
    "RunCompleteness",
    "RunLifetime",
    "SchemaVersion",
    "WorldSeed",
    "VariationAxis",
    "fingerprint_criterion",
    "fingerprint_judged_output",
    "label_key_of",
    "rubric_dim_scale",
    "resolve_effective_judges",
    "scored_dim_ids",
]
